"""W2b2: the graph retrieval route keeps the upstream weights and scoring."""

from __future__ import annotations

import time

import pytest
from livingmemory.engine.retrieval.graph_keyword_retriever import (
    GraphKeywordResult,
    GraphKeywordRetriever,
)
from livingmemory.engine.retrieval.graph_retriever import GraphRetriever
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
from livingmemory.models.graph_models import GraphEntry, GraphNode
from livingmemory.ports.types import MemoryDoc


class _StubKeyword:
    """A keyword retriever that returns a fixed candidate list."""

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
        if stages is not None:
            stages["tokenize"] = {"count": len(self.results), "ms": 0.0}
        return list(self.results)


def _hit(doc_id: int, score: float, content: str = "内容", metadata=None):
    return GraphKeywordResult(
        doc_id=doc_id,
        score=score,
        content=content,
        metadata=metadata or {},
    )


def _doc(doc_id: str, text: str, space_id: str = "space-a"):
    return MemoryDoc(
        doc_id=doc_id,
        text=text,
        created_at=1000.0,
        updated_at=1000.0,
        space_id=space_id,
        status="active",
        tx_from=1000.0,
    )


def _node(node_type: str, value: str) -> GraphNode:
    return GraphNode(
        node_type=node_type, value=value, canonical_value=value, metadata={}
    )


def _entry(entry_key, memory_id, content, node_keys, space_id="space-a"):
    return GraphEntry(
        entry_key=entry_key,
        source_memory_id=memory_id,
        session_id=space_id,
        persona_id=None,
        entry_type="fact",
        content=content,
        metadata={"importance": 0.5},
        node_keys=list(node_keys),
        relation_type="fact",
    )


@pytest.mark.asyncio
async def test_the_graph_score_uses_the_upstream_weights():
    now = time.time()
    hit = _hit(
        1,
        1.0,
        metadata={
            "importance": 0.5,
            "create_time": now,
            "last_access_time": now,
            "graph_confidence": 0.7,
        },
    )
    retriever = GraphRetriever(_StubKeyword([hit]), None, RRFFusion(k=60), {})
    results = await retriever.search("查询", k=5)
    assert len(results) == 1
    # 0.55 * rrf + 0.2 * importance + 0.15 * recency + 0.1 * confidence
    assert results[0].final_score == pytest.approx(0.87, abs=1e-3)
    breakdown = results[0].score_breakdown
    assert breakdown["graph_rrf_normalized"] == pytest.approx(1.0, abs=1e-6)
    assert breakdown["graph_importance"] == pytest.approx(0.5, abs=1e-6)
    assert breakdown["graph_confidence"] == pytest.approx(0.7, abs=1e-6)
    assert breakdown["graph_temporal_factor"] == pytest.approx(1.0, abs=1e-6)


@pytest.mark.asyncio
async def test_relevance_only_drops_the_weighted_terms():
    now = time.time()
    hit = _hit(
        1,
        1.0,
        metadata={
            "importance": 0.5,
            "create_time": now,
            "last_access_time": now,
            "graph_confidence": 0.7,
        },
    )
    retriever = GraphRetriever(_StubKeyword([hit]), None, RRFFusion(k=60), {})
    results = await retriever.search("查询", k=5, relevance_only=True)
    assert results[0].final_score == pytest.approx(1.0, abs=1e-6)
    assert "agentic_relevance" in results[0].score_breakdown


@pytest.mark.asyncio
async def test_the_graph_route_without_a_vector_leg_keeps_the_keyword_ranking():
    now = time.time()
    hits = [
        _hit(
            1,
            1.0,
            metadata={"create_time": now, "last_access_time": now},
        ),
        _hit(
            2,
            0.5,
            metadata={"create_time": now, "last_access_time": now},
        ),
    ]
    retriever = GraphRetriever(_StubKeyword(hits), None, RRFFusion(k=60), {})
    assert retriever.vector_enabled is False
    results = await retriever.search("查询", k=5)
    assert [item.doc_id for item in results] == [1, 2]


@pytest.mark.asyncio
async def test_the_direct_keyword_hit_keeps_the_upstream_weight(store, text_processor):
    memory_id = await store.upsert(_doc("d-1", "我在南通理工学院读书"))
    node = _node("fact", "在南通理工学院读书")
    await store.store_graph_structure(
        [node],
        [],
        [_entry("e-1", memory_id, "在南通理工学院读书", [node.node_key])],
    )
    retriever = GraphKeywordRetriever(store, text_processor, {})
    results = await retriever.search("南通", limit=10, space_ids=("space-a",))
    assert results
    assert results[0].doc_id == memory_id
    # upstream merges the match sources when the same memory is reached
    # through more than one path
    assert results[0].metadata["graph_match_source"].startswith("graph_keyword")
    assert results[0].score == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_the_neighbour_expansion_uses_the_upstream_weight(store, text_processor):
    """A node-reachable entry scores 0.7 * the upstream expansion base."""
    direct = await store.upsert(_doc("d-1", "在南通读书"))
    neighbour = await store.upsert(_doc("d-2", "无关内容"))
    node = _node("topic", "南通")
    await store.store_graph_structure(
        [node],
        [],
        [
            _entry("e-1", direct, "在南通读书", [node.node_key]),
            _entry("e-2", neighbour, "完全无关的内容", [node.node_key]),
        ],
    )
    retriever = GraphKeywordRetriever(store, text_processor, {})
    results = await retriever.search("南通", limit=10, space_ids=("space-a",))
    by_doc = {item.doc_id: item for item in results}
    assert set(by_doc) == {direct, neighbour}
    assert by_doc[direct].score == pytest.approx(1.0)
    assert by_doc[neighbour].metadata["graph_match_source"] == "graph_neighbor"
    # expansion base = min(1, 0.35 + 0.15 * 1 hit) = 0.5, weight 0.7
    assert by_doc[neighbour].score == pytest.approx(0.35, abs=1e-6)


@pytest.mark.asyncio
async def test_the_keyword_route_respects_the_space_filter(store, text_processor):
    first = await store.upsert(_doc("d-1", "在南通读书", space_id="space-a"))
    second = await store.upsert(_doc("d-2", "在南通读书", space_id="space-b"))
    node = _node("fact", "在南通读书")
    await store.store_graph_structure(
        [node],
        [],
        [
            _entry("e-1", first, "在南通读书", [node.node_key], space_id="space-a"),
            _entry("e-2", second, "在南通读书", [node.node_key], space_id="space-b"),
        ],
    )
    retriever = GraphKeywordRetriever(store, text_processor, {})
    results = await retriever.search("南通", limit=10, space_ids=("space-a",))
    assert [item.doc_id for item in results] == [first]
