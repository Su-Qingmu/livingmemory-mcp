"""Read-only access to the legacy plugin SQLite database (M1-W1 migration tool).

The legacy database is the AstrBot plugin database. It is a FROZEN input:
this module must never issue anything but SELECT / PRAGMA reads against it.

Enforcement layers (belt and braces):

1. The connection is opened with a SQLite read-only URI (file:...?mode=ro)
   so any accidental write raises sqlite3.OperationalError instead of
   silently corrupting the source.
2. PRAGMA query_only = ON is applied on the connection.
3. Reader methods only issue parameterised SELECT statements and
   introspection PRAGMAs.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

#: Plugin-owned tables that may exist in a legacy database but are NOT part of
#: the M1 batch-1 migration (documents only). They are reported as
#: "not migrated" (structure check + row counts) so the report never pretends
#: they were moved; the lead architect decides whether they join a later batch.
REPORTED_NOT_MIGRATED_TABLES: tuple[str, ...] = (
    "livingmemory_memories_fts",
    "memory_atoms",
    "memory_atoms_fts",
    "graph_nodes",
    "graph_edges",
    "graph_entries",
    "graph_entry_nodes",
    "livingmemory_graph_entries_fts",
    "sessions",
    "messages",
    "memory_sources",
    "memory_profiles",
    "memory_profile_history",
    "external_api_keys",
    "external_api_idempotency",
    "db_version",
    "migration_status",
    "livingmemory_legacy_documents_fts_backup",
)


def file_sha256(path: str | Path) -> str:
    """sha256 hex digest of a file, streamed (used for source-immutability proof)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


#: Shadow tables SQLite creates for every FTS5 index; they are internal
#: to the index and never reported as standalone legacy tables.
FTS_SHADOW_TABLE_SUFFIXES: tuple[str, ...] = (
    "_config",
    "_content",
    "_data",
    "_docsize",
    "_idx",
)


@dataclass(frozen=True, slots=True)
class LegacyDocumentRow:
    """One raw row of the legacy documents table (host SQLAlchemy shape).

    created_at/updated_at are TEXT in the legacy schema (ISO strings written
    by datetime() / SQLAlchemy) but are kept verbatim here; the importer owns
    parsing. source_columns records which columns actually existed in this
    particular database (column-existence tolerance).
    """

    id: int
    text: str | None
    doc_id: str | None
    metadata: str | None
    created_at: str | None
    updated_at: str | None
    source_columns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TableInfo:
    name: str
    exists: bool
    columns: tuple[str, ...] = ()
    row_count: int | None = None


class LegacySchemaError(RuntimeError):
    """The legacy database lacks the minimum shape the tool can consume."""


def _readonly_uri(db_path: Path) -> str:
    # quote() keeps '/', ':' and drive letters; escapes '?', '#' and friends.
    return "file:" + quote(db_path.resolve().as_posix()) + "?mode=ro"


class LegacyDatabaseReader:
    """Single read-only connection to the legacy database.

    Typical usage::

        with LegacyDatabaseReader("data.db") as reader:
            for row in reader.iterate_documents(batch_size=500):
                ...
    """

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        if not self._path.is_file():
            raise FileNotFoundError(f"legacy database not found: {self._path}")
        # Connect read-only FIRST: a read-write connect() on a WAL database
        # could already create -wal/-shm sidecar files before any pragma.
        self._conn = sqlite3.connect(_readonly_uri(self._path), uri=True)
        self._conn.execute("PRAGMA query_only = ON")
        self._conn.row_factory = sqlite3.Row

    # -- identity ------------------------------------------------------------
    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:  # pragma: no cover - defensive
            pass

    def __enter__(self) -> LegacyDatabaseReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- introspection -------------------------------------------------------
    def list_tables(self) -> tuple[str, ...]:
        cur = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return tuple(row[0] for row in cur.fetchall())

    def table_columns(self, table: str) -> tuple[str, ...]:
        """Visible columns of table; empty tuple when it does not exist."""
        cur = self._conn.execute(f'PRAGMA table_xinfo("{table}")')
        return tuple(r[1] for r in cur.fetchall() if int(r[6]) == 0)

    def row_count(self, table: str) -> int | None:
        if table not in self.list_tables():
            return None
        cur = self._conn.execute(f'SELECT COUNT(*) FROM "{table}"')
        value = cur.fetchone()
        return int(value[0]) if value else 0

    def table_info(self, table: str) -> TableInfo:
        if table not in self.list_tables():
            return TableInfo(name=table, exists=False)
        return TableInfo(
            name=table,
            exists=True,
            columns=self.table_columns(table),
            row_count=self.row_count(table),
        )

    def reported_tables_info(self) -> tuple[TableInfo, ...]:
        """Structure + count snapshot for every known non-migrated table."""
        present = set(self.list_tables())
        names = [t for t in REPORTED_NOT_MIGRATED_TABLES if t in present]
        names.extend(
            sorted(present - set(REPORTED_NOT_MIGRATED_TABLES) - {"documents"})
        )
        return tuple(
            self.table_info(t)
            for t in names
            if not t.endswith(FTS_SHADOW_TABLE_SUFFIXES)
        )

    def documents_columns(self) -> tuple[str, ...] | None:
        """Visible columns of the legacy documents table; None if absent."""
        if "documents" not in self.list_tables():
            return None
        return self.table_columns("documents")

    # -- generic table introspection (M1.5 runtime tables) -------------------

    def table_primary_key(self, table: str) -> tuple[str, ...]:
        """Primary key columns of a source table (empty when unknown)."""
        cur = self._conn.execute(f'PRAGMA table_info("{table}")')
        entries = [
            (int(row[5]), str(row[1])) for row in cur.fetchall() if int(row[5]) > 0
        ]
        entries.sort()
        return tuple(name for _, name in entries)

    def table_unique_columns(self, table: str) -> tuple[tuple[str, ...], ...]:
        """Column tuples of the unique indexes of a source table.

        Expression indexes (COALESCE(...)) are skipped: their column list
        cannot be reproduced as plain column names.
        """
        out: list[tuple[str, ...]] = []
        cur = self._conn.execute(f'PRAGMA index_list("{table}")')
        indexes = cur.fetchall()
        for row in indexes:
            if not int(row[2]):
                continue
            info = self._conn.execute(f'PRAGMA index_info("{row[1]}")')
            columns: list[str] = []
            usable = True
            for item in info.fetchall():
                if item[2] is None:
                    usable = False
                    break
                columns.append(str(item[2]))
            if usable and columns:
                key = tuple(columns)
                if key not in out:
                    out.append(key)
        return tuple(out)

    def iterate_table_rows(
        self,
        table: str,
        columns: Sequence[str],
        *,
        batch_size: int = 500,
    ) -> Iterator[tuple]:
        """Stream raw rows of a source table (read-only, keyset paged).

        The requested columns must exist in the source table; the values
        are returned verbatim (no conversion happens here).
        """
        available = self.table_columns(table)
        if not available:
            raise LegacySchemaError(f"legacy database has no table {table!r}")
        selected = [str(name) for name in columns]
        unknown = [name for name in selected if name not in available]
        if unknown:
            raise LegacySchemaError(
                "table {} lacks columns: {}".format(table, ", ".join(unknown))
            )
        if not selected:
            return
        limit = max(1, int(batch_size))
        select = ", ".join(f'"{name}"' for name in selected)
        order = self.table_primary_key(table)
        if len(order) == 1 and order[0] in selected:
            sql = f'SELECT {select} FROM "{table}" WHERE "{order[0]}" > ? ORDER BY "{order[0]}" ASC LIMIT ?'
            last: Any = None
            while True:
                if last is None:
                    page = self._conn.execute(
                        f'SELECT {select} FROM "{table}" ORDER BY "{order[0]}" ASC LIMIT ?',
                        (limit,),
                    ).fetchall()
                else:
                    page = self._conn.execute(sql, (last, limit)).fetchall()
                if not page:
                    break
                for row in page:
                    yield tuple(row)
                last = page[-1][selected.index(order[0])]
                if len(page) < limit:
                    break
            return
        # No usable single-column key: fall back to ordered offset paging.
        order_sql = ", ".join(f'"{name}"' for name in order) or select
        sql = f'SELECT {select} FROM "{table}" ORDER BY {order_sql} LIMIT ? OFFSET ?'
        offset = 0
        while True:
            page = self._conn.execute(sql, (limit, offset)).fetchall()
            if not page:
                break
            for row in page:
                yield tuple(row)
            if len(page) < limit:
                break
            offset += limit

    # -- reads ---------------------------------------------------------------
    def count_documents(self) -> int:
        cols = self.documents_columns()
        if cols is None:
            raise LegacySchemaError("legacy database has no documents table")
        if "text" not in cols:
            raise LegacySchemaError(
                "legacy documents table lacks the required 'text' column"
            )
        cur = self._conn.execute("SELECT COUNT(*) FROM documents")
        value = cur.fetchone()
        return int(value[0]) if value else 0

    def iterate_documents(self, batch_size: int = 500) -> Iterator[LegacyDocumentRow]:
        """Stream every legacy document row ordered by id ASC (keyset paged).

        Column-existence tolerance: only columns actually present are
        selected; id and text are mandatory (LegacySchemaError otherwise),
        everything else defaults to None.
        """
        cols = self.documents_columns()
        if cols is None:
            raise LegacySchemaError("legacy database has no documents table")
        available = set(cols)
        for required in ("id", "text"):
            if required not in available:
                raise LegacySchemaError(
                    f"legacy documents table lacks required column {required!r}"
                )

        selected = [
            c
            for c in ("id", "doc_id", "text", "metadata", "created_at", "updated_at")
            if c in available
        ]
        sql = (
            "SELECT "
            + ", ".join(f'"{c}"' for c in selected)
            + ' FROM documents WHERE "id" > ? ORDER BY "id" LIMIT ?'
        )
        last_id = -1
        limit = max(1, int(batch_size))
        while True:
            rows = self._conn.execute(sql, (last_id, limit)).fetchall()
            if not rows:
                break
            for r in rows:
                last_id = int(r["id"])
                yield LegacyDocumentRow(
                    id=last_id,
                    text=r["text"],
                    doc_id=r["doc_id"] if "doc_id" in selected else None,
                    metadata=r["metadata"] if "metadata" in selected else None,
                    created_at=r["created_at"] if "created_at" in selected else None,
                    updated_at=r["updated_at"] if "updated_at" in selected else None,
                    source_columns=tuple(selected),
                )
            if len(rows) < limit:
                break

    # -- safety --------------------------------------------------------------
    def assert_query_only(self) -> bool:
        """Return the current query_only pragma (must be True). Diagnostic only."""
        row = self._conn.execute("PRAGMA query_only").fetchone()
        return bool(row and row[0])

    def ensure_not_writable(self) -> None:
        """Positive proof the source connection cannot write (test helper)."""
        try:
            self._conn.execute("CREATE TABLE IF NOT EXISTS __w1_probe (x)")
        except sqlite3.OperationalError:
            return
        raise AssertionError(
            "legacy reader connection accepted CREATE TABLE - read-only violated"
        )
