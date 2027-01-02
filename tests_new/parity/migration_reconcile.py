"""Full-table migration reconciliation helpers (ADR-023 / ports-contract section 11).

Shared by tests_new/parity/test_migration_reconciliation.py and
tests_new/integration/test_end_to_end.py so both sides of the M1.5 batch use
ONE reconciliation口径:

* per-table row counts and a canonical, order-independent content sha256;
* relational-integrity dangling counters - the ADR-023 frozen relation list
  plus two documented extensions;
* FTS row counters for the two rebuilt indexes;
* the runtime-table bulk import driven through the frozen
  DocumentStore.import_legacy_rows capability (parents before children).

Nothing here writes to the target database: every SQL statement is a SELECT
issued on a caller-provided connection.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from tests_new.fixtures.legacy_db import (
    LEGACY_RUNTIME_TABLE_ORDER,
    RELATION_ATOM_PARENT,
    RELATION_EDGE_SOURCE,
    RELATION_EDGE_TARGET,
    RELATION_ENTRY_EDGE,
    RELATION_ENTRY_NODE_ENTRY,
    RELATION_ENTRY_NODE_NODE,
    RELATION_HISTORY_PROFILE,
    RELATION_IDEMPOTENCY_MEMORY,
    RELATION_MESSAGE_SESSION,
    read_legacy_rows,
)

__all__ = [
    "ALL_RELATION_CHECKS",
    "EXTRA_RELATION_CHECKS",
    "FROZEN_RELATION_CHECKS",
    "MIGRATION_CAPABILITY_METHODS",
    "MIGRATION_CAPABILITY_REASON",
    "RelationCheck",
    "assert_has_columns",
    "dangling_counts",
    "find_store_class",
    "fts_match_ids",
    "fts_row_count",
    "import_runtime_tables",
    "missing_migration_capabilities",
    "open_readonly",
    "table_content_sha256",
    "table_exists",
    "table_row_count",
]


@dataclass(frozen=True, slots=True)
class RelationCheck:
    """One foreign-key-shaped relation between two migrated tables."""

    key: str
    child_table: str
    child_column: str
    parent_table: str
    parent_column: str
    frozen: bool = True


#: ADR-023 frozen relation list (M1.5 acceptance criterion).
FROZEN_RELATION_CHECKS: tuple[RelationCheck, ...] = (
    RelationCheck(
        RELATION_ATOM_PARENT, "memory_atoms", "parent_memory_id", "documents", "id"
    ),
    RelationCheck(
        RELATION_EDGE_SOURCE, "graph_edges", "source_node_id", "graph_nodes", "id"
    ),
    RelationCheck(
        RELATION_EDGE_TARGET, "graph_edges", "target_node_id", "graph_nodes", "id"
    ),
    RelationCheck(RELATION_ENTRY_EDGE, "graph_entries", "edge_id", "graph_edges", "id"),
    RelationCheck(
        RELATION_ENTRY_NODE_ENTRY,
        "graph_entry_nodes",
        "entry_id",
        "graph_entries",
        "id",
    ),
    RelationCheck(
        RELATION_ENTRY_NODE_NODE, "graph_entry_nodes", "node_id", "graph_nodes", "id"
    ),
    RelationCheck(
        RELATION_MESSAGE_SESSION, "messages", "session_id", "sessions", "session_id"
    ),
)

#: Relations beyond the frozen list: reported, but not part of the gate.
EXTRA_RELATION_CHECKS: tuple[RelationCheck, ...] = (
    RelationCheck(
        RELATION_HISTORY_PROFILE,
        "memory_profile_history",
        "profile_id",
        "memory_profiles",
        "id",
        frozen=False,
    ),
    RelationCheck(
        RELATION_IDEMPOTENCY_MEMORY,
        "external_api_idempotency",
        "memory_id",
        "documents",
        "id",
        frozen=False,
    ),
)

ALL_RELATION_CHECKS: tuple[RelationCheck, ...] = (
    FROZEN_RELATION_CHECKS + EXTRA_RELATION_CHECKS
)

#: The two migration-only DocumentStore methods frozen by ADR-023 section 11.
MIGRATION_CAPABILITY_METHODS: tuple[str, ...] = (
    "import_legacy_rows",
    "rebuild_fts_table",
)

MIGRATION_CAPABILITY_REASON = (
    "DocumentStore.import_legacy_rows / rebuild_fts_table (ADR-023, ports-contract section 11) "
    "are not implemented by the real storage adapter yet (W1-migrate-ext); "
    "auto-activates when livingmemory.storage.SQLiteDocumentStore exposes both methods"
)


# ---------------------------------------------------------------------------
# read-only database helpers
# ---------------------------------------------------------------------------
def readonly_uri(path: str | Path) -> str:
    """SQLite read-only URI for a database file (same recipe as the tool)."""
    return "file:" + quote(Path(path).resolve().as_posix()) + "?mode=ro"


def open_readonly(path: str | Path) -> sqlite3.Connection:
    """Open a database file for reading only.

    A read-only connection to a WAL database needs the -shm sidecar; when the
    platform refuses it we fall back to a normal connection (the helpers below
    only ever issue SELECTs).
    """
    try:
        return sqlite3.connect(readonly_uri(path), uri=True)
    except sqlite3.OperationalError:
        return sqlite3.connect(str(path))


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    rows = conn.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
    return tuple(str(row[1]) for row in rows if int(row[6]) == 0)


def table_row_count(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
    return int(row[0]) if row is not None else 0


def assert_has_columns(
    conn: sqlite3.Connection, table: str, columns: Sequence[str]
) -> None:
    """Fail loudly when a migrated table lost or renamed a column."""
    present = set(table_columns(conn, table))
    missing = [name for name in columns if name not in present]
    if missing:
        raise AssertionError(
            f"table {table!r} is missing expected columns {missing} (present: {sorted(present)})"
        )


def table_content_sha256(
    conn: sqlite3.Connection, table: str, columns: Sequence[str] | None = None
) -> str:
    """Canonical sha256 over one table's rows.

    The digest is order independent (sorted canonical JSON lines) so the
    source and the migrated target can be compared without relying on the
    physical row order.
    """
    cols = tuple(columns) if columns else table_columns(conn, table)
    if not cols:
        raise ValueError(f"table {table!r} has no columns to hash")
    selected = ", ".join(f'"{name}"' for name in cols)
    rows = conn.execute(f'SELECT {selected} FROM "{table}"').fetchall()
    lines = sorted(
        json.dumps(list(row), ensure_ascii=False, sort_keys=True, default=str)
        for row in rows
    )
    digest = hashlib.sha256()
    digest.update(chr(10).join(lines).encode("utf-8"))
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# relational integrity
# ---------------------------------------------------------------------------
def count_dangling(conn: sqlite3.Connection, check: RelationCheck) -> int:
    """Rows of the child table whose parent reference does not resolve."""
    sql = (
        f'SELECT COUNT(*) FROM "{check.child_table}" AS c WHERE c."{check.child_column}" IS NOT NULL AND NOT EXISTS '
        f'(SELECT 1 FROM "{check.parent_table}" AS p WHERE p."{check.parent_column}" = c."{check.child_column}")'
    )
    row = conn.execute(sql).fetchone()
    return int(row[0]) if row is not None else 0


def dangling_counts(
    conn: sqlite3.Connection, checks: Sequence[RelationCheck] = ALL_RELATION_CHECKS
) -> dict[str, int]:
    """Dangling-reference counter per relation key."""
    return {check.key: count_dangling(conn, check) for check in checks}


# ---------------------------------------------------------------------------
# FTS counters
# ---------------------------------------------------------------------------
def fts_row_count(conn: sqlite3.Connection, fts_table: str) -> int:
    """Row count of a rebuilt FTS index."""
    return table_row_count(conn, fts_table)


def fts_match_ids(
    conn: sqlite3.Connection, fts_table: str, id_column: str, match_expr: str
) -> tuple[int, ...]:
    """Ids stored in the UNINDEXED id column of every matching FTS row."""
    sql = f'SELECT "{id_column}" FROM "{fts_table}" WHERE "{fts_table}" MATCH ?'
    rows = conn.execute(sql, (match_expr,)).fetchall()
    return tuple(int(row[0]) for row in rows if row is not None and row[0] is not None)


# ---------------------------------------------------------------------------
# capability probing + runtime-table import
# ---------------------------------------------------------------------------
def missing_migration_capabilities(target: object) -> tuple[str, ...]:
    """Names of the ADR-023 migration methods target does not expose yet."""
    return tuple(
        name for name in MIGRATION_CAPABILITY_METHODS if not hasattr(target, name)
    )


def find_store_class(storage_mod) -> type:
    """Locate the concrete DocumentStore adapter class in livingmemory.storage."""
    cls = getattr(storage_mod, "SQLiteDocumentStore", None)
    if inspect.isclass(cls):
        return cls
    for name, obj in vars(storage_mod).items():
        if inspect.isclass(obj) and name.lower().endswith("store"):
            return obj
    raise AssertionError(
        "{} exposes no DocumentStore adapter class".format(
            getattr(storage_mod, "__name__", storage_mod)
        )
    )


async def import_runtime_tables(
    store,
    legacy_db_path: str | Path,
    *,
    tables: Sequence[str] = LEGACY_RUNTIME_TABLE_ORDER,
) -> dict[str, int]:
    """Bulk-import every portable runtime table through the frozen port method.

    Parents are imported before children (ports-contract section 11).  The
    legacy database is only read; every write goes through
    DocumentStore.import_legacy_rows.
    """
    imported: dict[str, int] = {}
    for name in tables:
        columns, rows = read_legacy_rows(legacy_db_path, name)
        count = await store.import_legacy_rows(name, columns, list(rows))
        imported[name] = int(count)
    return imported
