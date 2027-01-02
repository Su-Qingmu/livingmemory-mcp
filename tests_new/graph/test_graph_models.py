"""W2b2: the graph data models keep the upstream identities."""

from __future__ import annotations

from livingmemory.models.graph_models import (
    ExtractedGraph,
    GraphEdge,
    GraphEntry,
    GraphNode,
)


def test_node_key_is_type_and_canonical_value():
    node = GraphNode(node_type="topic", value="南通", canonical_value="南通")
    assert node.node_key == "topic:南通"
    assert GraphNode(node_type="p", value="A", canonical_value="a").node_key == "p:a"


def test_edge_key_carries_the_owner_and_the_semantic_key_does_not():
    edge = GraphEdge(
        source_key="topic:学习",
        target_key="fact:在南通读书",
        relation_type="describes",
        source_memory_id=7,
    )
    assert edge.edge_key == "topic:学习|describes|fact:在南通读书|7"
    assert edge.semantic_edge_key == "topic:学习|describes|fact:在南通读书"


def test_edge_defaults_match_the_upstream_values():
    edge = GraphEdge(
        source_key="a", target_key="b", relation_type="r", source_memory_id=1
    )
    assert edge.confidence == 0.8
    assert edge.weight == 1.0
    assert edge.status == "active"
    assert edge.metadata == {}


def test_entry_defaults_are_empty_collections():
    entry = GraphEntry(
        entry_key="k",
        source_memory_id=1,
        session_id=None,
        persona_id=None,
        entry_type="fact",
        content="c",
    )
    assert entry.metadata == {}
    assert entry.node_keys == []
    assert entry.relation_type is None


def test_extracted_graph_defaults_are_empty_lists():
    graph = ExtractedGraph()
    assert graph.nodes == []
    assert graph.edges == []
    assert graph.entries == []
