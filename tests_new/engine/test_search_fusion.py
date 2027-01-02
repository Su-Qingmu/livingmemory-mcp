"""Multi-route fusion in MemorySearch.search (port layer).

Regression: candidates used to be concatenated in route order and sliced
[:k], so when bm25 (or hybrid) filled the top-k, vector/graph hits never
entered and cross-route duplicates were returned twice.  These tests pin
the reciprocal-rank fusion that replaced the concatenation, and the
single-route behaviour that must stay byte-identical.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
from livingmemory.engine.search import MemorySearch
from livingmemory.ports.types import SearchSpec

from .conftest import make_ctx


def _item(doc_id, score):
    return SimpleNamespace(
        doc_id=doc_id, content=f"记忆{doc_id}", score=score, metadata={}
    )


def _final_item(doc_id, score):
    return SimpleNamespace(
        doc_id=doc_id, content=f"记忆{doc_id}", final_score=score, metadata={}
    )


class FakeStore:
    async def get_many(self, ids):
        return [
            SimpleNamespace(
                memory_id=i,
                space_id="space-a",
                created_at=1000.0 + i,
                importance=0.5,
                doc_id=f"doc-{i}",
            )
            for i in ids
        ]

    async def touch_access(self, ids):  # pragma: no cover - not exercised
        raise AssertionError("track_access is off in these tests")


class FakeRoute:
    """bm25 / vector shape: search(ctx, query, limit=...) -> score items."""

    def __init__(self, items):
        self.items = items

    async def search(self, ctx, query, limit=None, **kwargs):
        return self.items[:limit] if limit else self.items


class FakeGraph:
    def __init__(self, items):
        self.items = items

    async def search(self, query, k=None, **kwargs):
        return self.items[:k] if k else self.items


class FakeHybrid:
    """Hybrid shape plus the vector route and RRF constant search() reads."""

    def __init__(self, items=(), vector_items=(), rrf_k=60):
        self.items = list(items)
        self.vector_retriever = FakeRoute(list(vector_items))
        self.rrf_fusion = RRFFusion(k=rrf_k)

    async def search(self, ctx, query, k=None, **kwargs):
        return self.items[:k] if k else self.items


def make_search(*, bm25=(), vector=(), graph=(), hybrid=(), rrf_k=60):
    return MemorySearch(
        store=FakeStore(),
        bm25_retriever=FakeRoute(list(bm25)),
        hybrid_retriever=FakeHybrid(hybrid, vector, rrf_k=rrf_k),
        vector_index=SimpleNamespace(enabled=True),
        graph_retriever=FakeGraph(list(graph)),
    )


@pytest.mark.asyncio
async def test_vector_and_graph_enter_top_k_when_bm25_fills_it():
    search = make_search(
        bm25=[_item(i, 10.0 - i) for i in range(1, 9)],
        vector=[_item(100 + i, 0.9 - i / 100) for i in range(1, 9)],
        graph=[_final_item(200 + i, 5.0 - i) for i in range(1, 9)],
    )
    result = await search.search(
        make_ctx(), SearchSpec(query="q", k=5, routes=("bm25", "vector", "graph"))
    )
    ids = [hit.memory_id for hit in result.hits]
    # Each route's rank-1 hit ties at 1/(60+1); route order breaks the tie.
    assert ids == [1, 101, 201, 2, 102]
    assert result.route_stats == {"bm25": 8, "vector": 8, "graph": 8, "hybrid": 0}


@pytest.mark.asyncio
async def test_graph_enters_top_k_after_hybrid():
    search = make_search(
        hybrid=[_final_item(i, 1.0 - i / 10) for i in (1, 2, 3)],
        graph=[_final_item(99, 0.5), _final_item(98, 0.4)],
    )
    result = await search.search(
        make_ctx(), SearchSpec(query="q", k=3, routes=("hybrid", "graph"))
    )
    ids = [hit.memory_id for hit in result.hits]
    assert 99 in ids
    assert len(ids) == 3


@pytest.mark.asyncio
async def test_duplicate_across_routes_is_merged_and_boosted():
    search = make_search(
        bm25=[_item(1, 9.0), _item(2, 8.0), _item(3, 7.0)],
        graph=[_final_item(3, 0.9), _final_item(4, 0.8)],
    )
    result = await search.search(
        make_ctx(), SearchSpec(query="q", k=3, routes=("bm25", "graph"))
    )
    ids = [hit.memory_id for hit in result.hits]
    assert ids.count(3) == 1
    # bm25 rank 3 + graph rank 1 beats bm25 rank 1 alone.
    assert ids[0] == 3
    merged = result.hits[0]
    assert merged.score == pytest.approx(1 / 63 + 1 / 61)
    assert merged.route == "bm25"  # first contributing route (frozen port type)
    assert merged.metadata["fusion_routes"] == ["bm25", "graph"]
    assert merged.metadata["fusion_ranks"] == {"bm25": 3, "graph": 1}
    assert merged.metadata["fusion_route_scores"] == {"bm25": 7.0, "graph": 0.9}


@pytest.mark.asyncio
async def test_single_route_order_scores_and_metadata_unchanged():
    search = make_search(bm25=[_item(2, 8.0), _item(1, 9.5), _item(3, 7.25)])
    result = await search.search(
        make_ctx(), SearchSpec(query="q", k=2, routes=("bm25",))
    )
    assert [(hit.memory_id, hit.score, hit.route) for hit in result.hits] == [
        (2, 8.0, "bm25"),
        (1, 9.5, "bm25"),
    ]
    assert all("fusion_routes" not in hit.metadata for hit in result.hits)


@pytest.mark.asyncio
async def test_empty_second_route_keeps_single_route_scores():
    """bm25+graph with no graph hits degrades to plain bm25, scores intact."""
    search = make_search(bm25=[_item(1, 9.0), _item(2, 8.0)], graph=[])
    result = await search.search(
        make_ctx(), SearchSpec(query="q", k=5, routes=("bm25", "graph"))
    )
    assert [(hit.memory_id, hit.score) for hit in result.hits] == [
        (1, 9.0),
        (2, 8.0),
    ]


@pytest.mark.asyncio
async def test_min_similarity_drops_only_the_vector_contribution():
    search = make_search(
        bm25=[_item(1, 9.0), _item(2, 8.0)],
        vector=[_item(2, 0.1), _item(3, 0.9)],
    )
    result = await search.search(
        make_ctx(),
        SearchSpec(query="q", k=5, routes=("bm25", "vector"), min_similarity=0.5),
    )
    by_id = {hit.memory_id: hit for hit in result.hits}
    # 2 survives via bm25 but gets no vector boost; 3 enters via vector.
    assert by_id[2].metadata["fusion_routes"] == ["bm25"]
    assert by_id[2].score == pytest.approx(1 / 62)
    assert by_id[3].metadata["fusion_routes"] == ["vector"]


@pytest.mark.asyncio
async def test_vector_only_hit_below_min_similarity_is_dropped():
    search = make_search(bm25=[_item(1, 9.0)], vector=[_item(9, 0.1)])
    result = await search.search(
        make_ctx(),
        SearchSpec(query="q", k=5, routes=("bm25", "vector"), min_similarity=0.5),
    )
    # After filtering only bm25 contributes, so its score is untouched.
    assert [(hit.memory_id, hit.score) for hit in result.hits] == [(1, 9.0)]


@pytest.mark.asyncio
async def test_excluded_id_neither_appears_nor_boosts():
    search = make_search(
        bm25=[_item(1, 9.0), _item(2, 8.0), _item(3, 7.0)],
        graph=[_final_item(3, 0.9), _final_item(4, 0.8)],
    )
    result = await search.search(
        make_ctx(),
        SearchSpec(query="q", k=3, routes=("bm25", "graph"), exclude_ids=(3,)),
    )
    ids = [hit.memory_id for hit in result.hits]
    assert 3 not in ids
    assert 4 in ids


@pytest.mark.asyncio
async def test_fusion_reuses_the_configured_rrf_k():
    search = make_search(
        bm25=[_item(1, 9.0)],
        graph=[_final_item(2, 0.9)],
        rrf_k=10,
    )
    result = await search.search(
        make_ctx(), SearchSpec(query="q", k=2, routes=("bm25", "graph"))
    )
    assert [hit.score for hit in result.hits] == [
        pytest.approx(1 / 11),
        pytest.approx(1 / 11),
    ]
