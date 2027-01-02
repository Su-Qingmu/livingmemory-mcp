"""Concurrency benchmark for the standalone memory service.

Drives the real tool layer (``MemoryTools.remember`` / ``recall``)
against a throwaway database unless ``--db`` is given.  Without
``LM_EMBEDDING_*`` set this measures the BM25-only path.

Writes are serialized through a lock by default: the document store
allows a single active write transaction and raises
``TransactionBoundaryError`` instead of queueing (verified
2026-12-25), so unserialized concurrent ``remember`` calls mostly
fail.  Remember latency therefore includes lock queueing.  Pass
``--raw-writes`` to measure that failure mode instead (errors are
counted, not raised).  Recalls run truly concurrently.

Examples::

    python scripts/bench_standalone.py
    python scripts/bench_standalone.py --count 500 --concurrency 16
    python scripts/bench_standalone.py --count 100 --recall-count 200 --json

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from livingmemory.engine.service import MemoryService  # noqa: E402
from livingmemory.mcp_server import MemoryTools  # noqa: E402

_TOPICS = ("故宫", "星野书店", "树莓派", "跨年地图", "服务器巡检", "灵枢审计")


def _text(index: int) -> str:
    topic = _TOPICS[index % len(_TOPICS)]
    return f"压测记忆 {index}：{topic} 的第 {index} 条记录，编号 bench-{index}"


def _percentile(sorted_ms: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already-sorted sample."""
    if not sorted_ms:
        return 0.0
    rank = max(1, math.ceil(pct / 100 * len(sorted_ms)))
    return sorted_ms[rank - 1]


def _summarize(
    name: str,
    latencies_ms: list[float],
    wall_s: float,
    errors: list[str],
    attempted: int,
) -> dict:
    ordered = sorted(latencies_ms)
    return {
        "op": name,
        "count": len(ordered),
        "attempted": attempted,
        "errors": len(errors),
        "first_error": errors[0] if errors else None,
        "wall_s": round(wall_s, 3),
        "throughput_ops_s": round(len(ordered) / wall_s, 2) if wall_s else 0.0,
        "mean_ms": round(sum(ordered) / len(ordered), 3) if ordered else 0.0,
        "p50_ms": round(_percentile(ordered, 50), 3),
        "p95_ms": round(_percentile(ordered, 95), 3),
        "max_ms": round(ordered[-1], 3) if ordered else 0.0,
    }


async def _run_phase(name, count, concurrency, operation) -> dict:
    semaphore = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    errors: list[str] = []

    async def one(index: int) -> None:
        async with semaphore:
            start = time.perf_counter()
            try:
                await operation(index)
            except Exception as exc:  # counted, e.g. raw concurrent writes
                errors.append(f"{type(exc).__name__}: {exc}")
                return
            latencies.append((time.perf_counter() - start) * 1000)

    start = time.perf_counter()
    await asyncio.gather(*(one(i) for i in range(count)))
    return _summarize(name, latencies, time.perf_counter() - start, errors, count)


async def _bench(args: argparse.Namespace, db_path: str) -> dict:
    service = MemoryService.from_env(db_path)
    await service.initialize()
    close_error = None
    try:
        tools = MemoryTools(service)
        write_lock = asyncio.Lock()

        async def remember_one(index: int):
            if args.raw_writes:
                return await tools.remember(_text(index), namespace=args.namespace)
            async with write_lock:
                return await tools.remember(_text(index), namespace=args.namespace)

        remember = await _run_phase(
            "remember", args.count, args.concurrency, remember_one
        )
        recall = await _run_phase(
            "recall",
            args.recall_count,
            args.concurrency,
            lambda i: tools.recall(
                _TOPICS[i % len(_TOPICS)], namespace=args.namespace, k=args.k
            ),
        )
        stats = await tools.stats(namespace=args.namespace)
        return {
            "db": db_path,
            "namespace": args.namespace,
            "concurrency": args.concurrency,
            "k": args.k,
            "vector": stats["health"]["vector"],
            "documents_active": stats["documents_active"],
            "graph_nodes": stats["graph_nodes"],
            "graph_entries": stats["graph_entries"],
            "raw_writes": args.raw_writes,
            "remember": remember,
            "recall": recall,
        }
    finally:
        try:
            await service.close()
        except Exception as exc:  # e.g. raw writes left a transaction open
            close_error = f"{type(exc).__name__}: {exc}"
            print(f"warning: service close failed: {close_error}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "bench").splitlines()[0])
    parser.add_argument("--count", type=int, default=100, help="remember ops")
    parser.add_argument(
        "--recall-count", type=int, default=None, help="recall ops (default: --count)"
    )
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--namespace", default="bench")
    parser.add_argument("--k", type=int, default=5, help="recall top-k")
    parser.add_argument(
        "--db",
        default=None,
        help="database path (default: temp file, deleted afterwards)",
    )
    parser.add_argument(
        "--raw-writes",
        action="store_true",
        help="do not serialize remember (measures write-transaction contention)",
    )
    parser.add_argument("--json", action="store_true", help="print JSON only")
    args = parser.parse_args()
    if args.recall_count is None:
        args.recall_count = args.count
    for name in ("count", "recall_count", "concurrency"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be >= 1")
    if not 1 <= args.k <= 20:
        parser.error("--k must be within [1, 20]")

    tmpdir = None
    db_path = args.db
    if db_path is None:
        tmpdir = tempfile.TemporaryDirectory(prefix="livingmemory-bench-")
        db_path = os.path.join(tmpdir.name, "bench.db")
    try:
        result = asyncio.run(_bench(args, db_path))
    finally:
        if tmpdir is not None:
            tmpdir.cleanup()

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(
        f"namespace={result['namespace']} concurrency={result['concurrency']} "
        f"k={result['k']} vector={result['vector']} "
        f"documents_active={result['documents_active']} "
        f"graph_nodes={result['graph_nodes']} "
        f"graph_entries={result['graph_entries']}"
    )
    for phase in (result["remember"], result["recall"]):
        print(
            f"{phase['op']:<9} n={phase['count']:<5} "
            f"errors={phase['errors']}/{phase['attempted']} "
            f"wall={phase['wall_s']:.3f}s "
            f"throughput={phase['throughput_ops_s']:.2f} ops/s "
            f"mean={phase['mean_ms']:.3f}ms p50={phase['p50_ms']:.3f}ms "
            f"p95={phase['p95_ms']:.3f}ms max={phase['max_ms']:.3f}ms"
        )
        if phase["first_error"]:
            print(f"  first error: {phase['first_error']}")


if __name__ == "__main__":
    main()
