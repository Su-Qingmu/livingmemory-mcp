"""Independent-review fixes (Issue #5): failure paths and boundary combos.

Covers extraction failure degradation, forget retry cleanup, the persona
entrance, cross-space structural filtering, archive口径 unification,
shared-node survival, C4 status inference and the C5 short-query guard.
"""

from __future__ import annotations

import pytest
from livingmemory.migrations.documents_importer import convert_row
from livingmemory.migrations.legacy_reader import LegacyDocumentRow
from livingmemory.models.graph_models import GraphEdge, GraphEntry, GraphNode
from livingmemory.models.json_utils import safe_json_dict
from livingmemory.ports.context import SpaceGrant
from livingmemory.ports.errors import InvalidRequestError
from livingmemory.ports.types import MemoryPatch, MemoryWrite, SearchSpec
from livingmemory.storage.graph_store import _scope_clause

from .conftest import make_ctx

BOTH_SPACES = (
    SpaceGrant("space-a", can_read=True, can_write=True),
    SpaceGrant("space-b", can_read=True, can_write=True),
)


# -- write failure semantics ---------------------------------------------------


@pytest.mark.asyncio
async def test_extraction_failure_degrades_to_document_only_write(service):
    ctx = make_ctx()

    def boom(*args, **kwargs):
        raise RuntimeError("extractor exploded")

    service.writer.graph_extractor.extract = boom
    result = await service.writer.write(
        ctx, MemoryWrite(text="抽取失败也要落地的记忆", space_id="space-a")
    )
    assert result.graph_degraded is True
    assert result.graph_entries == 0
    assert isinstance(result.graph_entries, int)
    doc = await service.store.get(result.memory_id)
    assert doc is not None
    assert doc.metadata["graph_degraded"] is True
    assert doc.metadata["graph_error"] == "RuntimeError"
    hits = await service.search.search(
        ctx, SearchSpec(query="抽取失败", routes=("bm25",))
    )
    assert [hit.memory_id for hit in hits.hits] == [result.memory_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write",
    [
        MemoryWrite(text="类型错误", space_id="space-a", metadata={"topics": 123}),
        MemoryWrite(text="类型错误", space_id="space-a", metadata={"topics": "北京"}),
        MemoryWrite(
            text="类型错误",
            space_id="space-a",
            metadata={"canonical_summary": ["x"]},
        ),
        MemoryWrite(text="孤代理\ud800文本", space_id="space-a"),
        MemoryWrite(text="类型错误", space_id="space-a", metadata={"bad": object()}),
    ],
)
async def test_input_type_errors_are_invalid_request_not_500(service, write):
    ctx = make_ctx()
    with pytest.raises(InvalidRequestError):
        await service.writer.write(ctx, write)
    rows = await service.store._fetchall(
        service.store._reader, "SELECT COUNT(*) FROM documents", ()
    )
    assert rows[0][0] == 0


@pytest.mark.asyncio
async def test_forget_rolls_back_as_one_transaction(service, monkeypatch):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx,
        MemoryWrite(
            text="忘记失败要整体回滚",
            space_id="space-a",
            source={"role": "user", "content": "原文"},
        ),
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("graph delete failed")

    monkeypatch.setattr(service.store, "delete_graph_for_memory", boom)
    with pytest.raises(RuntimeError):
        await service.writer.forget(ctx, [written.memory_id])
    doc = await service.store.get(written.memory_id)
    assert doc is not None and doc.status == "active"
    assert (await service.store.graph_stats())["graph_entries"] >= 1
    assert await service.store.get_memory_source(written.memory_id) is not None


@pytest.mark.asyncio
async def test_forget_retry_cleans_residue_of_deleted_row(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx,
        MemoryWrite(
            text="半成品删除的记忆",
            space_id="space-a",
            source={"role": "user", "content": "原文残留"},
            atoms=(
                {
                    "atom_type": "fact",
                    "content": "半成品原子",
                    "entities": ["半成品"],
                },
            ),
        ),
    )
    # Simulate the old half-deleted state: document deleted, residue left.
    await service.store.delete(written.memory_id, hard=False)
    assert (await service.store.graph_stats())["graph_entries"] >= 1

    assert await service.writer.forget(ctx, [written.memory_id]) == 1
    stats = await service.store.graph_stats()
    assert stats["graph_entries"] == 0
    assert stats["graph_nodes"] == 0
    assert await service.store.get_memory_source(written.memory_id) is None
    assert await service.store.list_atoms_by_parent(written.memory_id) == []
    # Fully cleaned: a further forget is a no-op.
    assert await service.writer.forget(ctx, [written.memory_id]) == 0


@pytest.mark.asyncio
async def test_update_text_reextracts_the_graph(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx,
        MemoryWrite(text="旧主题南通的记忆", space_id="space-a", topics=("南通",)),
    )
    updated = await service.writer.update(
        ctx,
        written.memory_id,
        MemoryPatch(text="新主题苏州的记忆", topics=("苏州",)),
    )
    assert isinstance(updated.graph_entries, int)
    assert updated.graph_entries >= 1
    assert updated.graph_degraded is False
    new_hits = await service.search.search(
        ctx, SearchSpec(query="苏州", routes=("graph",))
    )
    assert [hit.memory_id for hit in new_hits.hits] == [written.memory_id]
    rows = await service.store._fetchall(
        service.store._reader,
        "SELECT content FROM graph_entries WHERE source_memory_id = ?",
        (written.memory_id,),
    )
    assert rows
    assert all("南通" not in str(row[0]) for row in rows)


# -- persona entrance ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["bm25", "graph", "hybrid"])
async def test_persona_filter_reaches_every_route(service, route):
    ctx = make_ctx()
    mine = await service.writer.write(
        ctx,
        MemoryWrite(
            text="南通人格过滤记忆甲", space_id="space-a", persona_id="persona-a"
        ),
    )
    await service.writer.write(
        ctx,
        MemoryWrite(
            text="南通人格过滤记忆乙", space_id="space-a", persona_id="persona-b"
        ),
    )
    result = await service.search.search(
        ctx,
        SearchSpec(query="南通", routes=(route,), persona_id="persona-a", k=10),
    )
    assert [hit.memory_id for hit in result.hits] == [mine.memory_id]
    recalled = await service.recall.recall(ctx, "南通", k=10, persona_id="persona-a")
    assert [hit.memory_id for hit in recalled.hits] == [mine.memory_id]
    with pytest.raises(InvalidRequestError):
        await service.search.search(ctx, SearchSpec(query="南通", persona_id="  "))


# -- C5 short-query guard ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["bm25", "graph"])
async def test_two_char_query_hits_split_compound(service, route):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="北边和京城的天气", space_id="space-a")
    )
    result = await service.search.search(ctx, SearchSpec(query="北京", routes=(route,)))
    assert written.memory_id in [hit.memory_id for hit in result.hits]
    single = await service.search.search(ctx, SearchSpec(query="北", routes=(route,)))
    assert written.memory_id in [hit.memory_id for hit in single.hits]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["bm25", "graph"])
async def test_hello_hits_hello_world(service, route):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="hello-world example note", space_id="space-a")
    )
    result = await service.search.search(
        ctx, SearchSpec(query="hello", routes=(route,))
    )
    assert written.memory_id in [hit.memory_id for hit in result.hits]


# -- cross-space structural layer ---------------------------------------------------


def _node(value: str) -> GraphNode:
    return GraphNode(node_type="topic", value=value, canonical_value=value)


@pytest.mark.asyncio
async def test_other_space_edge_cannot_bridge(store):
    # space-a owns node 甲; space-b owns the 甲-乙 edge and node 乙.
    await store.store_graph_structure(
        [_node("甲")],
        [],
        [
            GraphEntry(
                entry_key="a-entry",
                source_memory_id=9001,
                session_id="space-a",
                persona_id=None,
                entry_type="topic",
                content="甲 in space a",
                node_keys=["topic:甲"],
            )
        ],
    )
    await store.store_graph_structure(
        [_node("甲"), _node("乙")],
        [
            GraphEdge(
                source_key="topic:甲",
                target_key="topic:乙",
                relation_type="describes",
                source_memory_id=9002,
            )
        ],
        [
            GraphEntry(
                entry_key="b-edge-entry",
                source_memory_id=9002,
                session_id="space-b",
                persona_id=None,
                entry_type="edge",
                content="甲 describes 乙",
                node_keys=["topic:甲", "topic:乙"],
                relation_type="describes",
            )
        ],
    )
    a_nodes = await store.search_graph_node_ids(
        ["甲"], limit=10, space_ids=("space-a",)
    )
    assert len(a_nodes) == 1
    # Node 乙 is only linked from space-b: invisible from space-a.
    assert (
        await store.search_graph_node_ids(["乙"], limit=10, space_ids=("space-a",))
        == []
    )
    assert (
        len(await store.search_graph_node_ids(["乙"], limit=10, space_ids=("space-b",)))
        == 1
    )
    # The space-b edge does not bridge 甲 -> 乙 inside space-a.
    assert (
        await store.list_graph_neighbor_node_ids(
            a_nodes, limit=10, space_ids=("space-a",)
        )
        == []
    )
    bridged = await store.list_graph_neighbor_node_ids(
        a_nodes, limit=10, space_ids=("space-b",)
    )
    assert len(bridged) == 1


def test_scope_clause_normalizes_like_upstream():
    assert _scope_clause("ge.session_id", " space1 ") == (
        "ge.session_id = ?",
        ["space1"],
    )
    assert _scope_clause("ge.session_id", [" "]) == ("", [])
    assert _scope_clause("ge.session_id", [" a ", "a", "b", ""]) == (
        "ge.session_id IN (?,?)",
        ["a", "b"],
    )
    assert _scope_clause("ge.session_id", None) == ("", [])


# -- archive口径 + shared node -------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_node_survives_one_side_archived(service):
    ctx = make_ctx()
    first = await service.writer.write(
        ctx,
        MemoryWrite(text="共享主题南通甲", space_id="space-a", topics=("南通",)),
    )
    second = await service.writer.write(
        ctx,
        MemoryWrite(text="共享主题南通乙", space_id="space-a", topics=("南通",)),
    )
    await service.writer.archive(ctx, [first.memory_id])
    result = await service.search.search(
        ctx, SearchSpec(query="南通", routes=("graph",), k=10)
    )
    assert [hit.memory_id for hit in result.hits] == [second.memory_id]
    # Archived never recalls, even with include_superseded.
    widened = await service.search.search(
        ctx,
        SearchSpec(query="南通", routes=("graph",), k=10, include_superseded=True),
    )
    assert [hit.memory_id for hit in widened.hits] == [second.memory_id]


@pytest.mark.asyncio
async def test_superseded_graph_recall_follows_include_superseded(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx,
        MemoryWrite(text="被取代的苏州记忆", space_id="space-a", topics=("苏州",)),
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="新的苏州记忆", space_id="space-a", topics=("苏州",))
    )
    await service.writer.supersede(ctx, old.memory_id, by_memory_id=new.memory_id)
    default = await service.search.search(
        ctx, SearchSpec(query="苏州", routes=("graph",), k=10)
    )
    assert [hit.memory_id for hit in default.hits] == [new.memory_id]
    widened = await service.search.search(
        ctx,
        SearchSpec(query="苏州", routes=("graph",), k=10, include_superseded=True),
    )
    assert {hit.memory_id for hit in widened.hits} == {
        old.memory_id,
        new.memory_id,
    }
    # BM25 route agrees on the same口径.
    bm25 = await service.search.search(
        ctx,
        SearchSpec(query="苏州", routes=("bm25",), k=10, include_superseded=True),
    )
    assert old.memory_id in [hit.memory_id for hit in bm25.hits]


# -- C4 status inference -------------------------------------------------------------


def _legacy(metadata: str) -> LegacyDocumentRow:
    return LegacyDocumentRow(
        id=7,
        doc_id="legacy-doc",
        text="legacy text",
        metadata=metadata,
        created_at="2026-01-01 10:00:00",
        updated_at="2026-01-01 11:00:00",
    )


def test_c4_unknown_status_is_not_inferred_active():
    result = convert_row(_legacy('{"status": "weird-legacy"}'))
    assert result.doc.status == "archived"
    assert result.doc.metadata["legacy_status"] == "weird-legacy"
    assert "status" not in result.doc.metadata


def test_c4_missing_status_with_supersede_markers_stays_active():
    result = convert_row(_legacy('{"superseded_by": 5, "superseded_at": 1760001000.0}'))
    assert result.doc.status == "active"
    assert result.doc.superseded_by == 5
    assert result.doc.tx_to == 1760001000.0


def test_c4_null_status_is_active_and_valid_status_promotes():
    assert convert_row(_legacy('{"status": null}')).doc.status == "active"
    assert convert_row(_legacy('{"status": "deleted"}')).doc.status == "deleted"
    empty = convert_row(_legacy('{"status": ""}'))
    assert empty.doc.status == "archived"
    assert empty.doc.metadata["legacy_status"] == ""


def test_json_utils_bytes_deviation_is_registered_behaviour():
    assert safe_json_dict(b'{"a": 1}') == {"a": 1}
    assert safe_json_dict(bytearray(b'{"a": 2}')) == {"a": 2}
    assert safe_json_dict(b"not json") == {}
