"""Minimal DocumentStore fake satisfying the frozen port contract (tests only).

This is a TEST DOUBLE for the parallel W1-core implementation. It follows
docs/standalone/schema-v1-core.sql for the documents table (including CHECK
constraints and the UNIQUE doc_id) so that contract violations surface as
SQLite errors, and implements only the subset the migration tool uses:
initialize/close/migrate/transaction/upsert/upsert_many/update_fields/
get/get_by_doc_id/iterate/count/health. Everything else raises
NotImplementedError.

NOTE (gate 3): production code must never define its own CREATE TABLE; this
file lives under tests_new/ and exists only until the real storage factory
lands.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from livingmemory.ports.errors import (
    InvalidRequestError,
    NotFoundError,
)
from livingmemory.ports.types import (
    DocumentQuery,
    FtsRebuildReport,
    MemoryDoc,
    SchemaMigrationReport,
    StorageHealth,
)

_DOCUMENTS_DDL = """
CREATE TABLE IF NOT EXISTS documents (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id           TEXT    NOT NULL UNIQUE,
    text             TEXT    NOT NULL,
    created_at       REAL    NOT NULL,
    updated_at       REAL    NOT NULL,
    space_id         TEXT,
    persona_id       TEXT,
    session_id       TEXT,
    importance       REAL    NOT NULL DEFAULT 0.5 CHECK (importance >= 0 AND importance <= 1),
    status           TEXT    NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active','archived','superseded','deleted')),
    access_count     INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
    last_access_time REAL,
    superseded_by    INTEGER REFERENCES documents(id),
    superseded_at    REAL,
    valid_from       REAL,
    valid_to         REAL,
    tx_from          REAL    NOT NULL,
    tx_to            REAL,
    observed_at      REAL,
    origin           TEXT CHECK (origin IS NULL OR origin IN ('owner','agent','untrusted','system')),
    source_agent     TEXT,
    confidence       REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    metadata         TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(metadata))
)
"""

_COLUMNS = (
    "doc_id",
    "text",
    "created_at",
    "updated_at",
    "space_id",
    "persona_id",
    "session_id",
    "importance",
    "status",
    "access_count",
    "last_access_time",
    "superseded_by",
    "superseded_at",
    "valid_from",
    "valid_to",
    "tx_from",
    "tx_to",
    "observed_at",
    "origin",
    "source_agent",
    "confidence",
    "metadata",
)

# subset of the update_fields whitelist relevant to migration remapping
_UPDATABLE = frozenset(_COLUMNS)

_DOC_FIELDS = __import__("dataclasses").fields(MemoryDoc)


class FakeDocumentStore:
    """In-process, on-disk, single-connection fake. Synchronous sqlite in async wrappers."""

    def __init__(self, db_path: str, *, strict_fk: bool = False) -> None:
        self.db_path = str(db_path)
        self._conn: sqlite3.Connection | None = None
        self.calls: dict[str, int] = {}
        self.strict_fk = strict_fk

    # -- lifecycle -----------------------------------------------------------
    async def initialize(self) -> None:
        self.calls["initialize"] = self.calls.get("initialize", 0) + 1
        if self._conn is None:
            self._conn = sqlite3.connect(self.db_path)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute(
                "PRAGMA foreign_keys = %s" % ("ON" if self.strict_fk else "OFF")
            )
            self._conn.executescript(_DOCUMENTS_DDL)
            self._conn.commit()

    async def close(self) -> None:
        self.calls["close"] = self.calls.get("close", 0) + 1
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    async def migrate(self) -> SchemaMigrationReport:
        self.calls["migrate"] = self.calls.get("migrate", 0) + 1
        return SchemaMigrationReport(
            from_version=1, to_version=1, applied=(), checksum_ok=True, duration_ms=0.0
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        self.calls["transaction"] = self.calls.get("transaction", 0) + 1
        yield object()  # opaque handle

    # -- writes --------------------------------------------------------------
    async def upsert(self, doc: MemoryDoc, *, tx: Any = None) -> int:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        ids = await self.upsert_many([doc])
        return ids[0]

    async def upsert_many(
        self, docs: Sequence[MemoryDoc], *, tx: Any = None
    ) -> list[int]:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        self.calls["upsert_many"] = self.calls.get("upsert_many", 0) + 1
        assert tx is None, (
            "fake store: tx-joined writes not exercised by migration tests"
        )
        ids: list[int] = []
        try:
            for doc in docs:
                d = doc
                if d.created_at is None or d.tx_from is None:
                    raise InvalidRequestError("documents.tx_from is NOT NULL")
                values = {
                    name: getattr(d, name) for name in _COLUMNS if name != "metadata"
                }
                values["metadata"] = _dump_json(d.metadata)
                cols = list(values.keys())
                existing = self._conn.execute(
                    "SELECT id FROM documents WHERE doc_id = ?", (d.doc_id,)
                ).fetchone()
                if existing is None:
                    placeholders = ",".join("?" for _ in cols)
                    cur = self._conn.execute(
                        "INSERT INTO documents ({}) VALUES ({})".format(
                            ",".join(cols), placeholders
                        ),
                        [values[c] for c in cols],
                    )
                    ids.append(int(cur.lastrowid))
                else:
                    mid = int(existing[0])
                    assignments = ",".join(f"{c} = ?" for c in cols if c != "doc_id")
                    params = [values[c] for c in cols if c != "doc_id"] + [mid]
                    self._conn.execute(
                        f"UPDATE documents SET {assignments} WHERE id = ?", params
                    )
                    ids.append(mid)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return ids

    async def update_fields(
        self, memory_id: int, fields: dict[str, Any], *, tx: Any = None
    ) -> bool:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        self.calls["update_fields"] = self.calls.get("update_fields", 0) + 1
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise InvalidRequestError(f"fields not updatable: {sorted(unknown)}")
        cols = list(fields.keys())
        row = self._conn.execute(
            "SELECT id FROM documents WHERE id = ?", (memory_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"memory {memory_id} not found")
        sets, params = [], []
        for c in cols:
            if c == "metadata":
                cur_meta = self._conn.execute(
                    "SELECT metadata FROM documents WHERE id = ?", (memory_id,)
                ).fetchone()[0]
                merged = _merge_json(cur_meta, fields[c])
                sets.append("metadata = ?")
                params.append(_dump_json(merged))
            else:
                sets.append(f"{c} = ?")
                params.append(fields[c])
        params.append(memory_id)
        self._conn.execute(
            "UPDATE documents SET {} WHERE id = ?".format(",".join(sets)), params
        )
        self._conn.commit()
        return True

    async def delete(
        self, memory_id: int, *, hard: bool = False, tx: Any = None
    ) -> bool:
        raise NotImplementedError

    async def touch_access(
        self,
        memory_ids: Sequence[int],
        *,
        access_time: float | None = None,
        increment: int = 1,
        tx: Any = None,
    ) -> int:
        raise NotImplementedError

    # -- reads ---------------------------------------------------------------
    def _row_to_doc(self, row: sqlite3.Row) -> MemoryDoc:
        kwargs: dict[str, Any] = {"memory_id": int(row["id"])}
        for name, _f in ((f.name, f) for f in _DOC_FIELDS):
            if name in row.keys():
                kwargs[name] = row[name]
        kwargs["metadata"] = _load_json(row["metadata"])
        # decode JSON1 round-trips where needed
        return MemoryDoc(**kwargs)

    async def get(self, memory_id: int, *, tx: Any = None) -> MemoryDoc | None:
        row = self._conn.execute(
            "SELECT * FROM documents WHERE id = ?", (memory_id,)
        ).fetchone()
        return self._row_to_doc(row) if row else None

    async def get_by_doc_id(self, doc_id: str, *, tx: Any = None) -> MemoryDoc | None:
        row = self._conn.execute(
            "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        return self._row_to_doc(row) if row else None

    async def get_many(
        self, memory_ids: Sequence[int], *, tx: Any = None
    ) -> list[MemoryDoc]:
        raise NotImplementedError

    async def list(
        self, query: DocumentQuery | None = None, *, tx: Any = None
    ) -> list[MemoryDoc]:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        rows = self._conn.execute("SELECT * FROM documents ORDER BY id").fetchall()
        return [self._row_to_doc(r) for r in rows]

    async def iterate(
        self, query: DocumentQuery | None = None, *, batch_size: int = 500
    ) -> AsyncIterator[MemoryDoc]:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        self.calls["iterate"] = self.calls.get("iterate", 0) + 1
        cur = self._conn.execute("SELECT * FROM documents ORDER BY id")
        rows = cur.fetchall()
        for r in rows:
            yield self._row_to_doc(r)

    async def count(self, query: DocumentQuery | None = None, *, tx: Any = None) -> int:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        row = self._conn.execute("SELECT COUNT(*) FROM documents").fetchone()
        return int(row[0])

    async def search_fts(
        self,
        match_expr: str,
        *,
        limit: int = 10,
        query: DocumentQuery | None = None,
        tx: Any = None,
    ) -> list[Any]:
        return []

    async def rebuild_fts(
        self, *, batch_size: int = 2000, resume: bool = True, on_progress: Any = None
    ) -> FtsRebuildReport:
        raise NotImplementedError

    async def health(self) -> StorageHealth:
        if self._conn is None:
            raise RuntimeError("initialize() required")
        return StorageHealth(
            ok=True,
            db_path=self.db_path,
            journal_mode="delete",
            schema_version=1,
            documents_total=await self.count(),
            fts_rows=0,
            busy_timeout_ms=10000,
        )

    # vector generation methods (unused by migration; present for the Protocol)
    async def create_vector_generation(self, meta: Any, *, tx: Any = None) -> int:
        raise NotImplementedError

    async def update_vector_generation(
        self,
        generation: int,
        *,
        state: Any = None,
        vector_updated_at: Any = None,
        built_count: Any = None,
        total_count: Any = None,
        last_memory_id: Any = None,
        error: Any = None,
        tx: Any = None,
    ) -> None:
        raise NotImplementedError

    async def activate_vector_generation(
        self, generation: int, *, tx: Any = None
    ) -> None:
        raise NotImplementedError

    async def get_vector_generation(
        self, generation: int | None = None, *, tx: Any = None
    ) -> Any:
        raise NotImplementedError

    async def list_vector_generations(self, *, states: Any = None) -> list[Any]:
        raise NotImplementedError

    async def delete_vector_generation(
        self, generation: int, *, tx: Any = None
    ) -> bool:
        raise NotImplementedError

    # -- test helpers --------------------------------------------------------
    def raw_execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        """Tamper channel for tests (e.g. corrupt text to break the checksum)."""
        if self._conn is None:
            raise RuntimeError("initialize() required")
        self._conn.execute(sql, params)
        self._conn.commit()


def _dump_json(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False)


def _load_json(s: str) -> Any:
    import json

    return json.loads(s or "{}")


def _merge_json(existing: str, patch: dict[str, Any]) -> dict[str, Any]:
    merged = _load_json(existing)
    merged.update(patch)
    return merged
