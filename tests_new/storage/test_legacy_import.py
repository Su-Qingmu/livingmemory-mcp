"""M1.5 storage port tests: import_legacy_rows / rebuild_fts_table (ADR-023).

Covers the frozen contract of ports-contract.md section 11:
whitelist validation, column/width validation, unique-key conflicts,
transaction rollback, tx-handle joining, FTS rebuild idempotency and the
placeholder binding rule.
"""

from __future__ import annotations

import pytest

from livingmemory.ports.document_store import (
    PORTABLE_FTS_TABLES,
    PORTABLE_LEGACY_TABLES,
    DocumentStore,
)
from livingmemory.ports.errors import ClosedError, ConflictError, InvalidRequestError
from livingmemory.storage import create_document_store
from livingmemory.storage.legacy_import import portable_table_rows

pytestmark = pytest.mark.asyncio

NODE_COLUMNS = (
    "id",
    "node_key",
    "node_type",
    "node_value",
    "canonical_value",
    "metadata",
    "created_at",
    "updated_at",
)

ATOM_COLUMNS = (
    "id",
    "parent_memory_id",
    "atom_type",
    "content",
    "entities",
    "importance",
    "confidence",
    "created_at",
    "last_accessed_at",
    "last_reinforced_at",
    "event_time",
    "ttl_days",
    "expires_at",
    "status",
    "reinforcement_count",
    "decay_type",
    "session_id",
    "persona_id",
    "metadata",
)


def _node(node_id: int, key: str, value: str = "Alice") -> tuple:
    return (node_id, key, "person", value, value, "{}", "2026-01-01", "2026-01-01")


def _atom(atom_id: int, parent: int, content: str = "Alice likes tea") -> tuple:
    return (
        atom_id,
        parent,
        "fact",
        content,
        "[]",
        0.5,
        0.7,
        100.0,
        200.0,
        None,
        None,
        30.0,
        300.0,
        "active",
        0,
        "exponential",
        None,
        None,
        "{}",
    )


async def test_store_satisfies_the_extended_port(store):
    assert isinstance(store, DocumentStore)
    assert hasattr(store, "import_legacy_rows")
    assert hasattr(store, "rebuild_fts_table")


async def test_frozen_sets_are_used_for_validation(store):
    assert "memory_atoms" in PORTABLE_LEGACY_TABLES
    assert "documents" not in PORTABLE_LEGACY_TABLES
    assert "livingmemory_memories_fts" not in PORTABLE_FTS_TABLES
    with pytest.raises(InvalidRequestError):
        await store.import_legacy_rows("documents", ("doc_id",), [("x",)])
    with pytest.raises(InvalidRequestError):
        await store.rebuild_fts_table("livingmemory_memories_fts")


async def test_import_rejects_unknown_column(store):
    with pytest.raises(InvalidRequestError):
        await store.import_legacy_rows(
            "graph_nodes", NODE_COLUMNS + ("not_a_column",), [_node(1, "k1") + ("x",)]
        )
    rows = await portable_table_rows(store, "graph_nodes", ("id",))
    assert rows == []


async def test_import_rejects_row_width_mismatch(store):
    with pytest.raises(InvalidRequestError):
        await store.import_legacy_rows(
            "graph_nodes", NODE_COLUMNS, [(_node(1, "k1")[:-1])]
        )
    with pytest.raises(InvalidRequestError):
        await store.import_legacy_rows(
            "graph_nodes", NODE_COLUMNS, [_node(1, "k1"), ()]
        )
    rows = await portable_table_rows(store, "graph_nodes", ("id",))
    assert rows == []


async def test_import_rejects_empty_columns(store):
    with pytest.raises(InvalidRequestError):
        await store.import_legacy_rows("graph_nodes", (), [])


async def test_unique_conflict_raises_conflict_and_rolls_back(store):
    assert (
        await store.import_legacy_rows("graph_nodes", NODE_COLUMNS, [_node(1, "k1")])
        == 1
    )
    with pytest.raises(ConflictError):
        await store.import_legacy_rows(
            "graph_nodes", NODE_COLUMNS, [_node(2, "k2"), _node(3, "k1")]
        )
    # the failed batch was rolled back completely
    rows = await portable_table_rows(store, "graph_nodes", ("id", "node_key"))
    assert rows == [(1, "k1")]


async def test_values_are_bound_as_placeholders(store):
    nasty = "Robert'); DROP TABLE graph_nodes; --"
    assert (
        await store.import_legacy_rows(
            "graph_nodes", NODE_COLUMNS, [_node(1, "k1", nasty)]
        )
        == 1
    )
    rows = await portable_table_rows(store, "graph_nodes", ("node_value",))
    assert rows == [(nasty,)]


async def test_tx_handle_joins_the_caller_transaction(store):
    async with store.transaction() as tx:
        assert (
            await store.import_legacy_rows(
                "graph_nodes", NODE_COLUMNS, [_node(1, "k1")], tx=tx
            )
            == 1
        )
        inside = await portable_table_rows(store, "graph_nodes", ("id",), tx=tx)
        assert inside == [(1,)]
    after = await portable_table_rows(store, "graph_nodes", ("id",))
    assert after == [(1,)]


async def test_caller_rollback_discards_the_imported_rows(store):
    with pytest.raises(RuntimeError):
        async with store.transaction() as tx:
            await store.import_legacy_rows(
                "graph_nodes", NODE_COLUMNS, [_node(1, "k1")], tx=tx
            )
            raise RuntimeError("boom")
    rows = await portable_table_rows(store, "graph_nodes", ("id",))
    assert rows == []


async def test_import_rolls_back_when_a_later_row_fails(store):
    with pytest.raises(ConflictError):
        await store.import_legacy_rows(
            "graph_nodes",
            NODE_COLUMNS,
            [_node(1, "k1"), _node(2, "k1")],
        )
    rows = await portable_table_rows(store, "graph_nodes", ("id",))
    assert rows == []


async def test_closed_store_raises_closed(tmp_path, text_processor):
    store = create_document_store(
        str(tmp_path / "closed.db"), text_processor=text_processor
    )
    with pytest.raises(ClosedError):
        await store.import_legacy_rows("graph_nodes", NODE_COLUMNS, [_node(1, "k1")])
    await store.initialize()
    await store.migrate()
    await store.close()
    with pytest.raises(ClosedError):
        await store.import_legacy_rows("graph_nodes", NODE_COLUMNS, [_node(1, "k1")])
    with pytest.raises(ClosedError):
        await store.rebuild_fts_table("memory_atoms_fts")


async def test_rebuild_fts_table_is_idempotent(store):
    await store.import_legacy_rows(
        "memory_atoms", ATOM_COLUMNS, [_atom(1, 1), _atom(2, 1, "Bob likes coffee")]
    )
    first = await store.rebuild_fts_table("memory_atoms_fts", batch_size=1)
    assert first == 2
    second = await store.rebuild_fts_table("memory_atoms_fts", batch_size=1)
    assert second == 2
    rows = await portable_table_rows(store, "memory_atoms_fts", ("atom_id",))
    assert sorted(row[0] for row in rows) == [1, 2]


async def test_rebuild_fts_table_content_is_kernel_preprocessed(store):
    await store.import_legacy_rows(
        "memory_atoms", ATOM_COLUMNS, [_atom(1, 1, "用户喜欢喝茶")]
    )
    await store.rebuild_fts_table("memory_atoms_fts")
    rows = await portable_table_rows(store, "memory_atoms_fts", ("content",))
    content = rows[0][0]
    # kernel preprocessing: tokens + CJK bigrams, not the raw text
    assert "喜欢" in content
    assert "户喜" in content  # CJK bigram
    assert content != "用户喜欢喝茶"


async def test_rebuild_fts_table_keeps_latin_tokens(store):
    await store.import_legacy_rows(
        "memory_atoms", ATOM_COLUMNS, [_atom(1, 1, "Alice likes tea")]
    )
    await store.rebuild_fts_table("memory_atoms_fts")
    rows = await portable_table_rows(store, "memory_atoms_fts", ("content",))
    assert rows[0][0] == "Alice likes tea"


async def test_import_path_does_not_enforce_foreign_keys(store):
    """The migration path must be able to write dangling rows.

    The frozen schema declares foreign keys, but the standalone writer
    never enables FK enforcement (PRAGMA foreign_keys is a no-op inside
    the migration transaction), so a legacy row pointing at a deleted
    document can be migrated and reported as a dangling relation.
    """
    assert (
        await store.import_legacy_rows("memory_atoms", ATOM_COLUMNS, [_atom(1, 999)])
        == 1
    )
    rows = await portable_table_rows(store, "memory_atoms", ("id", "parent_memory_id"))
    assert rows == [(1, 999)]
    # the writer connection does not enforce foreign keys
    for connection in (store._writer, store._reader):
        cursor = await connection.execute("PRAGMA foreign_keys")
        row = await cursor.fetchone()
        await cursor.close()
        assert int(row[0]) == 0


async def test_rebuild_fts_table_rejects_bad_batch_size(store):
    with pytest.raises(InvalidRequestError):
        await store.rebuild_fts_table("memory_atoms_fts", batch_size=0)


async def test_rebuild_fts_table_covers_graph_entries(store):
    await store.import_legacy_rows(
        "graph_entries",
        (
            "id",
            "entry_key",
            "source_memory_id",
            "session_id",
            "persona_id",
            "entry_type",
            "relation_type",
            "content",
            "metadata",
            "edge_id",
            "vector_doc_id",
            "created_at",
            "updated_at",
        ),
        [
            (
                1,
                "en1",
                1,
                None,
                None,
                "fact",
                None,
                "用户喜欢喝茶",
                "{}",
                None,
                None,
                "2026-01-01",
                "2026-01-01",
            )
        ],
    )
    indexed = await store.rebuild_fts_table("livingmemory_graph_entries_fts")
    assert indexed == 1
    rows = await portable_table_rows(
        store, "livingmemory_graph_entries_fts", ("entry_id", "content")
    )
    assert rows[0][0] == 1
    assert "喜欢" in rows[0][1]
