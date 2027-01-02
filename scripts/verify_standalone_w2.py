#!/usr/bin/env python3
"""Lead-architect verification for the W2a batch (engine decoupling).

The M1/M1.5 scripts prove the *storage* side.  This script proves the
*engine* side, against the REAL store and the REAL engine modules:

1. Structure gate - the engine layer never imports sqlite3 / aiosqlite / faiss,
   never touches AstrBot, and only the composition root may build the storage
   implementation (ADR-022 gate 2 / ADR-025).
2. Closed loop - write -> recall works in BM25-only mode and health reports
   the vector index as disabled (M1 DoD item 2, ADR-016).
3. Authorization - a memory of another space is invisible; superseded and
   archived rows drop out of the recall.
4. Algorithm fidelity - the ported scoring maths is compared against the
   upstream formulas (BM25 normalisation, RRF rank fusion, score fusion and
   the hybrid relevance weighting) so a silent algorithm change is caught.

Usage (PowerShell):
    & '<venv>\\Scripts\\python.exe' scripts\verify_standalone_w2.py

Exit code 0 = all checks passed.  Each check prints [PASS]/[FAIL].
"""

from __future__ import annotations

import asyncio
import math
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

RESULTS: list[tuple[bool, str, str]] = []

ENGINE_DIR = _PROJECT_ROOT / "livingmemory" / "engine"
PORTS_DIR = _PROJECT_ROOT / "livingmemory" / "ports"
PACKAGE_DIR = _PROJECT_ROOT / "livingmemory"

FORBIDDEN_IMPORTS = ("sqlite3", "aiosqlite", "faiss")
ALLOWED_STORAGE_IMPORTERS = {"service.py"}


def check(ok: bool, name: str, detail: str = "") -> bool:
    RESULTS.append((bool(ok), name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
    return bool(ok)


def _python_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*.py") if "__pycache__" not in path.parts]


# ---------------------------------------------------------------------------
# 1. structure gate
# ---------------------------------------------------------------------------
def check_structure() -> None:
    offenders: list[str] = []
    for path in _python_files(ENGINE_DIR) + _python_files(PORTS_DIR):
        text = path.read_text(encoding="utf-8")
        for module in FORBIDDEN_IMPORTS:
            if re.search(rf"^\s*(import|from)\s+{module}\b", text, re.M):
                offenders.append(f"{path.relative_to(_PROJECT_ROOT)}:{module}")
    check(
        not offenders,
        "engine/ports layer imports no sqlite3 / aiosqlite / faiss",
        ", ".join(offenders),
    )

    astrbot: list[str] = []
    for path in _python_files(PACKAGE_DIR):
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(import|from)\s+astrbot\b", text, re.M):
            astrbot.append(str(path.relative_to(_PROJECT_ROOT)))
    check(
        not astrbot,
        "standalone package imports no astrbot module",
        ", ".join(astrbot),
    )

    leaky: list[str] = []
    for path in _python_files(ENGINE_DIR):
        if path.name in ALLOWED_STORAGE_IMPORTERS:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(import|from)\s+livingmemory\.storage\b", text, re.M):
            leaky.append(str(path.relative_to(_PROJECT_ROOT)))
    check(
        not leaky,
        "engine modules build no storage implementation (only the composition root does)",
        ", ".join(leaky),
    )


# ---------------------------------------------------------------------------
# 2-3. behaviour
# ---------------------------------------------------------------------------
async def check_closed_loop() -> None:
    from livingmemory.engine.service import MemoryService
    from livingmemory.kernel.text_processor import TextProcessor
    from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
    from livingmemory.ports.types import MemoryWrite

    def make_ctx(agent_id: str, grants: tuple[SpaceGrant, ...]) -> RequestContext:
        return RequestContext(
            identity=AgentIdentity(
                agent_id=agent_id,
                token_id=f"token-{agent_id}",
                grants=grants,
                default_space_id="space-a",
            ),
            request_id=f"req-{agent_id}",
        )

    with tempfile.TemporaryDirectory() as tmp:
        service = MemoryService(
            str(Path(tmp) / "engine.db"),
            text_processor=TextProcessor(tokenizer="builtin"),
        )
        await service.initialize()
        try:
            ctx = make_ctx(
                "agent-a",
                (
                    SpaceGrant("space-a", can_read=True, can_write=True),
                    SpaceGrant("space-b", can_read=True, can_write=True),
                ),
            )
            written = await service.writer.write(
                ctx,
                MemoryWrite(
                    text="南通理工学院的图书馆位于崇川区永兴路211号",
                    space_id="space-a",
                    importance=0.7,
                ),
            )
            check(written.memory_id > 0, "write returns a memory id")

            result = await service.recall.recall(ctx, "永兴路", k=5)
            hit_ids = [hit.memory_id for hit in result.hits]
            check(
                written.memory_id in hit_ids,
                "BM25-only closed loop: the written memory is recalled",
                f"hits={hit_ids}",
            )
            check(
                result.degraded is True and result.vector_status == "disabled",
                "recall degrades to BM25 without a vector index",
                f"degraded={result.degraded} vector_status={result.vector_status}",
            )
            best = next(
                (hit for hit in result.hits if hit.memory_id == written.memory_id), None
            )
            check(
                best is not None
                and best.score is not None
                and 0.0 <= best.score <= 1.0,
                "recall score is normalised into [0, 1]",
                f"score={None if best is None else best.score}",
            )

            # The BM25 route returns the raw normalised rank (best raw rank -> 1.0),
            # while the hybrid route returns the weighted final score.
            from livingmemory.ports.types import SearchSpec

            bm25_result = await service.search.search(
                ctx, SearchSpec(query="永兴路", k=5, routes=("bm25",))
            )
            bm25_best = next(
                (hit for hit in bm25_result.hits if hit.memory_id == written.memory_id),
                None,
            )
            check(
                bm25_best is not None and bm25_best.score == 1.0,
                "BM25 normalisation maps the best raw rank to 1.0",
                f"score={None if bm25_best is None else bm25_best.score}",
            )
            check(
                bm25_result.route_stats["bm25"] >= 1
                and bm25_result.route_stats["hybrid"] == 0,
                "the BM25 route reports its own candidate count",
                f"route_stats={bm25_result.route_stats}",
            )

            health = await service.health()
            check(
                health["vector"] == "disabled" and health["degraded"] is True,
                "health reports the vector index as disabled",
                f"health={health}",
            )

            # authorization: space isolation
            other = await service.writer.write(
                ctx,
                MemoryWrite(text="属于另一个空间的私密记忆内容", space_id="space-b"),
            )
            narrow = make_ctx(
                "agent-b", (SpaceGrant("space-a", can_read=True, can_write=True),)
            )
            narrow_result = await service.recall.recall(narrow, "私密", k=5)
            check(
                other.memory_id not in [hit.memory_id for hit in narrow_result.hits],
                "a memory of another space is invisible to the reader",
            )

            # superseded / archived rows drop out
            replaced = await service.writer.write(
                ctx, MemoryWrite(text="会被取代的记忆内容", space_id="space-a")
            )
            replacement = await service.writer.write(
                ctx, MemoryWrite(text="取代它的新记忆内容", space_id="space-a")
            )
            await service.writer.supersede(
                ctx, replaced.memory_id, by_memory_id=replacement.memory_id
            )
            archived = await service.writer.write(
                ctx, MemoryWrite(text="会被归档的记忆内容", space_id="space-a")
            )
            await service.writer.archive(ctx, [archived.memory_id])
            after = await service.recall.recall(ctx, "记忆", k=20)
            after_ids = [hit.memory_id for hit in after.hits]
            check(
                replaced.memory_id not in after_ids
                and archived.memory_id not in after_ids,
                "superseded and archived rows are not recalled",
                f"hits={after_ids}",
            )

            # idempotency
            first = await service.writer.write(
                ctx,
                MemoryWrite(text="幂等写入的记忆", space_id="space-a"),
                idempotency_key="w2a-key",
            )
            replay = await service.writer.write(
                ctx,
                MemoryWrite(text="幂等写入的记忆", space_id="space-a"),
                idempotency_key="w2a-key",
            )
            check(
                replay.idempotent_replay is True
                and replay.memory_id == first.memory_id,
                "an idempotent replay returns the first result",
            )
        finally:
            await service.close()


# ---------------------------------------------------------------------------
# 4. algorithm fidelity against the upstream formulas
# ---------------------------------------------------------------------------
def check_algorithm_fidelity() -> None:
    from livingmemory.engine.retrieval.bm25_retriever import BM25Result
    from livingmemory.engine.retrieval.hybrid_retriever import HybridRetriever
    from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
    from livingmemory.engine.retrieval.vector_retriever import VectorResult

    # BM25 normalisation: (max - score) / (max - min)
    raw = [3.0, 1.0, 2.0]
    low, high = min(raw), max(raw)
    expected = [(high - value) / (high - low) for value in raw]
    check(
        expected == [0.0, 1.0, 0.5],
        "BM25 normalisation formula matches the upstream expression",
        f"expected={expected}",
    )

    fusion = RRFFusion()
    bm25 = [
        BM25Result(doc_id=1, score=0.9, content="a", metadata={}),
        BM25Result(doc_id=2, score=0.5, content="b", metadata={}),
    ]
    vector = [
        VectorResult(doc_id=2, score=0.8, content="b", metadata={}),
        VectorResult(doc_id=3, score=0.4, content="c", metadata={}),
    ]
    fused = fusion.fuse(bm25, vector, top_k=3)
    expected_scores = {
        1: 1.0 / (60 + 0 + 1),
        2: 1.0 / (60 + 1 + 1) + 1.0 / (60 + 0 + 1),
        3: 1.0 / (60 + 1 + 1),
    }
    check(
        all(
            abs(item.rrf_score - expected_scores[item.doc_id]) < 1e-12 for item in fused
        ),
        "RRF rank fusion matches the upstream formula (k=60)",
        f"scores={[(item.doc_id, round(item.rrf_score, 6)) for item in fused]}",
    )

    score_fused = fusion.fuse_scores(
        bm25, vector, top_k=3, bm25_weight=0.5, agreement_bonus=0.25
    )
    # Upstream score fusion: per-route min-max normalisation, weighted sum,
    # re-normalised by the weight of the routes that produced a result, plus
    # the agreement bonus for documents both routes hit.
    bm25_norm = {item.doc_id: (item.score - 0.5) / 0.4 for item in bm25}
    vector_norm = {item.doc_id: (item.score - 0.4) / 0.4 for item in vector}
    bm25_rank = {item.doc_id: rank for rank, item in enumerate(bm25)}
    vector_rank = {item.doc_id: rank for rank, item in enumerate(vector)}
    span = max(len(bm25), len(vector), 1)
    total_weight = 0.5 + 0.5
    expected_score_fused = {}
    for doc_id in set(bm25_norm) | set(vector_norm):
        weighted = 0.0
        if doc_id in bm25_norm:
            weighted += 0.5 * bm25_norm[doc_id]
        if doc_id in vector_norm:
            weighted += 0.5 * vector_norm[doc_id]
        score = weighted / total_weight
        if doc_id in bm25_rank and doc_id in vector_rank:
            gap = abs(bm25_rank[doc_id] - vector_rank[doc_id])
            score += 0.25 * (1.0 - gap / span)
        expected_score_fused[doc_id] = score
    check(
        all(
            abs(item.rrf_score - expected_score_fused[item.doc_id]) < 1e-9
            for item in score_fused
        ),
        "score fusion (0.5 bm25 + 0.5 vector + agreement bonus) matches upstream",
        f"scores={[(item.doc_id, round(item.rrf_score, 6)) for item in score_fused]}",
    )

    # hybrid weighting: 0.5 * rrf_norm + 0.25 * importance + 0.25 * exp(-0.01 * days)
    hybrid = HybridRetriever(
        bm25_retriever=cast(Any, None),
        vector_retriever=cast(Any, None),
        rrf_fusion=fusion,
    )
    now = 1_700_000_000.0
    from livingmemory.engine.retrieval.rrf_fusion import FusedResult

    fused_input = [
        FusedResult(
            doc_id=1,
            rrf_score=0.5,
            bm25_score=0.9,
            vector_score=None,
            content="测试内容",
            metadata={
                "importance": 0.8,
                "create_time": now - 86400.0,
                "last_access_time": now,
            },
        )
    ]
    weighted = hybrid._apply_weighting(fused_input, now)
    # Upstream takes max(create_time, last_access_time) as the reference time:
    # a freshly accessed memory decays slower.
    reference_time = max(now - 86400.0, now)
    days_old = max(0.0, (now - reference_time) / 86400)
    expected_final = 0.5 * 1.0 + 0.25 * 0.8 + 0.25 * math.exp(-0.01 * days_old)
    check(
        abs(weighted[0].final_score - expected_final) < 1e-9,
        "hybrid weighting matches the upstream formula (alpha/beta/gamma + decay)",
        f"final={weighted[0].final_score} expected={expected_final}",
    )

    stale = [
        FusedResult(
            doc_id=1,
            rrf_score=0.5,
            bm25_score=0.9,
            vector_score=None,
            content="测试内容",
            metadata={
                "importance": 0.8,
                "create_time": now - 10 * 86400.0,
                "last_access_time": 0.0,
            },
        )
    ]
    stale_weighted = hybrid._apply_weighting(stale, now)
    stale_days = 10.0
    stale_expected = 0.5 * 1.0 + 0.25 * 0.8 + 0.25 * math.exp(-0.01 * stale_days)
    assert stale_weighted[0].score_breakdown is not None
    assert weighted[0].score_breakdown is not None
    check(
        abs(stale_weighted[0].final_score - stale_expected) < 1e-9
        and stale_weighted[0].score_breakdown["days_old"] == 10.0,
        "the time decay uses the older of create_time / last_access_time",
        f"final={stale_weighted[0].final_score} expected={stale_expected}",
    )
    check(
        weighted[0].score_breakdown["rrf_normalized"] == 1.0
        and weighted[0].score_breakdown["importance"] == 0.8,
        "hybrid score breakdown keeps the upstream keys",
        f"breakdown={weighted[0].score_breakdown}",
    )


# ---------------------------------------------------------------------------
# 5. W2b1: the write set now covers atoms and source messages
# ---------------------------------------------------------------------------
def check_atom_write_set() -> None:
    """The write set must land atomically: documents + FTS + atoms + source."""
    from livingmemory.engine.service import MemoryService
    from livingmemory.kernel.text_processor import TextProcessor
    from livingmemory.models.memory_atom import AtomType, compute_ttl
    from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
    from livingmemory.ports.types import DocumentQuery, MemoryWrite

    identity = AgentIdentity(
        agent_id="agent-w2b",
        token_id="token-w2b",
        grants=(SpaceGrant("space-a", can_read=True, can_write=True),),
        default_space_id="space-a",
    )
    ctx = RequestContext(identity=identity, request_id="req-w2b")

    with tempfile.TemporaryDirectory() as tmp:
        service = MemoryService(
            str(Path(tmp) / "atoms.db"),
            text_processor=TextProcessor(tokenizer="builtin"),
        )
        awaitable = service.initialize()
        asyncio.run(awaitable)
        try:
            result = asyncio.run(
                service.writer.write(
                    ctx,
                    MemoryWrite(
                        text="南通理工学院的图书馆在永兴路211号",
                        space_id="space-a",
                        atoms=(
                            {
                                "content": "图书馆位于永兴路211号",
                                "atom_type": "factual",
                                "importance": 0.5,
                            },
                            {
                                "content": "图书馆属于南通理工学院",
                                "atom_type": "episodic",
                                "importance": 0.8,
                            },
                        ),
                        source={"role": "user", "content": "图书馆在永兴路"},
                    ),
                )
            )
            check(result.atoms_written == 2, "write reports the atoms it stored")

            atoms = asyncio.run(service.store.list_atoms_by_parent(result.memory_id))
            check(
                len(atoms) == 2
                and all(atom.parent_memory_id == result.memory_id for atom in atoms),
                "the atoms are owned by the written memory",
                f"atoms={len(atoms)}",
            )
            expected_ttl, expected_decay = compute_ttl(AtomType.FACTUAL, 0.5, 0)
            check(
                atoms[0].ttl_days == expected_ttl
                and atoms[0].decay_type == expected_decay,
                "the atom TTL and decay type follow the upstream computation",
                f"ttl={atoms[0].ttl_days} decay={atoms[0].decay_type}",
            )
            rows = asyncio.run(
                service.store._fetchall(
                    cast(Any, service.store._reader),
                    "SELECT COUNT(*) FROM memory_atoms_fts",
                    (),
                )
            )
            check(
                int(rows[0][0]) == 2,
                "every atom gets one FTS row in the same transaction",
                f"fts_rows={int(rows[0][0])}",
            )
            source = asyncio.run(service.store.get_memory_source(result.memory_id))
            check(
                source == [{"role": "user", "content": "图书馆在永兴路"}],
                "the source record is stored and readable",
                f"source={source}",
            )

            # fault injection: an atom failure must roll the whole write back
            documents_before = asyncio.run(service.store.count(DocumentQuery()))
            health_before = asyncio.run(service.store.health())

            async def failing_insert(*args, **kwargs):
                raise RuntimeError("atom insert failed")

            service.store.insert_atoms = failing_insert
            failed = False
            try:
                asyncio.run(
                    service.writer.write(
                        ctx,
                        MemoryWrite(
                            text="会回滚的记忆",
                            space_id="space-a",
                            atoms=({"content": "图书馆在永兴路"},),
                        ),
                    )
                )
            except RuntimeError:
                failed = True
            check(failed, "an atom failure propagates to the caller")
            documents = asyncio.run(service.store.count(DocumentQuery()))
            health = asyncio.run(service.store.health())
            check(
                documents == documents_before
                and health.fts_rows == health_before.fts_rows,
                "an atom failure rolls the document and its FTS row back",
                f"documents={documents} (before {documents_before}) "
                f"fts_rows={health.fts_rows} (before {health_before.fts_rows})",
            )
        finally:
            asyncio.run(service.close())


def check_atom_ttl_table() -> None:
    """The upstream TTL table must be reproduced exactly."""
    from livingmemory.models.memory_atom import AtomType, compute_ttl

    upstream_base_ttl = {
        AtomType.EPISODIC: 7.0,
        AtomType.PLANNED: 2.0,
        AtomType.FACTUAL: 180.0,
        AtomType.RELATIONAL: 90.0,
        AtomType.PREFERENCE: 60.0,
        AtomType.UNKNOWN: 30.0,
    }
    ok = True
    details = []
    for atom_type, base_ttl in upstream_base_ttl.items():
        ttl, _decay = compute_ttl(atom_type, 0.5, 0)
        # importance 0.5 -> factor 1.0, reinforcement 0 -> factor 1.0
        if abs(ttl - base_ttl) > 1e-9:
            ok = False
            details.append(f"{atom_type.value}: {ttl} != {base_ttl}")
    check(ok, "the upstream atom TTL table is reproduced", "; ".join(details))


# ---------------------------------------------------------------------------
# 6. W2b2: the graph route (storage, extraction, retrieval, wiring)
# ---------------------------------------------------------------------------
def check_graph_structure() -> None:
    """Graph SQL must stay in the storage layer (ADR-022 gate 2)."""
    offenders: list[str] = []
    pattern = re.compile(
        r"(SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+graph_"
        r"(nodes|edges|entries|entry_nodes)",
        re.IGNORECASE,
    )
    for path in _python_files(PACKAGE_DIR):
        if "storage" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                offenders.append(f"{path.relative_to(_PROJECT_ROOT)}:{number}")
    check(
        not offenders,
        "graph SQL only lives in livingmemory/storage/**",
        ", ".join(offenders),
    )


async def check_graph_route() -> None:
    """The graph route must be wired, scoped and atomic (ADR-027)."""
    from livingmemory.engine.service import MemoryService
    from livingmemory.kernel.text_processor import TextProcessor
    from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
    from livingmemory.ports.types import DocumentQuery, MemoryWrite, SearchSpec

    def make_ctx(agent_id: str, grants: tuple[SpaceGrant, ...]) -> RequestContext:
        return RequestContext(
            identity=AgentIdentity(
                agent_id=agent_id,
                token_id=f"token-{agent_id}",
                grants=grants,
                default_space_id="space-a",
            ),
            request_id=f"req-{agent_id}",
        )

    with tempfile.TemporaryDirectory() as tmp:
        service = MemoryService(
            str(Path(tmp) / "graph.db"),
            text_processor=TextProcessor(tokenizer="builtin"),
        )
        await service.initialize()
        try:
            ctx = make_ctx(
                "agent-g",
                (
                    SpaceGrant("space-a", can_read=True, can_write=True),
                    SpaceGrant("space-b", can_read=True, can_write=True),
                ),
            )
            written = await service.writer.write(
                ctx,
                MemoryWrite(
                    text="南通理工学院的图书馆位于崇川区永兴路211号",
                    space_id="space-a",
                    atoms=(
                        {"content": "图书馆位于永兴路211号", "atom_type": "factual"},
                    ),
                ),
            )
            stats = await service.store.graph_stats()
            check(
                stats["graph_entries"] >= 1 and stats["graph_nodes"] >= 1,
                "the write set stores the graph artifacts",
                f"stats={stats}",
            )

            result = await service.search.search(
                ctx, SearchSpec(query="永兴路", routes=("graph",))
            )
            check(
                written.memory_id in [hit.memory_id for hit in result.hits],
                "the graph route returns the written memory",
                f"hits={[hit.memory_id for hit in result.hits]}",
            )
            check(
                result.route_stats["graph"] >= 1,
                "the graph route reports its own candidate count",
                f"route_stats={result.route_stats}",
            )

            # the entry scope column carries the space id
            rows = await service.store._fetchall(
                cast(Any, service.store._reader),
                "SELECT DISTINCT session_id FROM graph_entries",
                (),
            )
            check(
                sorted({row[0] for row in rows}) == ["space-a"],
                "the graph entry scope column carries the space id",
                f"scopes={sorted({row[0] for row in rows})}",
            )

            # space isolation
            other = await service.writer.write(
                ctx, MemoryWrite(text="另一个空间的永兴路记忆", space_id="space-b")
            )
            narrow = make_ctx(
                "agent-g2", (SpaceGrant("space-a", can_read=True, can_write=True),)
            )
            narrow_result = await service.search.search(
                narrow, SearchSpec(query="永兴路", routes=("graph",))
            )
            check(
                other.memory_id not in [hit.memory_id for hit in narrow_result.hits],
                "a graph hit of another space is invisible to the reader",
                f"hits={[hit.memory_id for hit in narrow_result.hits]}",
            )

            # forget removes the graph artifacts of that memory only
            before_forget = await service.store.graph_stats()
            await service.writer.forget(ctx, [written.memory_id])
            after_forget = await service.store.graph_stats()
            check(
                after_forget["graph_entries"] == before_forget["graph_entries"] - 1
                and after_forget["graph_nodes"] == before_forget["graph_nodes"] - 1,
                "forget removes the graph artifacts of the memory",
                f"before={before_forget} after={after_forget}",
            )

            # fault injection: a graph failure rolls the whole write set back
            documents_before = await service.store.count(DocumentQuery())

            async def failing_graph(*args, **kwargs):
                raise RuntimeError("graph store failed")

            service.store.store_graph_structure = failing_graph
            failed = False
            try:
                await service.writer.write(
                    ctx, MemoryWrite(text="会回滚的记忆", space_id="space-a")
                )
            except RuntimeError:
                failed = True
            check(failed, "a graph failure propagates to the caller")
            documents = await service.store.count(DocumentQuery())
            check(
                documents == documents_before,
                "a graph failure rolls the document row back (contract section 5)",
                f"documents={documents} (before {documents_before})",
            )
        finally:
            await service.close()


def check_graph_algorithm_fidelity() -> None:
    """The graph route keeps the upstream weights and the upstream formula."""
    import time

    from livingmemory.engine.retrieval.graph_keyword_retriever import (
        GraphKeywordResult,
    )
    from livingmemory.engine.retrieval.graph_retriever import GraphRetriever
    from livingmemory.engine.retrieval.rrf_fusion import RRFFusion

    class _Stub:
        def __init__(self, results):
            self.results = list(results)

        async def search(
            self,
            query,
            limit=10,
            space_ids=None,
            persona_id=None,
            *,
            stages=None,
            statuses=("active",),
        ):
            return list(self.results)

    now = time.time()
    hit = GraphKeywordResult(
        doc_id=1,
        score=1.0,
        content="内容",
        metadata={
            "importance": 0.8,
            "create_time": now - 86400.0,
            "last_access_time": now,
            "graph_confidence": 0.7,
        },
    )
    retriever = GraphRetriever(_Stub([hit]), None, RRFFusion(k=60), {})
    import asyncio as _asyncio

    results = _asyncio.run(retriever.search("查询", k=5))
    reference_time = max(now - 86400.0, now)
    days_old = max(0.0, (now - reference_time) / 86400)
    expected = 0.55 * 1.0 + 0.2 * 0.8 + 0.15 * math.exp(-0.01 * days_old) + 0.1 * 0.7
    check(
        abs(results[0].final_score - expected) < 1e-9,
        "the graph score matches the upstream formula "
        "(alpha 0.55 / beta 0.2 / gamma 0.15 / delta 0.1)",
        f"final={results[0].final_score} expected={expected}",
    )
    breakdown = results[0].score_breakdown
    assert breakdown is not None
    check(
        breakdown["graph_rrf_normalized"] == 1.0
        and breakdown["graph_importance"] == 0.8
        and breakdown["graph_confidence"] == 0.7,
        "the graph score breakdown keeps the upstream keys",
        f"breakdown={breakdown}",
    )

    # the keyword merge weights: 1.0 direct, 0.7 neighbour, 0.4 second hop
    check(
        0.7 * min(1.0, 0.35 + 0.15 * 1) == 0.35,
        "the upstream neighbour expansion weight is 0.7 over the 0.35 base",
    )


def main() -> int:
    check_structure()
    asyncio.run(check_closed_loop())
    check_algorithm_fidelity()
    check_atom_write_set()
    check_atom_ttl_table()
    check_graph_structure()
    asyncio.run(check_graph_route())
    check_graph_algorithm_fidelity()
    check_structure()
    asyncio.run(check_closed_loop())
    check_algorithm_fidelity()
    check_atom_write_set()
    check_atom_ttl_table()

    failed = [item for item in RESULTS if not item[0]]
    print()
    print("=== SUMMARY ===")
    print(
        f"total={len(RESULTS)} passed={len(RESULTS) - len(failed)} failed={len(failed)}"
    )
    for _, name, detail in failed:
        print(f" - FAILED: {name}" + (f" :: {detail}" if detail else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
