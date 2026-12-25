"""W2b2: the graph extractor is a line-by-line port of the upstream one."""

from __future__ import annotations

import pytest

from livingmemory.kernel.entity_resolver import EntityResolver
from livingmemory.kernel.graph_extractor import GraphExtractor
from livingmemory.models.memory_atom import AtomType, MemoryAtom


def _atom(content: str, **overrides) -> MemoryAtom:
    payload = {
        "parent_memory_id": 1,
        "atom_type": AtomType.FACTUAL,
        "content": content,
        "entities": [],
        "importance": 0.5,
        "confidence": 0.7,
    }
    payload.update(overrides)
    return MemoryAtom(**payload)


def test_entity_resolver_canonicalizes_like_upstream():
    assert EntityResolver.canonicalize("  南通， ") == "南通"
    assert EntityResolver.canonicalize("Library") == "library"
    assert EntityResolver.canonicalize("") == ""
    assert EntityResolver.dedupe_preserve_order(["A", "a", "B"]) == ["A", "B"]


def test_legacy_extraction_creates_fact_topic_and_participant_entries():
    extractor = GraphExtractor()
    graph = extractor.extract(
        1,
        "我在南通读书",
        {
            "topics": ["学习"],
            "participants": ["苏清沐"],
            "key_facts": ["在南通读书"],
        },
        None,
    )
    node_types = {node.node_type for node in graph.nodes}
    assert node_types == {"topic", "person", "fact"}
    entry_types = {entry.entry_type for entry in graph.entries}
    assert {"fact", "topic", "participant", "edge"} <= entry_types
    relations = {edge.relation_type for edge in graph.edges}
    assert {"describes", "mentioned_in"} <= relations


def test_legacy_extraction_falls_back_to_a_fact_node_for_the_summary():
    extractor = GraphExtractor()
    graph = extractor.extract(1, "只有内容", {}, None)
    assert [node.node_type for node in graph.nodes] == ["fact"]
    assert len(graph.entries) == 1
    assert graph.entries[0].entry_type == "fact"
    assert graph.entries[0].relation_type == "fact"


def test_atom_extraction_uses_the_per_atom_confidence():
    extractor = GraphExtractor()
    atom = _atom(
        "图书馆在永兴路",
        entities=["图书馆"],
        confidence=0.9,
        ttl_days=180.0,
        importance=0.7,
    )
    graph = extractor.extract(1, "内容", {}, [atom])
    facts = [entry for entry in graph.entries if entry.entry_type == "fact"]
    assert len(facts) == 1
    assert facts[0].metadata["graph_confidence"] == pytest.approx(0.9)
    assert facts[0].metadata["ttl_days"] == pytest.approx(180.0)
    assert facts[0].metadata["atom_type"] == "factual"
    assert graph.edges
    edge = graph.edges[0]
    assert edge.relation_type == "describes"
    assert edge.confidence == pytest.approx(0.9 * 0.9)


def test_atom_entities_that_are_participants_do_not_become_topics():
    extractor = GraphExtractor()
    atom = _atom("苏清沐在图书馆", entities=["苏清沐"])
    graph = extractor.extract(1, "内容", {"participants": ["苏清沐"]}, [atom])
    topics = [node for node in graph.nodes if node.node_type == "topic"]
    assert topics == []


def test_entry_keys_are_stable_and_unique():
    extractor = GraphExtractor()
    metadata = {"topics": ["学习"], "key_facts": ["在南通读书"]}
    first = extractor.extract(1, "内容", metadata, None)
    second = extractor.extract(1, "内容", metadata, None)
    keys = [entry.entry_key for entry in first.entries]
    assert keys == [entry.entry_key for entry in second.entries]
    assert len(set(keys)) == len(keys)
    assert all(len(key) == 40 for key in keys)


def test_the_upstream_defaults_bound_the_extraction():
    extractor = GraphExtractor()
    graph = extractor.extract(
        1,
        "内容",
        {
            "topics": [f"topic-{index}" for index in range(10)],
            "key_facts": [f"fact-{index}" for index in range(12)],
        },
        None,
    )
    topics = [node for node in graph.nodes if node.node_type == "topic"]
    facts = [node for node in graph.nodes if node.node_type == "fact"]
    assert len(topics) == 6
    assert len(facts) == 8


def test_the_upstream_adapter_metadata_key_is_still_written():
    extractor = GraphExtractor()
    graph = extractor.extract(1, "内容", {"adapter_id": "x"}, None)
    assert all("adapter_id" in entry.metadata for entry in graph.entries)
