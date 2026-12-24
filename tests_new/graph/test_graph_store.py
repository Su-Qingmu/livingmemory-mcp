"""W2b2: the graph storage layer (scope filter, pruning, expansion)."""
from __future__ import annotations

import pytest

from livingmemory.models.graph_models import GraphEdge, GraphEntry, GraphNode
from livingmemory.ports.types import MemoryDoc


def _doc(doc_id: str, text: str, space_id: str = "space-a", status: str = "active"):
    return MemoryDoc(
        doc_id=doc_id,
        text=text,
        created_at=1000.0,
        updated_at=1000.0,
        space_id=space_id,
        status=status,
        tx_from=1000.0,
    )


def _node(node_type: str, value: str) -> GraphNode:
    return GraphNode(
        node_type=node_type, value=value, canonical_value=value, metadata={}
    )


def _entry(
    entry_key: str,
    memory_id: int,
    space_id: str,
    content: str,
    node_keys: list[str],
    *,
    persona_id: str | None = None,
) -> GraphEntry:
    return GraphEntry(
        entry_key=entry_key,
        source_memory_id=memory_id,
        session_id=space_id,
        persona_id=persona_id,
        entry_type="fact",
        content=content,
        metadata={"importance": 0.5},
        node_keys=list(node_keys),
        relation_type="fact",
    )


@pytest.mark.asyncio
async def test_store_graph_structure_writes_nodes_entries_and_fts_rows(store):
    memory_id = await store.upsert(_doc("d-1", "我在南通理工学院读书"))
    node = _node("fact", "在南通理工学院读书")
    entry = _entry("e-1", memory_id, "space-a", "在南通理工学院读书", [node.node_key])

    entry_ids = await store.store_graph_structure([node], [], [entry])
    assert entry_ids

    rows = await store._fetchall(
        store._reader, "SELECT entry_key, session_id FROM graph_entries", ()
    )
    assert rows == [("e-1", "space-a")]
    fts_rows = await store._fetchall(
        store._reader, "SELECT entry_id FROM livingmemory_graph_entries_fts", ()
    )
    assert len(fts_rows) == 1
    linked = await store._fetchall(
        store._reader, "SELECT node_id FROM graph_entry_nodes", ()
    )
    assert len(linked) == 1


@pytest.mark.asyncio
async def test_the_scope_filter_hides_the_entries_of_another_space(store):
    memory_id = await store.upsert(_doc("d-1", "在南通读书", space_id="space-a"))
    other_id = await store.upsert(_doc("d-2", "在南通读书", space_id="space-b"))
    node = _node("fact", "在南通读书")
    await store.store_graph_structure(
        [node],
        [],
        [
            _entry("e-1", memory_id, "space-a", "在南通读书", [node.node_key]),
            _entry("e-2", other_id, "space-b", "在南通读书", [node.node_key]),
        ],
    )

    hits = await store.search_graph_entries(
        '"南通"', limit=10, space_ids=("space-a",)
    )
    assert [hit["entry_id"] for hit in hits] == [1]
    hits_both = await store.search_graph_entries(
        '"南通"', limit=10, space_ids=("space-a", "space-b")
    )
    assert len(hits_both) == 2
    unscoped = await store.search_graph_entries('"南通"', limit=10)
    assert len(unscoped) == 2


@pytest.mark.asyncio
async def test_the_persona_filter_is_applied(store):
    memory_id = await store.upsert(_doc("d-1", "在南通读书"))
    node = _node("fact", "在南通读书")
    await store.store_graph_structure(
        [node],
        [],
        [
            _entry("e-1", memory_id, "space-a", "在南通读书", [node.node_key]),
            _entry(
                "e-2",
                memory_id,
                "space-a",
                "在南通读书",
                [node.node_key],
                persona_id="persona-b",
            ),
        ],
    )
    hits = await store.search_graph_entries(
        '"南通"', limit=10, space_ids=("space-a",), persona_id="persona-b"
    )
    assert [hit["entry_id"] for hit in hits] == [2]


@pytest.mark.asyncio
async def test_archived_memories_are_excluded_from_the_graph_hits(store):
    memory_id = await store.upsert(_doc("d-1", "在南通读书"))
    node = _node("fact", "在南通读书")
    await store.store_graph_structure(
        [node], [], [_entry("e-1", memory_id, "space-a", "在南通读书", [node.node_key])]
    )
    assert await store.search_graph_entries('"南通"', limit=10)

    await store.update_fields(memory_id, {"status": "archived"})
    assert await store.search_graph_entries('"南通"', limit=10) == []


@pytest.mark.asyncio
async def test_the_node_lookup_matches_the_canonical_value(store):
    memory_id = await store.upsert(_doc("d-1", "在南通读书"))
    node = _node("topic", "南通")
    await store.store_graph_structure(
        [node], [], [_entry("e-1", memory_id, "space-a", "在南通读书", [node.node_key])]
    )
    node_ids = await store.search_graph_node_ids(["南通"], limit=10)
    assert len(node_ids) == 1
    assert await store.search_graph_node_ids(["北京"], limit=10) == []


@pytest.mark.asyncio
async def test_delete_graph_for_memory_prunes_the_orphan_nodes(store):
    memory_id = await store.upsert(_doc("d-1", "在南通读书"))
    node = _node("topic", "南通")
    await store.store_graph_structure(
        [node], [], [_entry("e-1", memory_id, "space-a", "在南通读书", [node.node_key])]
    )
    stats = await store.graph_stats()
    assert stats == {"graph_nodes": 1, "graph_edges": 0, "graph_entries": 1}

    assert await store.delete_graph_for_memory(memory_id) == 1
    stats = await store.graph_stats()
    assert stats == {"graph_nodes": 0, "graph_edges": 0, "graph_entries": 0}


@pytest.mark.asyncio
async def test_a_shared_node_survives_the_delete_of_one_memory(store):
    first = await store.upsert(_doc("d-1", "在南通读书"))
    second = await store.upsert(_doc("d-2", "在南通工作"))
    node = _node("topic", "南通")
    await store.store_graph_structure(
        [node],
        [],
        [
            _entry("e-1", first, "space-a", "在南通读书", [node.node_key]),
            _entry("e-2", second, "space-a", "在南通工作", [node.node_key]),
        ],
    )
    assert await store.delete_graph_for_memory(first) == 1
    stats = await store.graph_stats()
    assert stats["graph_nodes"] == 1
    assert stats["graph_entries"] == 1


@pytest.mark.asyncio
async def test_the_neighbour_expansion_follows_the_active_edges(store):
    memory_id = await store.upsert(_doc("d-1", "在南通读书"))
    source = _node("topic", "学习")
    target = _node("fact", "在南通读书")
    await store.store_graph_structure(
        [source, target],
        [
            GraphEdge(
                source_key=source.node_key,
                target_key=target.node_key,
                relation_type="describes",
                source_memory_id=memory_id,
                confidence=0.82,
            )
        ],
        [_entry("e-1", memory_id, "space-a", "在南通读书", [target.node_key])],
    )
    source_ids = await store.search_graph_node_ids(["学习"], limit=10)
    neighbours = await store.list_graph_neighbor_node_ids(source_ids, limit=10)
    assert len(neighbours) == 1
    hits = await store.list_graph_entries_for_nodes(
        neighbours, limit=10, space_ids=("space-a",)
    )
    assert [hit["source_memory_id"] for hit in hits] == [memory_id]
    assert hits[0]["hub_penalty"] <= 1.0