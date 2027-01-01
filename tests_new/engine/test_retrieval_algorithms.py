"""Retrieval algorithm unit tests (W2a).

These cover the ported upstream maths directly (RRF fusion, score fusion,
MMR, the hybrid weighting and the vector route), including the branches the
closed-loop test never reaches because the vector index is disabled.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from livingmemory.engine.retrieval.bm25_retriever import BM25Result
from livingmemory.engine.retrieval.hybrid_retriever import (
    HybridRetriever,
    clamp_float,
    safe_float,
    safe_json_dict,
)
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
from livingmemory.engine.retrieval.vector_retriever import VectorResult, VectorRoute
from livingmemory.ports.errors import CapabilityUnavailableError
from livingmemory.ports.types import VectorHit

from .conftest import make_ctx


class FakeVectorIndex:
    """Minimal VectorIndex stand-in with a fixed hit list."""

    def __init__(self, hits: list[VectorHit] | None = None, *, enabled: bool = True):
        self._hits = list(hits or [])
        self._enabled = enabled
        self.added: list[tuple[list[int], list[str]]] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def dimension(self) -> int:
        return 8

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def search_by_text(self, text, *, k=5, allowed_ids=None):
        hits = self._hits[:k]
        if allowed_ids is not None:
            hits = [hit for hit in hits if hit.memory_id in allowed_ids]
        return hits

    async def add_texts(self, ids, texts, *, embed=None, tx=None):
        self.added.append((list(ids), list(texts)))
        return len(ids)

    async def rebuild(
        self, source, *, embed=None, batch_size=64, resume=True, on_progress=None
    ):
        return {"rebuilt": len(source)}

    async def stats(self, *, allowed_ids=None):
        ids = {hit.memory_id for hit in self._hits}
        count = len(ids) if allowed_ids is None else len(ids & set(allowed_ids))
        return SimpleNamespace(count=count)

    def metadata(self):
        return SimpleNamespace(generation=7)


def _bm25(doc_id: int, score: float, text: str = "内容") -> BM25Result:
    return BM25Result(doc_id=doc_id, score=score, content=text, metadata={})


def _vector(doc_id: int, score: float, text: str = "内容") -> VectorResult:
    return VectorResult(doc_id=doc_id, score=score, content=text, metadata={})


def test_rrf_fuse_uses_the_upstream_rank_formula():
    fusion = RRFFusion()
    fused = fusion.fuse(
        [_bm25(1, 0.9), _bm25(2, 0.5)], [_vector(2, 0.8), _vector(3, 0.4)], top_k=3
    )
    scores = {item.doc_id: item.rrf_score for item in fused}
    assert scores[1] == pytest.approx(1.0 / 61)
    assert scores[2] == pytest.approx(1.0 / 62 + 1.0 / 61)
    assert scores[3] == pytest.approx(1.0 / 62)
    assert [item.doc_id for item in fused][0] == 2


def test_rrf_fuse_scores_applies_weight_and_agreement_bonus():
    fusion = RRFFusion()
    fused = fusion.fuse_scores(
        [_bm25(1, 1.0), _bm25(2, 0.0)],
        [_vector(2, 1.0), _vector(3, 0.0)],
        top_k=3,
        bm25_weight=0.5,
        agreement_bonus=0.25,
    )
    scores = {item.doc_id: item.rrf_score for item in fused}
    # doc 1 only on the bm25 route -> 0.5 * 1.0
    assert scores[1] == pytest.approx(0.5)
    # doc 2 sits on the vector route only (bm25 min-max -> 0.0), and both
    # routes hit it one rank apart -> 0.5 * 1.0 + 0.25 * (1 - 1/2)
    assert scores[2] == pytest.approx(0.5 + 0.125)
    assert scores[3] == pytest.approx(0.0)


def test_rrf_single_route_conversions():
    fusion = RRFFusion()
    only_bm25 = fusion.fuse([_bm25(1, 0.9)], [], top_k=1)
    assert only_bm25[0].rrf_score == pytest.approx(1.0 / 61)
    assert only_bm25[0].vector_score is None

    only_vector = fusion.fuse([], [_vector(5, 0.3)], top_k=1)
    assert only_vector[0].rrf_score == pytest.approx(1.0 / 61)
    assert only_vector[0].bm25_score is None

    assert fusion.fuse_scores([], [], top_k=3) == []


def test_numeric_helpers_match_upstream_semantics():
    assert safe_float("x", 1.5) == 1.5
    assert safe_float(float("inf"), 2.0) == 2.0
    assert clamp_float(5.0) == 1.0
    assert clamp_float(-1.0) == 0.0
    assert clamp_float("x", default=0.5) == 0.5
    assert safe_json_dict('{"a": 1}') == {"a": 1}
    assert safe_json_dict("not json") == {}
    assert safe_json_dict(None) == {}


@pytest.mark.asyncio
async def test_vector_route_filters_by_space_and_persona(service):
    ctx = make_ctx()
    from livingmemory.ports.types import MemoryWrite

    written = await service.writer.write(
        ctx, MemoryWrite(text="向量路的空间隔离", space_id="space-a")
    )
    route = VectorRoute(
        FakeVectorIndex([VectorHit(memory_id=written.memory_id, score=0.8)]),
        service.store,
    )
    hits = await route.search(ctx, "查询", limit=5, space_ids=("space-a",))
    assert [hit.doc_id for hit in hits] == [written.memory_id]

    other = await route.search(ctx, "查询", limit=5, space_ids=("space-b",))
    assert other == []


@pytest.mark.asyncio
async def test_vector_route_requires_an_enabled_index(service):
    ctx = make_ctx()
    route = VectorRoute(FakeVectorIndex(enabled=False), service.store)
    with pytest.raises(CapabilityUnavailableError):
        await route.search(ctx, "查询", limit=5)
    with pytest.raises(CapabilityUnavailableError):
        await route.rebuild([])


@pytest.mark.asyncio
async def test_hybrid_search_uses_both_routes_when_the_vector_index_is_enabled(
    tmp_path,
):
    from livingmemory.engine.service import MemoryService
    from livingmemory.kernel.text_processor import TextProcessor
    from livingmemory.ports.types import MemoryWrite, VectorHit

    index = FakeVectorIndex([VectorHit(memory_id=1, score=0.9)])
    svc = MemoryService(
        str(tmp_path / "hybrid.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
        vector_index=index,
    )
    await svc.initialize()
    try:
        ctx = make_ctx()
        await svc.writer.write(
            ctx, MemoryWrite(text="混合检索的记忆内容", space_id="space-a")
        )
        result = await svc.recall.recall(ctx, "混合检索", k=5)
        assert result.degraded is False
        assert result.vector_status == "enabled"
        assert result.route_stats["bm25"] >= 1
        assert result.route_stats["vector"] >= 1
        assert result.route_stats["hybrid"] >= 1
        assert result.hits[0].memory_id == 1
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_writer_indexes_the_vector_after_the_commit(tmp_path):
    from livingmemory.engine.service import MemoryService
    from livingmemory.kernel.text_processor import TextProcessor
    from livingmemory.ports.types import MemoryWrite

    index = FakeVectorIndex()
    svc = MemoryService(
        str(tmp_path / "vector.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
        vector_index=index,
    )
    await svc.initialize()
    try:
        ctx = make_ctx()
        result = await svc.writer.write(
            ctx, MemoryWrite(text="需要向量化", space_id="space-a")
        )
        assert result.vector_indexed is True
        assert index.added and index.added[0][1] == ["需要向量化"]
    finally:
        await svc.close()


def test_mmr_drops_duplicates_when_the_candidate_pool_is_larger_than_k():
    hybrid = HybridRetriever(
        bm25_retriever=None, vector_retriever=None, rrf_fusion=RRFFusion()
    )
    from livingmemory.engine.retrieval.rrf_fusion import FusedResult

    fused = [
        FusedResult(
            doc_id=index,
            rrf_score=1.0 - index * 0.1,
            bm25_score=0.9,
            vector_score=None,
            content="完全一样的内容",
            metadata={"importance": 0.5},
        )
        for index in range(4)
    ]
    weighted = hybrid._apply_weighting(fused, 1_700_000_000.0)
    selected = hybrid._apply_mmr(weighted, 2)
    assert len(selected) == 2
    assert selected[0].doc_id == 0


def test_hybrid_relevance_path_keeps_the_rrf_order():
    hybrid = HybridRetriever(
        bm25_retriever=None, vector_retriever=None, rrf_fusion=RRFFusion()
    )
    from livingmemory.engine.retrieval.rrf_fusion import FusedResult

    fused = [
        FusedResult(
            doc_id=1,
            rrf_score=0.2,
            bm25_score=0.4,
            vector_score=None,
            content="甲",
            metadata={"importance": 0.1},
        ),
        FusedResult(
            doc_id=2,
            rrf_score=0.9,
            bm25_score=0.8,
            vector_score=None,
            content="乙",
            metadata={"importance": 0.9},
        ),
    ]
    relevance = hybrid._apply_relevance(fused)
    assert [item.doc_id for item in relevance] == [2, 1]
    assert relevance[0].score_breakdown["agentic_relevance"] == pytest.approx(1.0)
    assert math.isclose(relevance[0].final_score, 1.0)


def test_hybrid_config_keeps_the_upstream_defaults():
    hybrid = HybridRetriever(
        bm25_retriever=None, vector_retriever=None, rrf_fusion=RRFFusion()
    )
    assert hybrid.decay_rate == 0.01
    assert hybrid.score_alpha == 0.5
    assert hybrid.score_beta == 0.25
    assert hybrid.score_gamma == 0.25
    assert hybrid.mmr_lambda == 0.7
    assert hybrid.candidate_multiplier == 3
    assert hybrid.fusion_mode == "score"
    assert hybrid.fusion_bm25_weight == 0.5
    assert hybrid.fusion_agreement_bonus == 0.25
    assert hybrid.rrf_fusion.k == 60
    assert hybrid.rerank_enabled is False
