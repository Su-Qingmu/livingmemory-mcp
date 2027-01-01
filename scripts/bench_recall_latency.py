"""Recall latency benchmark on a local synthetic corpus (P2).

口径（与线上/测评数字不可直接比较）：
* 本地合成虚构语料（默认 600 条），单 namespace，k=5；
* embedding 用 HashingEmbedder + 人为固定延迟（默认每次调用 120ms，
  模拟远程 embedding 接口的网络/排队耗时），统计 provider 调用次数；
* 分别测 hybrid、hybrid+graph、bm25 三种 routes 的串行单查询延迟
  （mean/p50/p95），查询文本每轮不同（避免只测缓存命中），但同一
  查询内 document-vector 与 graph-vector 两条腿的 query 文本相同。

Examples::

    python scripts/bench_recall_latency.py
    python scripts/bench_recall_latency.py --count 300 --queries 30 --json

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
import uuid
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from livingmemory.engine.service import MemoryService  # noqa: E402
from livingmemory.kernel.text_processor import TextProcessor  # noqa: E402
from livingmemory.ports.context import (  # noqa: E402
    AgentIdentity,
    RequestContext,
    SpaceGrant,
)
from livingmemory.ports.types import MemoryWrite, SearchSpec  # noqa: E402
from livingmemory.vector.embedding import HashingEmbedder  # noqa: E402

_TOPICS = ("星野书店", "青石桥", "云朵农场", "灯塔观测站", "纸飞机工坊", "月亮邮局")


class DelayedEmbedder:
    """HashingEmbedder + fixed per-call delay; counts provider calls."""

    def __init__(self, delay_s: float) -> None:
        self._inner = HashingEmbedder(dim=64)
        self.model = self._inner.model
        self.delay_s = delay_s
        self.calls = 0
        self.texts = 0

    def get_dim(self) -> int:
        return self._inner.get_dim()

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        self.texts += len(texts)
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        return await self._inner.embed_texts(texts)


def _ctx(namespace: str) -> RequestContext:
    identity = AgentIdentity(
        agent_id="bench",
        token_id="bench",
        grants=(SpaceGrant(namespace, can_read=True, can_write=True),),
        default_space_id=namespace,
    )
    return RequestContext(identity=identity, request_id=uuid.uuid4().hex)


def _percentile(sorted_ms: list[float], pct: float) -> float:
    if not sorted_ms:
        return 0.0
    rank = max(1, math.ceil(pct / 100 * len(sorted_ms)))
    return sorted_ms[rank - 1]


def _summarize(latencies_ms: list[float]) -> dict:
    ordered = sorted(latencies_ms)
    return {
        "n": len(ordered),
        "mean_ms": round(sum(ordered) / len(ordered), 2) if ordered else 0.0,
        "p50_ms": round(_percentile(ordered, 50), 2),
        "p95_ms": round(_percentile(ordered, 95), 2),
        "max_ms": round(ordered[-1], 2) if ordered else 0.0,
    }


async def _bench(args: argparse.Namespace, db_path: str) -> dict:
    # 灌库阶段不加延迟（只测召回路径），灌完再打开模拟延迟。
    provider = DelayedEmbedder(0.0)
    service = MemoryService(
        db_path,
        text_processor=TextProcessor(tokenizer="builtin"),
        embedding_provider=provider,
    )
    await service.initialize()
    namespace = "bench"
    ctx = _ctx(namespace)
    try:
        for index in range(args.count):
            topic = _TOPICS[index % len(_TOPICS)]
            await service.writer.write(
                ctx,
                MemoryWrite(
                    text=(
                        f"合成记录 {index}：{topic} 的第 {index} 次观测，"
                        f"负责人是虚构角色阿青{index % 7}，编号 synth-{index}。"
                    ),
                    space_id=namespace,
                ),
            )
        provider.delay_s = args.embed_delay_ms / 1000.0
        phases: dict[str, dict] = {}
        for name, routes in (
            ("bm25", ("bm25",)),
            ("hybrid", ("hybrid",)),
            ("hybrid+graph", ("hybrid", "graph")),
            ("graph", ("graph",)),
            # Same queries as hybrid+graph: measures the embedding
            # cache on repeated queries, kept separate from cold path.
            ("hybrid+graph-repeat", ("hybrid", "graph")),
        ):
            latencies: list[float] = []
            calls_before = provider.calls
            hits_total = 0
            for round_no in range(args.queries):
                topic = _TOPICS[round_no % len(_TOPICS)]
                # 每轮查询不同，避免跨轮缓存命中掩盖真实路径；
                # 同一查询内两条 vector 腿文本相同（singleflight 目标）。
                salt = "hybrid+graph" if name == "hybrid+graph-repeat" else name
                query = (
                    f"{topic} 观测 记录 编号 synth-{round_no * 13 % args.count} {salt}"
                )
                spec = SearchSpec(
                    query=query,
                    k=args.k,
                    space_ids=(namespace,),
                    routes=routes,  # type: ignore[arg-type]
                    track_access=False,
                )
                start = time.perf_counter()
                result = await service.search.search(ctx, spec)
                latencies.append((time.perf_counter() - start) * 1000)
                hits_total += len(result.hits)
            phases[name] = {
                **_summarize(latencies),
                "embedding_calls": provider.calls - calls_before,
                "hits_total": hits_total,
            }
        return {
            "corpus": args.count,
            "queries_per_phase": args.queries,
            "k": args.k,
            "embed_delay_ms": args.embed_delay_ms,
            "tokenizer": "builtin",
            "phases": phases,
        }
    finally:
        await service.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="recall latency bench (synthetic)")
    parser.add_argument("--count", type=int, default=600, help="corpus size")
    parser.add_argument("--queries", type=int, default=30, help="queries per phase")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--embed-delay-ms", type=float, default=120.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.count < 10 or args.queries < 1 or not 1 <= args.k <= 20:
        parser.error("count>=10, queries>=1, k within [1, 20]")
    with tempfile.TemporaryDirectory(prefix="lm-recall-bench-") as tmp:
        result = asyncio.run(_bench(args, os.path.join(tmp, "bench.db")))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(
        f"corpus={result['corpus']} queries/phase={result['queries_per_phase']} "
        f"k={result['k']} embed_delay={result['embed_delay_ms']}ms/call"
    )
    for name, phase in result["phases"].items():
        print(
            f"{name:<13} mean={phase['mean_ms']:>8.2f}ms p50={phase['p50_ms']:>8.2f}ms "
            f"p95={phase['p95_ms']:>8.2f}ms max={phase['max_ms']:>8.2f}ms "
            f"embedding_calls={phase['embedding_calls']} hits={phase['hits_total']}"
        )


if __name__ == "__main__":
    main()
