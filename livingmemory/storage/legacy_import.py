"""Legacy runtime-table import + FTS rebuild for the M1.5 batch (ADR-023).

Why this module exists
----------------------
The M1.5 batch moves every ported upstream runtime table (atoms, graph,
sessions/messages, sources, profiles, external API keys) into the standalone
store.  Writing that data must not create a *second* storage implementation:
every statement that touches those tables has to live inside
`livingmemory/storage/**`, and the migration tool may only reach them through
the frozen DocumentStore port methods
(`import_legacy_rows` / `rebuild_fts_table`).

This module owns that SQL.  `SQLiteDocumentStore` delegates the two port
methods here, so the port contract (ports-contract.md section 11) and the
implementation stay in one place.

Contract notes (ADR-023 / ports-contract.md section 11)
------------------------------------------------------
* table must be in `PORTABLE_LEGACY_TABLES`, otherwise InvalidRequestError;
* columns must exist in the table's own DDL (checked against
  `PRAGMA table_info`), otherwise InvalidRequestError;
* every row must have exactly the column width, otherwise InvalidRequestError;
* plain INSERT (never upsert): a unique-key collision raises ConflictError and
  the whole batch is rolled back;
* foreign keys are NOT resolved here - the caller imports parents first and
  reports dangling references itself;
* `tx=None` owns one transaction; `tx=<handle>` joins the caller's
  transaction and never commits or rolls back.

FTS rebuild
-----------
`memory_atoms_fts` and `livingmemory_graph_entries_fts` are rebuilt from
their base table with the kernel preprocessing (jieba tokens + CJK bigrams,
`livingmemory.kernel.text_processor`), matching the frozen
`tokenize='unicode61'` DDL.  Upstream used a trigram index for the graph
nodes and a CJK-expansion payload for the entries; this port follows the
frozen schema instead (see the migration report for the difference).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sqlite3
from collections.abc import Iterable, Sequence
from typing import Any

import aiosqlite

from ..ports.document_store import PORTABLE_FTS_TABLES, PORTABLE_LEGACY_TABLES
from ..ports.errors import InvalidRequestError
from .errors import translate_storage_error

__all__ = [
    "PORTABLE_TABLE_COLUMNS",
    "PORTABLE_TABLE_PRIMARY_KEYS",
    "FTS_TABLE_SOURCES",
    "canonical_table_checksum",
    "import_legacy_rows",
    "portable_row_count",
    "portable_table_rows",
    "rebuild_fts_table",
]


#: Expected column list per portable table.  It mirrors the frozen DDL in
#: livingmemory/storage/schema.py; `import_legacy_rows` still validates every
#: column against the live table DDL (`PRAGMA table_info`), so a stale entry
#: here fails fast instead of corrupting data.
PORTABLE_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "memory_atoms": (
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
    ),
    "atom_store_fts_state": ("key", "value"),
    "graph_nodes": (
        "id",
        "node_key",
        "node_type",
        "node_value",
        "canonical_value",
        "metadata",
        "created_at",
        "updated_at",
    ),
    "graph_edges": (
        "id",
        "edge_key",
        "source_node_id",
        "target_node_id",
        "relation_type",
        "source_memory_id",
        "weight",
        "confidence",
        "status",
        "metadata",
        "created_at",
        "updated_at",
    ),
    "graph_entries": (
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
    "graph_entry_nodes": ("entry_id", "node_id"),
    "memory_sources": ("memory_id", "source_json", "created_at", "updated_at"),
    "memory_profiles": (
        "id",
        "scope",
        "persona_id",
        "profile_json",
        "pending_json",
        "version",
        "created_at",
        "updated_at",
    ),
    "memory_profile_history": (
        "id",
        "profile_id",
        "version",
        "profile_json",
        "changed_fields",
        "evidence_memory_ids",
        "source",
        "created_at",
    ),
    "sessions": (
        "id",
        "session_id",
        "platform",
        "created_at",
        "last_active_at",
        "message_count",
        "participants",
        "metadata",
    ),
    "messages": (
        "id",
        "session_id",
        "role",
        "content",
        "sender_id",
        "sender_name",
        "group_id",
        "platform",
        "timestamp",
        "metadata",
    ),
    "external_api_keys": (
        "id",
        "name",
        "key_prefix",
        "key_hash",
        "scopes",
        "allowed_personas",
        "allowed_scopes",
        "rate_limit_per_min",
        "write_limit_per_min",
        "created_at",
        "last_used_at",
        "revoked_at",
    ),
    "external_api_idempotency": ("idempotency_key", "memory_id", "created_at"),
}

#: Primary key columns per portable table - the sort key of the content
#: checksum (same idea as the documents reconciliation: sort by key, then
#: hash the content).
PORTABLE_TABLE_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "memory_atoms": ("id",),
    "atom_store_fts_state": ("key",),
    "graph_nodes": ("id",),
    "graph_edges": ("id",),
    "graph_entries": ("id",),
    "graph_entry_nodes": ("entry_id", "node_id"),
    "memory_sources": ("memory_id",),
    "memory_profiles": ("id",),
    "memory_profile_history": ("id",),
    "sessions": ("id",),
    "messages": ("id",),
    "external_api_keys": ("id",),
    "external_api_idempotency": ("idempotency_key",),
}

#: FTS index -> (base table, base id column, content column, UNINDEXED id label)
FTS_TABLE_SOURCES: dict[str, tuple[str, str, str, str]] = {
    "memory_atoms_fts": ("memory_atoms", "id", "content", "atom_id"),
    "livingmemory_graph_entries_fts": ("graph_entries", "id", "content", "entry_id"),
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _quote_ident(name: str) -> str:
    """Quote a SQL identifier (identifiers never come from user input: the
    table names are frozen constants and the column names are validated
    against the live DDL)."""
    return '"' + str(name).replace('"', '""') + '"'


def _validate_columns(table: str, columns: object) -> tuple[str, ...]:
    if columns is None or isinstance(columns, (str, bytes)):
        raise InvalidRequestError("columns must be a sequence of column names")
    try:
        items = list(columns)  # type: ignore[arg-type]
    except TypeError as exc:
        raise InvalidRequestError("columns must be a sequence of column names") from exc
    if not items:
        raise InvalidRequestError("columns must not be empty")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise InvalidRequestError("column names must be non-empty strings")
        name = item.strip()
        if name in out:
            raise InvalidRequestError(f"duplicate column {name!r} for table {table}")
        out.append(name)
    return tuple(out)


def _materialise_rows(
    table: str, columns: tuple[str, ...], rows: object
) -> list[tuple]:
    """Validate every row width before anything is written."""
    if rows is None or isinstance(rows, (str, bytes)):
        raise InvalidRequestError("rows must be a sequence of row sequences")
    try:
        items = list(rows)  # type: ignore[arg-type]
    except TypeError as exc:
        raise InvalidRequestError("rows must be a sequence of row sequences") from exc
    width = len(columns)
    out: list[tuple] = []
    for index, row in enumerate(items):
        if isinstance(row, (str, bytes)):
            raise InvalidRequestError(
                f"row {index:d} of table {table} must be a sequence of values"
            )
        try:
            values = tuple(row)  # type: ignore[arg-type]
        except TypeError as exc:
            raise InvalidRequestError(
                f"row {index:d} of table {table} must be a sequence of values"
            ) from exc
        if len(values) != width:
            raise InvalidRequestError(
                f"row {index:d} of table {table} has width {len(values):d}, "
                f"expected {width:d}"
            )
        out.append(values)
    return out


async def _live_columns(store: Any, table: str) -> list[str]:
    """Visible columns of the target table (live DDL, not a hard-coded list)."""
    cursor = await store._execute(
        store._reader, f"PRAGMA table_info({_quote_ident(table)})"
    )
    try:
        rows = await cursor.fetchall()
    finally:
        with contextlib.suppress(Exception):
            await cursor.close()
    return [str(row[1]) for row in rows]


async def _executemany(
    store: Any, conn: aiosqlite.Connection, sql: str, rows: Sequence[Sequence[Any]]
) -> None:
    """executemany with the frozen error taxonomy (placeholder binding only)."""
    try:
        await conn.executemany(sql, [tuple(row) for row in rows])
    except (sqlite3.Error, aiosqlite.Error) as exc:
        raise translate_storage_error(exc) from exc


@contextlib.asynccontextmanager
async def _write_scope(store: Any, tx: Any):
    """Writer connection for one write: own transaction (tx=None) or the
    caller's transaction (tx=<handle>), which is never committed here."""
    if tx is None:
        async with store._atomic_write() as conn:
            yield conn
    else:
        store._validate_tx(tx)
        yield store._writer


def _canonical_value(value: object) -> str:
    """Stable text form of one column value (None / bool / number / text)."""
    if value is None:
        return "\x00"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(float(value))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def canonical_table_checksum(
    table: str, columns: Sequence[str], rows: Iterable[Sequence[Any]]
) -> str:
    """sha256 over the rows of one table, sorted by primary key.

    Same spirit as the documents reconciliation (sorted lines -> one sha256),
    extended to every portable table: each row becomes a
    "\\x1f"-joined line of canonicalised values and the lines are sorted by
    the table's primary key before hashing.
    """
    column_list = [str(name) for name in columns]
    primary = PORTABLE_TABLE_PRIMARY_KEYS.get(table, ())
    key_indexes = [column_list.index(name) for name in primary if name in column_list]
    entries: list[tuple[tuple[str, ...], str]] = []
    for row in rows:
        values = [_canonical_value(value) for value in row]
        sort_key = tuple(values[index] for index in key_indexes)
        entries.append((sort_key, "\x1f".join(values)))
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    digest.update(
        "\n".join(line for _, line in entries).encode("utf-8", "surrogatepass")
    )
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# port implementation
# ---------------------------------------------------------------------------


async def import_legacy_rows(
    store: Any,
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    tx: Any = None,
) -> int:
    """Bulk-insert rows into one ported runtime table (see module docstring)."""
    if not isinstance(table, str) or table not in PORTABLE_LEGACY_TABLES:
        raise InvalidRequestError(f"table {table!r} is not a portable legacy table")
    column_list = _validate_columns(table, columns)
    row_list = _materialise_rows(table, column_list, rows)
    if not row_list:
        return 0

    live = await _live_columns(store, table)
    if not live:
        raise InvalidRequestError(f"target table {table} does not exist")
    missing = [name for name in column_list if name not in live]
    if missing:
        raise InvalidRequestError(
            "unknown columns for table {}: {}".format(table, ", ".join(missing))
        )

    column_sql = ", ".join(_quote_ident(name) for name in column_list)
    placeholder_sql = ", ".join("?" * len(column_list))
    sql = f"INSERT INTO {_quote_ident(table)} ({column_sql}) VALUES ({placeholder_sql})"

    async with _write_scope(store, tx) as conn:
        await _executemany(store, conn, sql, row_list)
    return len(row_list)


async def rebuild_fts_table(
    store: Any,
    fts_table: str,
    *,
    batch_size: int = 2000,
    tx: Any = None,
) -> int:
    """Rebuild one ported FTS index from its base table; returns rows indexed."""
    if not isinstance(fts_table, str) or fts_table not in PORTABLE_FTS_TABLES:
        raise InvalidRequestError(
            f"fts_table {fts_table!r} is not a portable FTS table"
        )
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or batch_size <= 0
    ):
        raise InvalidRequestError("batch_size must be a positive integer")

    base_table, id_column, content_column, id_label = FTS_TABLE_SOURCES[fts_table]

    # Phase 0: drop the old index content (also removes orphaned rows whose
    # base row disappeared).  The rebuild is therefore repeatable: running it
    # twice yields the same row count and never duplicates a row.
    async with _write_scope(store, tx) as conn:
        await store._execute(conn, f"DELETE FROM {_quote_ident(fts_table)}")

    insert_sql = f"INSERT OR REPLACE INTO {_quote_ident(fts_table)} (rowid, {_quote_ident(id_label)}, content) VALUES (?, ?, ?)"
    select_sql = f"SELECT {_quote_ident(id_column)}, {_quote_ident(content_column)} FROM {_quote_ident(base_table)} WHERE {_quote_ident(id_column)} > ? ORDER BY {_quote_ident(id_column)} ASC LIMIT ?"

    indexed = 0
    cursor_value: int | None = None
    while True:
        params = (-1 if cursor_value is None else cursor_value, int(batch_size))
        rows = await store._fetchall(store._reader, select_sql, params)
        if not rows:
            break
        processed = await asyncio.to_thread(
            lambda batch=rows: [
                store._preprocess(str(row[1]) if row[1] is not None else "")
                for row in batch
            ]
        )
        params_rows = [
            (int(row[0]), int(row[0]), tokens) for row, tokens in zip(rows, processed)
        ]
        async with _write_scope(store, tx) as conn:
            await _executemany(store, conn, insert_sql, params_rows)
        indexed += len(rows)
        cursor_value = int(rows[-1][0])
        if len(rows) < int(batch_size):
            break
    return indexed


# ---------------------------------------------------------------------------
# reconciliation helpers (read-only; used by the migration report)
# ---------------------------------------------------------------------------


async def portable_table_rows(
    store: Any,
    table: str,
    columns: Sequence[str],
    *,
    tx: Any = None,
) -> list[tuple]:
    """Read the target rows of one portable table (reconciliation only)."""
    known = PORTABLE_LEGACY_TABLES | PORTABLE_FTS_TABLES
    if not isinstance(table, str) or table not in known:
        raise InvalidRequestError(f"table {table!r} is not a portable table")
    column_list = _validate_columns(table, columns)
    live = await _live_columns(store, table)
    missing = [name for name in column_list if name not in live]
    if missing:
        raise InvalidRequestError(
            "unknown columns for table {}: {}".format(table, ", ".join(missing))
        )
    column_sql = ", ".join(_quote_ident(name) for name in column_list)
    sql = f"SELECT {column_sql} FROM {_quote_ident(table)}"
    primary = PORTABLE_TABLE_PRIMARY_KEYS.get(table, ())
    order = [name for name in primary if name in column_list]
    if order:
        sql += " ORDER BY " + ", ".join(_quote_ident(name) for name in order)
    if tx is None:
        return await store._fetchall(store._reader, sql)
    store._validate_tx(tx)
    return await store._fetchall(store._writer, sql)


async def portable_row_count(store: Any, table: str, *, tx: Any = None) -> int:
    """Row count of one portable table (reconciliation only)."""
    known = PORTABLE_LEGACY_TABLES | PORTABLE_FTS_TABLES
    if not isinstance(table, str) or table not in known:
        raise InvalidRequestError(f"table {table!r} is not a portable table")
    sql = f"SELECT COUNT(*) FROM {_quote_ident(table)}"
    if tx is None:
        row = await store._fetchone(store._reader, sql)
    else:
        store._validate_tx(tx)
        row = await store._fetchone(store._writer, sql)
    return int(row[0]) if row is not None else 0
