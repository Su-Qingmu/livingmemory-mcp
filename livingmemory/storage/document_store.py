"""SQLite-backed implementation of the frozen DocumentStore port (M1, W1-core).

Design notes
-----------
* One database file, one writer connection (ADR-005).  All writes and
  transaction-bound reads go through it; a second long-lived reader
  connection serves tx=None reads so WAL reads never block the writer.
* The writer slot is guarded by an asyncio.Lock plus two flags:
    - internal write methods (tx=None) WAIT for the slot, so concurrent
      writes serialise;
    - the public transaction() RAISES TransactionBoundaryError immediately
      when the slot is busy (no nested / concurrent transactions in v1).
* BEGIN IMMEDIATE / COMMIT / ROLLBACK are issued explicitly; connections run
  in autocommit mode (isolation_level=None) so there are no implicit
  transactions fighting the port contract.
* FTS rows (livingmemory_memories_fts, frozen DDL: content / doc_id UNINDEXED
  / unicode61) are maintained in the same transaction as the document write,
  without triggers.  rowid = documents.id and doc_id = documents.id so the
  upstream bm25_retriever join (d.id = fts.doc_id) keeps working.
* rebuild_fts() commits per batch, is idempotent per memory id
  (INSERT OR REPLACE) and resumes from the lowest live document id that
  still misses an FTS row.  Orphaned FTS rows (rowid not mapping to a live
  document) are removed first.
* Errors are translated to the frozen taxonomy via storage.errors.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import aiosqlite

from ..kernel.text_processor import create_text_processor
from ..models.graph_models import GraphEdge, GraphEntry, GraphNode
from ..ports.context import TxHandle
from ..ports.errors import (
    ClosedError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    TransactionBoundaryError,
    TransientError,
)
from ..ports.types import (
    DocumentQuery,
    FtsHit,
    FtsRebuildReport,
    IndexMetadata,
    MemoryDoc,
    SchemaMigrationReport,
    StorageHealth,
)
from . import atom_store as _atom_store
from . import graph_store as _graph_store
from . import source_store as _source_store
from .connection import open_connection, resolve_journal_mode
from .errors import translate_storage_error
from .legacy_import import (
    import_legacy_rows as _import_legacy_rows,
)
from .legacy_import import (
    rebuild_fts_table as _rebuild_fts_table,
)
from .logging import logger
from .migrations_runner import apply_migrations, current_schema_version

__all__ = ["SQLiteDocumentStore", "create_document_store"]


VALID_STATUSES = frozenset({"active", "archived", "superseded", "deleted"})
VALID_ORIGINS = frozenset({"owner", "agent", "untrusted", "system"})
VALID_GENERATION_STATES = frozenset({"building", "active", "retired", "failed"})

_SQL_PARAM_CHUNK = 500

_DOC_SELECT = (
    "id, doc_id, text, created_at, updated_at, space_id, persona_id, session_id, "
    "importance, status, access_count, last_access_time, superseded_by, superseded_at, "
    "valid_from, valid_to, tx_from, tx_to, observed_at, origin, source_agent, confidence, metadata"
)

_DOC_WRITE_COLUMNS = (
    "doc_id, text, created_at, updated_at, space_id, persona_id, session_id, "
    "importance, status, access_count, last_access_time, superseded_by, superseded_at, "
    "valid_from, valid_to, tx_from, tx_to, observed_at, origin, source_agent, confidence, metadata"
)

_DOC_WRITE_ASSIGNMENTS = ", ".join(
    column + " = ?" for column in _DOC_WRITE_COLUMNS.split(", ")
)

_FTS_TABLE = "livingmemory_memories_fts"
_FTS_UPSERT_SQL = (
    f"INSERT OR REPLACE INTO {_FTS_TABLE} (rowid, doc_id, content) VALUES (?, ?, ?)"
)

# Physical columns update_fields() may touch (metadata is merge-only).
_UPDATABLE_COLUMNS = frozenset(
    {
        "text",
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
        "created_at",
        "updated_at",
        "metadata",
    }
)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _chunk(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _parse_metadata(raw: object) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _row_to_doc(row: tuple) -> MemoryDoc:
    (
        memory_id,
        doc_id,
        text,
        created_at,
        updated_at,
        space_id,
        persona_id,
        session_id,
        importance,
        status,
        access_count,
        last_access_time,
        superseded_by,
        superseded_at,
        valid_from,
        valid_to,
        tx_from,
        tx_to,
        observed_at,
        origin,
        source_agent,
        confidence,
        metadata_json,
    ) = row
    return MemoryDoc(
        doc_id=doc_id,
        text=text,
        created_at=float(created_at),
        updated_at=float(updated_at),
        space_id=space_id,
        persona_id=persona_id,
        session_id=session_id,
        importance=float(importance),
        status=status,
        access_count=int(access_count),
        last_access_time=last_access_time,
        superseded_by=superseded_by,
        superseded_at=superseded_at,
        valid_from=valid_from,
        valid_to=valid_to,
        tx_from=tx_from,
        tx_to=tx_to,
        observed_at=observed_at,
        origin=origin,
        source_agent=source_agent,
        confidence=confidence,
        metadata=_parse_metadata(metadata_json),
        memory_id=int(memory_id),
    )


def _validate_doc(doc: object) -> None:
    """Cheap caller-input validation; raises InvalidRequestError."""
    if not isinstance(doc, MemoryDoc):
        raise InvalidRequestError("doc must be a MemoryDoc instance")
    if not isinstance(doc.doc_id, str) or not doc.doc_id:
        raise InvalidRequestError("doc_id must be a non-empty string")
    if not isinstance(doc.text, str):
        raise InvalidRequestError("text must be a string")
    for name in ("created_at", "updated_at"):
        if not _is_number(getattr(doc, name)):
            raise InvalidRequestError(f"{name} must be a number")
    if not _is_number(doc.importance) or not 0.0 <= float(doc.importance) <= 1.0:
        raise InvalidRequestError("importance must be a number within [0, 1]")
    if doc.status not in VALID_STATUSES:
        raise InvalidRequestError(f"unknown status {doc.status!r}")
    if doc.origin is not None and doc.origin not in VALID_ORIGINS:
        raise InvalidRequestError(f"unknown origin {doc.origin!r}")
    if doc.confidence is not None and (
        not _is_number(doc.confidence) or not 0.0 <= float(doc.confidence) <= 1.0
    ):
        raise InvalidRequestError("confidence must be a number within [0, 1] or None")
    if (
        isinstance(doc.access_count, bool)
        or not isinstance(doc.access_count, int)
        or doc.access_count < 0
    ):
        raise InvalidRequestError("access_count must be a non-negative integer")
    if doc.memory_id is not None and (
        isinstance(doc.memory_id, bool)
        or not isinstance(doc.memory_id, int)
        or doc.memory_id <= 0
    ):
        raise InvalidRequestError("memory_id must be a positive integer or None")
    if doc.superseded_by is not None and (
        isinstance(doc.superseded_by, bool)
        or not isinstance(doc.superseded_by, int)
        or doc.superseded_by <= 0
    ):
        raise InvalidRequestError("superseded_by must be a positive integer or None")
    for name in (
        "observed_at",
        "valid_from",
        "valid_to",
        "tx_from",
        "tx_to",
        "superseded_at",
        "last_access_time",
    ):
        value = getattr(doc, name)
        if value is not None and not _is_number(value):
            raise InvalidRequestError(f"{name} must be a number or None")
    for name in ("space_id", "persona_id", "session_id", "source_agent"):
        value = getattr(doc, name)
        if value is not None and not isinstance(value, str):
            raise InvalidRequestError(f"{name} must be a string or None")
    try:
        json.dumps(doc.metadata, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError("metadata must be JSON serialisable") from exc


def _write_values(doc: MemoryDoc, now: float, existing: MemoryDoc | None) -> tuple:
    """Column values in _DOC_WRITE_COLUMNS order.

    Insert path (existing=None): tx_from falls back to now, tx_to stays as
    given (normally NULL).  Update path: updated_at is always now;
    created_at/tx_from come from doc when provided; valid_to / tx_to /
    superseded_by / superseded_at / last_access_time keep their previous
    values unless explicitly given, so supersede chains stay intact.
    """
    if existing is None:
        created_at = doc.created_at
        tx_from = doc.tx_from if doc.tx_from is not None else now
        tx_to = doc.tx_to
        valid_from = doc.valid_from
        valid_to = doc.valid_to
        superseded_by = doc.superseded_by
        superseded_at = doc.superseded_at
        last_access_time = doc.last_access_time
    else:
        created_at = doc.created_at
        tx_from = doc.tx_from if doc.tx_from is not None else existing.tx_from
        tx_to = doc.tx_to if doc.tx_to is not None else existing.tx_to
        valid_from = (
            doc.valid_from if doc.valid_from is not None else existing.valid_from
        )
        valid_to = doc.valid_to if doc.valid_to is not None else existing.valid_to
        superseded_by = (
            doc.superseded_by
            if doc.superseded_by is not None
            else existing.superseded_by
        )
        superseded_at = (
            doc.superseded_at
            if doc.superseded_at is not None
            else existing.superseded_at
        )
        last_access_time = (
            doc.last_access_time
            if doc.last_access_time is not None
            else existing.last_access_time
        )
    return (
        doc.doc_id,
        doc.text,
        float(created_at),
        float(now),
        doc.space_id,
        doc.persona_id,
        doc.session_id,
        float(doc.importance),
        doc.status,
        int(doc.access_count),
        last_access_time,
        superseded_by,
        superseded_at,
        valid_from,
        valid_to,
        tx_from,
        tx_to,
        doc.observed_at,
        doc.origin,
        doc.source_agent,
        doc.confidence,
        json.dumps(doc.metadata, ensure_ascii=False),
    )


def _validate_statuses(statuses: object) -> tuple[str, ...]:
    if statuses is None:
        return ("active",)
    if isinstance(statuses, str):
        raise InvalidRequestError(
            "statuses must be a sequence of status strings, not a bare string"
        )
    try:
        items = tuple(statuses)
    except TypeError as exc:
        raise InvalidRequestError(
            "statuses must be an iterable of status strings"
        ) from exc
    out: list[str] = []
    for item in items:
        if item not in VALID_STATUSES:
            raise InvalidRequestError(f"unknown status {item!r}")
        if item not in out:
            out.append(item)
    return tuple(out)


def _build_filters(query: DocumentQuery | None) -> tuple[str, list[Any]]:
    """Shared WHERE builder for list/count/iterate/search_fts (validates input)."""
    if query is None:
        q = DocumentQuery()
    elif isinstance(query, DocumentQuery):
        q = query
    else:
        raise InvalidRequestError("query must be a DocumentQuery or None")
    clauses: list[str] = []
    params: list[Any] = []
    effective = list(_validate_statuses(q.statuses))
    if q.include_superseded and "superseded" not in effective:
        effective.append("superseded")
    if effective and set(effective) != VALID_STATUSES:
        clauses.append("status IN ({})".format(", ".join("?" * len(effective))))
        params.extend(effective)
    if q.space_ids:
        spaces = list(dict.fromkeys(q.space_ids))
        for space in spaces:
            if not isinstance(space, str) or not space:
                raise InvalidRequestError("space_ids must contain non-empty strings")
        clauses.append("space_id IN ({})".format(", ".join("?" * len(spaces))))
        params.extend(spaces)
    if q.session_ids:
        sessions = list(dict.fromkeys(q.session_ids))
        for session in sessions:
            if not isinstance(session, str) or not session:
                raise InvalidRequestError("session_ids must contain non-empty strings")
        clauses.append("session_id IN ({})".format(", ".join("?" * len(sessions))))
        params.extend(sessions)
    if q.persona_id is not None:
        if not isinstance(q.persona_id, str) or not q.persona_id:
            raise InvalidRequestError("persona_id must be a non-empty string or None")
        clauses.append("persona_id = ?")
        params.append(q.persona_id)
    if q.origins:
        origins = list(dict.fromkeys(q.origins))
        for origin in origins:
            if origin not in VALID_ORIGINS:
                raise InvalidRequestError(f"unknown origin {origin!r}")
        clauses.append("origin IN ({})".format(", ".join("?" * len(origins))))
        params.extend(origins)
    if q.before is not None:
        before = q.before
        if not isinstance(before, (tuple, list)) or len(before) != 2:
            raise InvalidRequestError("query.before must be a (created_at, id) pair")
        created_at, doc_id = before
        if not _is_number(created_at):
            raise InvalidRequestError("query.before[0] must be a number")
        if isinstance(doc_id, bool) or not isinstance(doc_id, int) or doc_id < 0:
            raise InvalidRequestError("query.before[1] must be a non-negative integer")
        clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
        params.extend((float(created_at), float(created_at), int(doc_id)))
    for attr, column, op in (
        ("created_after", "created_at", ">="),
        ("created_before", "created_at", "<"),
        ("updated_after", "updated_at", ">="),
    ):
        value = getattr(q, attr)
        if value is not None:
            if not _is_number(value):
                raise InvalidRequestError(f"query.{attr} must be a number or None")
            clauses.append(f"{column} {op} ?")
            params.append(float(value))
    if q.after_id is not None:
        if (
            isinstance(q.after_id, bool)
            or not isinstance(q.after_id, int)
            or q.after_id < 0
        ):
            raise InvalidRequestError(
                "query.after_id must be a non-negative integer or None"
            )
        clauses.append("id > ?")
        params.append(int(q.after_id))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def _validate_column_value(key: str, value: object) -> None:
    if key == "text":
        if not isinstance(value, str):
            raise InvalidRequestError("text must be a string")
    elif key == "importance":
        if not _is_number(value) or not 0.0 <= float(value) <= 1.0:
            raise InvalidRequestError("importance must be a number within [0, 1]")
    elif key == "status":
        if value not in VALID_STATUSES:
            raise InvalidRequestError(f"unknown status {value!r}")
    elif key == "origin":
        if value is not None and value not in VALID_ORIGINS:
            raise InvalidRequestError(f"unknown origin {value!r}")
    elif key == "confidence":
        if value is not None and (
            not _is_number(value) or not 0.0 <= float(value) <= 1.0
        ):
            raise InvalidRequestError(
                "confidence must be a number within [0, 1] or None"
            )
    elif key == "access_count":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidRequestError("access_count must be a non-negative integer")
    elif key == "superseded_by":
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
        ):
            raise InvalidRequestError(
                "superseded_by must be a positive integer or None"
            )
    elif key in (
        "created_at",
        "updated_at",
        "last_access_time",
        "superseded_at",
        "valid_from",
        "valid_to",
        "tx_from",
        "tx_to",
        "observed_at",
    ):
        if value is not None and not _is_number(value):
            raise InvalidRequestError(f"{key} must be a number or None")
    elif key in ("space_id", "persona_id", "session_id", "source_agent"):
        if value is not None and not isinstance(value, str):
            raise InvalidRequestError(f"{key} must be a string or None")


class _TxHandle:
    """Concrete TxHandle produced only by SQLiteDocumentStore.transaction()."""

    __slots__ = ("_store", "_task", "_generation", "_active")

    def __init__(
        self, store: SQLiteDocumentStore, task: asyncio.Task, generation: int
    ) -> None:
        self._store = store
        self._task = task
        self._generation = generation
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def _deactivate(self) -> None:
        self._active = False


class _WriteTransaction:
    """Async context manager returned by SQLiteDocumentStore.transaction()."""

    __slots__ = ("_store", "_handle")

    def __init__(self, store: SQLiteDocumentStore) -> None:
        self._store = store
        self._handle: _TxHandle | None = None

    async def __aenter__(self) -> _TxHandle:
        store = self._store
        store._ensure_open()
        if store._tx_reserved or store._writer_task is not None:
            raise TransactionBoundaryError(
                "another write transaction is already active on this store"
            )
        # Reserve synchronously first: two coroutines calling transaction()
        # concurrently must not both pass this point (event-loop atomic).
        store._tx_reserved = True
        try:
            await store._lock.acquire()
        except BaseException:
            store._tx_reserved = False
            raise
        store._tx_generation += 1
        handle = _TxHandle(store, asyncio.current_task(), store._tx_generation)
        self._handle = handle
        try:
            await store._execute(store._writer, "BEGIN IMMEDIATE")
        except BaseException:
            store._tx_reserved = False
            store._lock.release()
            raise
        store._writer_task = asyncio.current_task()
        return handle

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        store = self._store
        handle = self._handle
        try:
            if exc is None:
                try:
                    await store._writer.commit()
                except (sqlite3.Error, aiosqlite.Error) as commit_exc:
                    with contextlib.suppress(Exception):
                        await store._writer.rollback()
                    raise translate_storage_error(commit_exc) from commit_exc
            else:
                # Rollback and re-raise the original exception unchanged.
                with contextlib.suppress(Exception):
                    await store._writer.rollback()
                return False
        finally:
            if handle is not None:
                handle._deactivate()
            store._writer_task = None
            store._tx_reserved = False
            store._lock.release()
        return False


class SQLiteDocumentStore:
    """Single-file SQLite implementation of the frozen DocumentStore port."""

    def __init__(
        self,
        db_path: str,
        *,
        text_processor: object | None = None,
        busy_timeout_ms: int = 10000,
    ) -> None:
        self._db_path = str(db_path)
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._text_processor = text_processor
        self._writer: aiosqlite.Connection | None = None
        self._reader: aiosqlite.Connection | None = None
        self._journal_mode = ""
        self._lock = asyncio.Lock()
        self._writer_task: asyncio.Task | None = None
        self._tx_reserved = False
        self._tx_generation = 0
        self._initialized = False
        self._closed = False

    # -- infrastructure -----------------------------------------------------

    def _ensure_open(self) -> None:
        if (
            not self._initialized
            or self._closed
            or self._writer is None
            or self._reader is None
        ):
            raise ClosedError(
                "document store is not initialized (initialize() first) or has been closed"
            )

    def _conn_for(self, tx: TxHandle | None) -> aiosqlite.Connection:
        """Writer connection inside a transaction, reader connection otherwise."""
        if tx is None:
            self._ensure_open()
            return self._reader
        self._validate_tx(tx)
        return self._writer

    def _validate_tx(self, tx: object) -> None:
        if not isinstance(tx, _TxHandle):
            raise TransactionBoundaryError(
                "tx must be a handle produced by this store's transaction()"
            )
        if tx._store is not self:
            raise TransactionBoundaryError(
                "transaction handle belongs to a different store instance"
            )
        if not tx.active or tx._generation != self._tx_generation:
            raise TransactionBoundaryError(
                "transaction handle is no longer active (already committed or rolled back)"
            )
        if tx._task is not asyncio.current_task():
            raise TransactionBoundaryError(
                "transaction handle belongs to a different task"
            )

    async def _execute(
        self, conn: aiosqlite.Connection, sql: str, params: Sequence = ()
    ) -> aiosqlite.Cursor:
        try:
            return await conn.execute(sql, tuple(params))
        except (sqlite3.Error, aiosqlite.Error) as exc:
            raise translate_storage_error(exc) from exc

    async def _fetchone(
        self, conn: aiosqlite.Connection, sql: str, params: Sequence = ()
    ) -> tuple | None:
        cursor = await self._execute(conn, sql, params)
        try:
            return await cursor.fetchone()
        except (sqlite3.Error, aiosqlite.Error) as exc:
            raise translate_storage_error(exc) from exc
        finally:
            with contextlib.suppress(Exception):
                await cursor.close()

    async def _fetchall(
        self, conn: aiosqlite.Connection, sql: str, params: Sequence = ()
    ) -> list[tuple]:
        cursor = await self._execute(conn, sql, params)
        try:
            return await cursor.fetchall()
        except (sqlite3.Error, aiosqlite.Error) as exc:
            raise translate_storage_error(exc) from exc
        finally:
            with contextlib.suppress(Exception):
                await cursor.close()

    async def _execute_rowcount(
        self, conn: aiosqlite.Connection, sql: str, params: Sequence = ()
    ) -> int:
        cursor = await self._execute(conn, sql, params)
        try:
            return int(cursor.rowcount or 0)
        finally:
            with contextlib.suppress(Exception):
                await cursor.close()

    async def _execute_insert(
        self, conn: aiosqlite.Connection, sql: str, params: Sequence = ()
    ) -> int:
        cursor = await self._execute(conn, sql, params)
        try:
            rowid = cursor.lastrowid
        finally:
            with contextlib.suppress(Exception):
                await cursor.close()
        return int(rowid) if rowid is not None else 0

    @contextlib.asynccontextmanager
    async def _atomic_write(self):
        """Own write transaction on the writer slot; concurrent writers WAIT.

        Used by every write method when tx=None (single call = single
        transaction).  Calling a tx=None write from inside the same task's
        open transaction raises instead of deadlocking; pass tx=<handle>.
        """
        self._ensure_open()
        task = asyncio.current_task()
        if self._writer_task is task:
            raise TransactionBoundaryError(
                "write method called inside the same task's open transaction; pass tx=<handle> instead"
            )
        await self._lock.acquire()
        try:
            conn = self._writer
            if conn is None:
                raise ClosedError("document store has been closed")
            self._writer_task = task
            try:
                await self._execute(conn, "BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    with contextlib.suppress(Exception):
                        await conn.rollback()
                    raise
                try:
                    await conn.commit()
                except (sqlite3.Error, aiosqlite.Error) as commit_exc:
                    with contextlib.suppress(Exception):
                        await conn.rollback()
                    raise translate_storage_error(commit_exc) from commit_exc
            finally:
                self._writer_task = None
        finally:
            self._lock.release()

    def _preprocess(self, text: str) -> str:
        """Upstream preprocessing (jieba/CJK bigrams) via the injected processor."""
        processor = self._text_processor
        if processor is None:
            processor = create_text_processor()
            self._text_processor = processor
        return processor.preprocess_for_bm25(text)

    # -- lifecycle -----------------------------------------------------------

    async def initialize(self) -> None:
        """Open connections and apply pragmas.  Idempotent; re-openable after close()."""
        if self._initialized and not self._closed:
            return
        try:
            journal_mode = await resolve_journal_mode(self._db_path)
            writer = await open_connection(
                self._db_path,
                journal_mode=journal_mode,
                busy_timeout_ms=self._busy_timeout_ms,
                apply_journal_mode=True,
                isolation_level=None,
            )
            try:
                reader = await open_connection(
                    self._db_path,
                    journal_mode=journal_mode,
                    busy_timeout_ms=self._busy_timeout_ms,
                    apply_journal_mode=False,
                    isolation_level=None,
                )
            except BaseException:
                with contextlib.suppress(Exception):
                    await writer.close()
                raise
        except (sqlite3.Error, aiosqlite.Error) as exc:
            raise translate_storage_error(exc) from exc
        self._writer = writer
        self._reader = reader
        self._journal_mode = journal_mode
        self._initialized = True
        self._closed = False
        logger.info(
            f"DocumentStore initialized (db={Path(self._db_path).name}, journal={journal_mode}, "
            f"busy_timeout_ms={self._busy_timeout_ms})"
        )

    async def close(self) -> None:
        """Flush, checkpoint WAL and release connections.  Idempotent."""
        if self._closed or not self._initialized:
            return
        if self._writer_task is not None or self._tx_reserved:
            raise ClosedError(
                "cannot close the document store while a write transaction is active"
            )
        self._closed = True
        self._initialized = False
        writer, reader = self._writer, self._reader
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                with contextlib.suppress(sqlite3.Error):
                    await writer.execute("PRAGMA optimize")
                if self._journal_mode == "WAL":
                    with contextlib.suppress(sqlite3.Error):
                        await writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                with contextlib.suppress(Exception):
                    await writer.close()
        if reader is not None:
            with contextlib.suppress(Exception):
                await reader.close()
        logger.info("DocumentStore closed")

    async def migrate(self) -> SchemaMigrationReport:
        """Apply pending lm_schema_version migrations (safe on every start)."""
        self._ensure_open()
        return await apply_migrations(
            self._db_path, busy_timeout_ms=self._busy_timeout_ms
        )

    def transaction(self) -> _WriteTransaction:
        """Open the single write transaction (BEGIN IMMEDIATE).

        Nested or concurrent calls on the same store raise
        TransactionBoundaryError; each write method with tx=None waits for
        the slot instead and serialises.
        """
        self._ensure_open()
        return _WriteTransaction(self)

    # -- writes ---------------------------------------------------------------

    async def _insert_doc(
        self,
        conn: aiosqlite.Connection,
        doc: MemoryDoc,
        now: float,
        *,
        explicit_id: int | None,
    ) -> int:
        values = _write_values(doc, now, None)
        placeholders = ", ".join("?" * len(values))
        if explicit_id is None:
            sql = (
                f"INSERT INTO documents ({_DOC_WRITE_COLUMNS}) VALUES ({placeholders})"
            )
            return await self._execute_insert(conn, sql, values)
        sql = f"INSERT INTO documents (id, {_DOC_WRITE_COLUMNS}) VALUES (?, {placeholders})"
        return await self._execute_insert(conn, sql, (explicit_id, *values))

    async def _upsert_core(
        self,
        conn: aiosqlite.Connection,
        doc: MemoryDoc,
        now: float,
        processed: str,
    ) -> int:
        if doc.memory_id is not None:
            row = await self._fetchone(
                conn,
                f"SELECT {_DOC_SELECT} FROM documents WHERE id = ?",
                (int(doc.memory_id),),
            )
            if row is not None:
                memory_id = int(row[0])
                values = _write_values(doc, now, _row_to_doc(row))
                await self._execute(
                    conn,
                    f"UPDATE documents SET {_DOC_WRITE_ASSIGNMENTS} WHERE id = ?",
                    (*values, memory_id),
                )
            else:
                memory_id = await self._insert_doc(
                    conn, doc, now, explicit_id=int(doc.memory_id)
                )
        else:
            row = await self._fetchone(
                conn,
                f"SELECT {_DOC_SELECT} FROM documents WHERE doc_id = ?",
                (doc.doc_id,),
            )
            if row is not None:
                memory_id = int(row[0])
                values = _write_values(doc, now, _row_to_doc(row))
                await self._execute(
                    conn,
                    f"UPDATE documents SET {_DOC_WRITE_ASSIGNMENTS} WHERE id = ?",
                    (*values, memory_id),
                )
            else:
                memory_id = await self._insert_doc(conn, doc, now, explicit_id=None)
        # FTS maintenance lives in the same transaction as the document write.
        await self._execute(conn, _FTS_UPSERT_SQL, (memory_id, memory_id, processed))
        return memory_id

    async def upsert(self, doc: MemoryDoc, *, tx: TxHandle | None = None) -> int:
        self._ensure_open()
        _validate_doc(doc)
        now = time.time()
        if tx is None:
            # Tokenise before taking the writer slot (shorter critical section).
            processed = await asyncio.to_thread(self._preprocess, doc.text)
            async with self._atomic_write() as conn:
                return await self._upsert_core(conn, doc, now, processed)
        self._validate_tx(tx)
        processed = await asyncio.to_thread(self._preprocess, doc.text)
        return await self._upsert_core(self._writer, doc, now, processed)

    async def upsert_many(
        self, docs: Sequence[MemoryDoc], *, tx: TxHandle | None = None
    ) -> list[int]:
        self._ensure_open()
        doc_list = list(docs)
        if not doc_list:
            return []
        for item in doc_list:
            _validate_doc(item)
        now = time.time()
        texts = [item.text for item in doc_list]
        processed_list = await asyncio.to_thread(
            lambda: [self._preprocess(text) for text in texts]
        )
        if tx is None:
            async with self._atomic_write() as conn:
                return [
                    await self._upsert_core(conn, item, now, processed)
                    for item, processed in zip(doc_list, processed_list)
                ]
        self._validate_tx(tx)
        return [
            await self._upsert_core(self._writer, item, now, processed)
            for item, processed in zip(doc_list, processed_list)
        ]

    async def update_fields(
        self,
        memory_id: int,
        fields: dict[str, object],
        *,
        tx: TxHandle | None = None,
    ) -> bool:
        self._ensure_open()
        if (
            isinstance(memory_id, bool)
            or not isinstance(memory_id, int)
            or memory_id <= 0
        ):
            raise InvalidRequestError("memory_id must be a positive integer")
        if not isinstance(fields, dict):
            raise InvalidRequestError("fields must be a dict of column values")
        unknown = sorted(set(map(str, fields)) - _UPDATABLE_COLUMNS)
        if unknown:
            raise InvalidRequestError(
                "unknown or non-updatable fields: " + ", ".join(unknown)
            )
        assignments: list[str] = []
        params: list[Any] = []
        for key in sorted(fields):
            value = fields[key]
            if key == "metadata":
                if not isinstance(value, dict):
                    raise InvalidRequestError(
                        "metadata must be a dict (merged into the stored value)"
                    )
                continue
            _validate_column_value(key, value)
            assignments.append(f"{key} = ?")
            params.append(value)
        merge_metadata = "metadata" in fields or "status" in fields
        processed: str | None = None
        if "text" in fields:
            processed = await asyncio.to_thread(self._preprocess, str(fields["text"]))

        async def core(conn: aiosqlite.Connection) -> bool:
            row = await self._fetchone(
                conn, "SELECT metadata FROM documents WHERE id = ?", (memory_id,)
            )
            if row is None:
                return False
            if merge_metadata:
                merged = {
                    **_parse_metadata(row[0]),
                    **(fields.get("metadata") or {}),
                }
                # metadata.status mirrors the physical column so the two
                # can never disagree (independent-review C4).  A valid
                # metadata-only status likewise drives the column.
                if "status" in fields:
                    merged["status"] = fields["status"]
                elif merged.get("status") in VALID_STATUSES:
                    assignments.append("status = ?")
                    params.append(merged["status"])
                assignments.append("metadata = ?")
                params.append(json.dumps(merged, ensure_ascii=False))
            if not assignments:
                return True
            await self._execute(
                conn,
                f"UPDATE documents SET {', '.join(assignments)} WHERE id = ?",
                (*params, memory_id),
            )
            if processed is not None:
                await self._execute(
                    conn, _FTS_UPSERT_SQL, (memory_id, memory_id, processed)
                )
            return True

        if tx is None:
            async with self._atomic_write() as conn:
                return await core(conn)
        self._validate_tx(tx)
        return await core(self._writer)

    async def touch_access(
        self,
        memory_ids: Sequence[int],
        *,
        access_time: float | None = None,
        increment: int = 1,
        tx: TxHandle | None = None,
    ) -> int:
        self._ensure_open()
        ids = list(dict.fromkeys(memory_ids))
        for item in ids:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise InvalidRequestError("memory_ids must contain positive integers")
        if (
            isinstance(increment, bool)
            or not isinstance(increment, int)
            or increment < 0
        ):
            raise InvalidRequestError("increment must be a non-negative integer")
        if access_time is not None and not _is_number(access_time):
            raise InvalidRequestError("access_time must be a number or None")
        if not ids:
            return 0
        stamp = float(time.time() if access_time is None else access_time)

        async def core(conn: aiosqlite.Connection) -> int:
            touched = 0
            for chunk in _chunk(ids, _SQL_PARAM_CHUNK):
                placeholders = ", ".join("?" * len(chunk))
                touched += await self._execute_rowcount(
                    conn,
                    "UPDATE documents SET access_count = access_count + ?, last_access_time = ? "
                    f"WHERE id IN ({placeholders})",
                    (increment, stamp, *chunk),
                )
            return touched

        if tx is None:
            async with self._atomic_write() as conn:
                return await core(conn)
        self._validate_tx(tx)
        return await core(self._writer)

    async def delete(
        self, memory_id: int, *, hard: bool = False, tx: TxHandle | None = None
    ) -> bool:
        self._ensure_open()
        if (
            isinstance(memory_id, bool)
            or not isinstance(memory_id, int)
            or memory_id <= 0
        ):
            raise InvalidRequestError("memory_id must be a positive integer")

        async def core(conn: aiosqlite.Connection) -> bool:
            if hard:
                await self._execute(
                    conn, f"DELETE FROM {_FTS_TABLE} WHERE rowid = ?", (memory_id,)
                )
                affected = await self._execute_rowcount(
                    conn, "DELETE FROM documents WHERE id = ?", (memory_id,)
                )
                return affected > 0
            row = await self._fetchone(
                conn, "SELECT metadata FROM documents WHERE id = ?", (memory_id,)
            )
            merged = {**_parse_metadata(row[0] if row else None), "status": "deleted"}
            affected = await self._execute_rowcount(
                conn,
                "UPDATE documents SET status = ?, updated_at = ?, metadata = ? "
                "WHERE id = ?",
                (
                    "deleted",
                    time.time(),
                    json.dumps(merged, ensure_ascii=False),
                    memory_id,
                ),
            )
            if affected:
                await self._execute(
                    conn, f"DELETE FROM {_FTS_TABLE} WHERE rowid = ?", (memory_id,)
                )
            return affected > 0

        if tx is None:
            async with self._atomic_write() as conn:
                return await core(conn)
        self._validate_tx(tx)
        return await core(self._writer)

    # -- reads ----------------------------------------------------------------

    async def get(
        self, memory_id: int, *, tx: TxHandle | None = None
    ) -> MemoryDoc | None:
        self._ensure_open()
        if (
            isinstance(memory_id, bool)
            or not isinstance(memory_id, int)
            or memory_id <= 0
        ):
            raise InvalidRequestError("memory_id must be a positive integer")
        conn = self._conn_for(tx)
        row = await self._fetchone(
            conn, f"SELECT {_DOC_SELECT} FROM documents WHERE id = ?", (memory_id,)
        )
        return _row_to_doc(row) if row is not None else None

    async def get_by_doc_id(
        self, doc_id: str, *, tx: TxHandle | None = None
    ) -> MemoryDoc | None:
        self._ensure_open()
        if not isinstance(doc_id, str) or not doc_id:
            raise InvalidRequestError("doc_id must be a non-empty string")
        conn = self._conn_for(tx)
        row = await self._fetchone(
            conn, f"SELECT {_DOC_SELECT} FROM documents WHERE doc_id = ?", (doc_id,)
        )
        return _row_to_doc(row) if row is not None else None

    async def get_many(
        self, memory_ids: Sequence[int], *, tx: TxHandle | None = None
    ) -> list[MemoryDoc]:
        self._ensure_open()
        unique = list(dict.fromkeys(memory_ids))
        for item in unique:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise InvalidRequestError("memory_ids must contain positive integers")
        if not unique:
            return []
        conn = self._conn_for(tx)
        rows_by_id: dict[int, tuple] = {}
        for chunk in _chunk(unique, _SQL_PARAM_CHUNK):
            placeholders = ", ".join("?" * len(chunk))
            rows = await self._fetchall(
                conn,
                f"SELECT {_DOC_SELECT} FROM documents WHERE id IN ({placeholders})",
                chunk,
            )
            for row in rows:
                rows_by_id[int(row[0])] = row
        return [_row_to_doc(rows_by_id[item]) for item in unique if item in rows_by_id]

    async def list(
        self, query: DocumentQuery | None = None, *, tx: TxHandle | None = None
    ) -> list[MemoryDoc]:
        self._ensure_open()
        where, params = _build_filters(query)
        effective_query = query if query is not None else DocumentQuery()
        limit_sql = ""
        if effective_query.limit is not None:
            if (
                isinstance(effective_query.limit, bool)
                or not isinstance(effective_query.limit, int)
                or effective_query.limit < 0
            ):
                raise InvalidRequestError(
                    "query.limit must be a non-negative integer or None"
                )
            limit_sql = " LIMIT ?"
            params = [*params, int(effective_query.limit)]
        conn = self._conn_for(tx)
        rows = await self._fetchall(
            conn,
            f"SELECT {_DOC_SELECT} FROM documents{where} ORDER BY created_at DESC, id DESC{limit_sql}",
            params,
        )
        return [_row_to_doc(row) for row in rows]

    async def list_due_documents(
        self,
        *,
        space_ids: Sequence[str],
        date_from: str,
        date_to: str,
        limit: int = 50,
    ) -> list[MemoryDoc]:
        """Active docs whose ``metadata.lm_due`` has a due_date in range.

        P1 due surfacing read path.  Date comparison is on ISO date
        strings (lexicographic = chronological); the caller re-checks the
        exact relation in each entry's timezone, so this is a candidate
        pre-filter, widened by the caller to cover timezone skew.
        """
        self._ensure_open()
        if not space_ids:
            return []
        placeholders = ",".join("?" for _ in space_ids)
        conn = self._conn_for(None)
        rows = await self._fetchall(
            conn,
            f"SELECT {_DOC_SELECT} FROM documents "
            f"WHERE status = 'active' AND space_id IN ({placeholders}) "
            "AND EXISTS (SELECT 1 FROM json_each("
            "json_extract(metadata, '$.lm_due')) AS due "
            "WHERE json_extract(due.value, '$.due_date') BETWEEN ? AND ? "
            "OR json_extract(due.value, '$.recurrence') = 'weekly') "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (*space_ids, date_from, date_to, int(limit)),
        )
        return [_row_to_doc(row) for row in rows]

    async def list_without_due_annotation(
        self, *, limit: int = 200, after_id: int = 0
    ) -> list[MemoryDoc]:
        """Active docs never scanned for due commitments (backfill input)."""
        self._ensure_open()
        conn = self._conn_for(None)
        rows = await self._fetchall(
            conn,
            f"SELECT {_DOC_SELECT} FROM documents "
            "WHERE status = 'active' AND id > ? "
            "AND json_extract(metadata, '$.lm_due_scanned') IS NULL "
            "ORDER BY id ASC LIMIT ?",
            (int(after_id), int(limit)),
        )
        return [_row_to_doc(row) for row in rows]

    def iterate(
        self, query: DocumentQuery | None = None, *, batch_size: int = 500
    ) -> AsyncIterator[MemoryDoc]:
        """Streaming read ordered by id ASC; validates eagerly, batches internally."""
        self._ensure_open()
        where, params = _build_filters(query)
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or batch_size <= 0
        ):
            raise InvalidRequestError("batch_size must be a positive integer")
        return self._iterate_ascending(where, params, int(batch_size))

    async def _iterate_ascending(
        self, where: str, params: list[Any], batch_size: int
    ) -> AsyncIterator[MemoryDoc]:
        cursor = 0
        id_clause = " AND id > ?" if where else " WHERE id > ?"
        while True:
            rows = await self._fetchall(
                self._reader,
                f"SELECT {_DOC_SELECT} FROM documents{where}{id_clause} ORDER BY id ASC LIMIT ?",
                (*params, cursor, batch_size),
            )
            if not rows:
                return
            for row in rows:
                yield _row_to_doc(row)
            if len(rows) < batch_size:
                return
            cursor = int(rows[-1][0])

    async def count(
        self, query: DocumentQuery | None = None, *, tx: TxHandle | None = None
    ) -> int:
        self._ensure_open()
        where, params = _build_filters(query)
        conn = self._conn_for(tx)
        row = await self._fetchone(
            conn, f"SELECT COUNT(*) FROM documents{where}", params
        )
        return int(row[0]) if row is not None else 0

    async def search_fts(
        self,
        match_expr: str,
        *,
        limit: int = 10,
        query: DocumentQuery | None = None,
        tx: TxHandle | None = None,
    ) -> list[FtsHit]:
        """Run an FTS5 MATCH; match_expr arrives pre-tokenised from retrieval."""
        self._ensure_open()
        if not isinstance(match_expr, str) or not match_expr.strip():
            raise InvalidRequestError("match_expr must be a non-empty string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise InvalidRequestError("limit must be a non-negative integer")
        where, params = _build_filters(query)
        # MATCH must filter the FTS table itself; document-side filters from
        # _build_filters arrive as " WHERE ..." and become an AND clause here.
        filter_sql = where.replace(" WHERE ", " AND ", 1) if where else ""
        sql = (
            f"SELECT {_FTS_TABLE}.rowid AS memory_id, bm25({_FTS_TABLE}) AS score "
            f"FROM {_FTS_TABLE} "
            "JOIN documents AS d ON d.id = " + _FTS_TABLE + ".rowid"
            f" WHERE {_FTS_TABLE} MATCH ?" + filter_sql + " ORDER BY score ASC LIMIT ?"
        )
        conn = self._conn_for(tx)
        try:
            rows = await self._fetchall(conn, sql, (match_expr, *params, limit))
        except TransientError as exc:
            lowered = str(exc).lower()
            if "fts5: syntax error" in lowered:
                raise InvalidRequestError(
                    f"malformed FTS match expression: {exc}"
                ) from exc
            raise
        return [FtsHit(memory_id=int(row[0]), rank=float(row[1])) for row in rows]

    async def rebuild_fts(
        self,
        *,
        batch_size: int = 2000,
        resume: bool = True,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FtsRebuildReport:
        """Rebuild the memories FTS index; batched, resumable, idempotent.

        resume=True continues from the lowest live document id that still
        misses an FTS row (an interrupted run leaves only the uncommitted
        batch missing because every batch is atomic).  resume=False always
        rewrites every live row (refreshing stale content).  Both modes are
        idempotent via INSERT OR REPLACE keyed by rowid = memory id.
        """
        self._ensure_open()
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or batch_size <= 0
        ):
            raise InvalidRequestError("batch_size must be a positive integer")
        if on_progress is not None and not callable(on_progress):
            raise InvalidRequestError("on_progress must be callable")
        started = time.monotonic()
        total_row = await self._fetchone(
            self._reader,
            "SELECT COUNT(*) FROM documents WHERE status <> ?",
            ("deleted",),
        )
        total = int(total_row[0]) if total_row is not None else 0

        # Phase 0: drop FTS rows whose rowid no longer maps to a live document
        # (hard-deleted rows and legacy rows written before the rowid=id rule).
        async with self._atomic_write() as conn:
            await self._execute(
                conn,
                f"DELETE FROM {_FTS_TABLE} WHERE rowid IN "
                f"(SELECT rowid FROM {_FTS_TABLE} EXCEPT "
                "SELECT id FROM documents WHERE status <> ?)",
                ("deleted",),
            )

        cursor: int | None = 0
        resumed_from: int | None = None
        skipped = 0
        if resume:
            gap_row = await self._fetchone(
                self._reader,
                f"SELECT MIN(d.id) FROM documents AS d LEFT JOIN {_FTS_TABLE} AS f ON f.rowid = d.id "
                "WHERE d.status <> ? AND f.rowid IS NULL",
                ("deleted",),
            )
            if gap_row is not None and gap_row[0] is not None:
                first_missing = int(gap_row[0])
                cursor = first_missing - 1
                resumed_from = first_missing
                skipped_row = await self._fetchone(
                    self._reader,
                    "SELECT COUNT(*) FROM documents WHERE status <> ? AND id < ?",
                    ("deleted", first_missing),
                )
                skipped = int(skipped_row[0]) if skipped_row is not None else 0
            else:
                cursor = None

        indexed = 0
        if cursor is not None:
            while True:
                rows = await self._fetchall(
                    self._reader,
                    "SELECT id, text FROM documents WHERE status <> ? AND id > ? ORDER BY id ASC LIMIT ?",
                    ("deleted", cursor, batch_size),
                )
                if not rows:
                    break
                texts = [str(row[1]) for row in rows]
                processed_batch = await asyncio.to_thread(
                    lambda texts=texts: [self._preprocess(text) for text in texts]
                )
                async with self._atomic_write() as conn:
                    for (memory_id, _text), tokens in zip(rows, processed_batch):
                        await self._execute(
                            conn,
                            _FTS_UPSERT_SQL,
                            (int(memory_id), int(memory_id), tokens),
                        )
                indexed += len(rows)
                cursor = int(rows[-1][0])
                if on_progress is not None:
                    on_progress(indexed, total)

        return FtsRebuildReport(
            total=total,
            indexed=indexed,
            skipped=skipped,
            failed=0,
            resumed_from=resumed_from,
            duration_ms=(time.monotonic() - started) * 1000.0,
            completed=True,
            error=None,
        )

    async def health(self) -> StorageHealth:
        """Cheap diagnostic snapshot (quick_check, journal mode, row counts)."""
        self._ensure_open()
        conn = self._reader
        quick_row = await self._fetchone(conn, "PRAGMA quick_check(1)")
        integrity = (
            str(quick_row[0])
            if quick_row is not None and quick_row[0] is not None
            else "unknown"
        )
        journal_row = await self._fetchone(conn, "PRAGMA journal_mode")
        journal = (
            str(journal_row[0]).upper()
            if journal_row is not None and journal_row[0]
            else (self._journal_mode or "UNKNOWN")
        )
        schema_version = await current_schema_version(conn)
        documents_row = await self._fetchone(conn, "SELECT COUNT(*) FROM documents")
        fts_row = await self._fetchone(conn, f"SELECT COUNT(*) FROM {_FTS_TABLE}")
        try:
            db_file = Path(self._db_path)
            size_bytes = db_file.stat().st_size
            wal_file = Path(str(db_file) + "-wal")
            if wal_file.is_file():
                size_bytes += wal_file.stat().st_size
        except OSError:
            size_bytes = None
        return StorageHealth(
            ok=(integrity == "ok"),
            db_path=self._db_path,
            journal_mode=journal,
            schema_version=schema_version,
            documents_total=int(documents_row[0]) if documents_row is not None else 0,
            fts_rows=int(fts_row[0]) if fts_row is not None else 0,
            busy_timeout_ms=self._busy_timeout_ms,
            integrity=integrity,
            size_bytes=size_bytes,
        )

    # -- vector generation metadata (ADR-017 amendment A1) ---------------------

    def _validate_generation_meta(self, meta: object) -> IndexMetadata:
        if not isinstance(meta, IndexMetadata):
            raise InvalidRequestError("meta must be an IndexMetadata instance")
        if not isinstance(meta.embedding_model, str) or not meta.embedding_model:
            raise InvalidRequestError("embedding_model must be a non-empty string")
        if not isinstance(meta.version, str) or not meta.version:
            raise InvalidRequestError("version must be a non-empty string")
        if not isinstance(meta.fingerprint, str) or not meta.fingerprint:
            raise InvalidRequestError("fingerprint must be a non-empty string")
        if (
            isinstance(meta.dimension, bool)
            or not isinstance(meta.dimension, int)
            or meta.dimension <= 0
        ):
            raise InvalidRequestError("dimension must be a positive integer")
        if meta.state not in VALID_GENERATION_STATES:
            raise InvalidRequestError(f"unknown generation state {meta.state!r}")
        if not _is_number(meta.created_at):
            raise InvalidRequestError("created_at must be a number")
        if (
            isinstance(meta.count, bool)
            or not isinstance(meta.count, int)
            or meta.count < 0
        ):
            raise InvalidRequestError("count must be a non-negative integer")
        return meta

    async def create_vector_generation(
        self, meta: IndexMetadata, *, tx: TxHandle | None = None
    ) -> int:
        self._ensure_open()
        self._validate_generation_meta(meta)
        sql = (
            "INSERT INTO vector_index_generations "
            "(embedding_model, dimension, index_version, fingerprint, state, created_at, "
            "vector_updated_at, built_count, total_count, last_memory_id, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        params = (
            meta.embedding_model,
            int(meta.dimension),
            meta.version,
            meta.fingerprint,
            meta.state,
            float(meta.created_at),
            meta.vector_updated_at,
            int(meta.count),
            None,
            None,
            None,
        )
        if tx is None:
            async with self._atomic_write() as conn:
                return await self._execute_insert(conn, sql, params)
        self._validate_tx(tx)
        return await self._execute_insert(self._writer, sql, params)

    async def update_vector_generation(
        self,
        generation: int,
        *,
        state: str | None = None,
        vector_updated_at: float | None = None,
        built_count: int | None = None,
        total_count: int | None = None,
        last_memory_id: int | None = None,
        error: str | None = None,
        tx: TxHandle | None = None,
    ) -> None:
        self._ensure_open()
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation <= 0
        ):
            raise InvalidRequestError("generation must be a positive integer")
        if state is not None and state not in VALID_GENERATION_STATES:
            raise InvalidRequestError(f"unknown generation state {state!r}")
        if built_count is not None and (
            isinstance(built_count, bool)
            or not isinstance(built_count, int)
            or built_count < 0
        ):
            raise InvalidRequestError("built_count must be a non-negative integer")
        if total_count is not None and (
            isinstance(total_count, bool)
            or not isinstance(total_count, int)
            or total_count < 0
        ):
            raise InvalidRequestError("total_count must be a non-negative integer")
        if last_memory_id is not None and (
            isinstance(last_memory_id, bool)
            or not isinstance(last_memory_id, int)
            or last_memory_id < 0
        ):
            # Cursor semantics (ADR-017): 0 means "nothing processed yet" and is a
            # valid checkpoint; the VectorIndex adapter filters the remaining
            # source rows with `memory_id > last_memory_id`.
            raise InvalidRequestError(
                "last_memory_id must be a non-negative integer or None"
            )
        if vector_updated_at is not None and not _is_number(vector_updated_at):
            raise InvalidRequestError("vector_updated_at must be a number or None")
        if error is not None and not isinstance(error, str):
            raise InvalidRequestError("error must be a string or None")
        sets: list[str] = []
        params: list[Any] = []
        if state is not None:
            sets.append("state = ?")
            params.append(state)
        if vector_updated_at is not None:
            sets.append("vector_updated_at = ?")
            params.append(float(vector_updated_at))
        if built_count is not None:
            sets.append("built_count = ?")
            params.append(int(built_count))
        if total_count is not None:
            sets.append("total_count = ?")
            params.append(int(total_count))
        if last_memory_id is not None:
            sets.append("last_memory_id = ?")
            params.append(int(last_memory_id))
        if error is not None:
            sets.append("error = ?")
            params.append(error)
        if not sets:
            return
        sql = (
            "UPDATE vector_index_generations SET "
            + ", ".join(sets)
            + " WHERE generation = ?"
        )
        if tx is None:
            async with self._atomic_write() as conn:
                await self._execute(conn, sql, (*params, generation))
            return
        self._validate_tx(tx)
        await self._execute(self._writer, sql, (*params, generation))

    async def activate_vector_generation(
        self, generation: int, *, tx: TxHandle | None = None
    ) -> None:
        self._ensure_open()
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation <= 0
        ):
            raise InvalidRequestError("generation must be a positive integer")

        async def core(conn: aiosqlite.Connection) -> None:
            await self._execute(
                conn,
                "UPDATE vector_index_generations SET state = ? WHERE state = ?",
                ("retired", "active"),
            )
            affected = await self._execute_rowcount(
                conn,
                "UPDATE vector_index_generations SET state = ?, activated_at = ? WHERE generation = ?",
                ("active", time.time(), generation),
            )
            if not affected:
                raise NotFoundError(f"vector generation {generation} does not exist")

        if tx is None:
            async with self._atomic_write() as conn:
                await core(conn)
            return
        self._validate_tx(tx)
        await core(self._writer)

    @staticmethod
    def _generation_row_to_meta(row: tuple) -> IndexMetadata:
        (
            generation,
            embedding_model,
            dimension,
            index_version,
            fingerprint,
            state,
            created_at,
            activated_at,
            vector_updated_at,
            built_count,
            total_count,
            last_memory_id,
            error,
        ) = row
        del activated_at, total_count, last_memory_id, error  # not part of the DTO
        return IndexMetadata(
            embedding_model=embedding_model,
            dimension=int(dimension),
            version=index_version,
            fingerprint=fingerprint,
            generation=int(generation),
            created_at=float(created_at),
            vector_updated_at=vector_updated_at,
            state=state,
            count=int(built_count),
        )

    async def get_vector_generation(
        self, generation: int | None = None, *, tx: TxHandle | None = None
    ) -> IndexMetadata | None:
        self._ensure_open()
        if generation is not None and (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation <= 0
        ):
            raise InvalidRequestError("generation must be a positive integer or None")
        conn = self._conn_for(tx)
        if generation is None:
            row = await self._fetchone(
                conn,
                "SELECT generation, embedding_model, dimension, index_version, fingerprint, "
                "state, created_at, activated_at, vector_updated_at, built_count, total_count, "
                "last_memory_id, error FROM vector_index_generations WHERE state = ?",
                ("active",),
            )
        else:
            row = await self._fetchone(
                conn,
                "SELECT generation, embedding_model, dimension, index_version, fingerprint, "
                "state, created_at, activated_at, vector_updated_at, built_count, total_count, "
                "last_memory_id, error FROM vector_index_generations WHERE generation = ?",
                (generation,),
            )
        return self._generation_row_to_meta(row) if row is not None else None

    async def list_vector_generations(
        self, *, states: Sequence[str] | None = None
    ) -> list[IndexMetadata]:
        self._ensure_open()
        params: list[Any] = []
        where = ""
        if states is not None:
            state_list = list(dict.fromkeys(states))
            for state in state_list:
                if state not in VALID_GENERATION_STATES:
                    raise InvalidRequestError(f"unknown generation state {state!r}")
            if state_list:
                where = " WHERE state IN ({})".format(", ".join("?" * len(state_list)))
                params.extend(state_list)
        rows = await self._fetchall(
            self._reader,
            "SELECT generation, embedding_model, dimension, index_version, fingerprint, "
            "state, created_at, activated_at, vector_updated_at, built_count, total_count, "
            f"last_memory_id, error FROM vector_index_generations{where} ORDER BY generation DESC",
            params,
        )
        return [self._generation_row_to_meta(row) for row in rows]

    async def delete_vector_generation(
        self, generation: int, *, tx: TxHandle | None = None
    ) -> bool:
        self._ensure_open()
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation <= 0
        ):
            raise InvalidRequestError("generation must be a positive integer")

        async def core(conn: aiosqlite.Connection) -> bool:
            row = await self._fetchone(
                conn,
                "SELECT state FROM vector_index_generations WHERE generation = ?",
                (generation,),
            )
            if row is None:
                return False
            state = row[0]
            if state == "active":
                raise ConflictError("the active vector generation cannot be deleted")
            if state == "building":
                raise ConflictError(
                    "only retired or failed vector generations can be deleted"
                )
            affected = await self._execute_rowcount(
                conn,
                "DELETE FROM vector_index_generations WHERE generation = ?",
                (generation,),
            )
            return affected > 0

        if tx is None:
            async with self._atomic_write() as conn:
                return await core(conn)
        self._validate_tx(tx)
        return await core(self._writer)

    # -- legacy bulk import (M1.5 batch; ADR-023) ---------------------------

    async def import_legacy_rows(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[object]],
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Bulk-insert rows into one ported runtime table (ADR-023).

        The SQL lives in livingmemory/storage/legacy_import.py, so the
        migration tool never becomes a second storage implementation.
        See that module and ports-contract.md section 11 for the full
        contract (whitelist, column/width validation, plain INSERT,
        ConflictError on unique-key collisions, transaction rules).
        """
        self._ensure_open()
        return await _import_legacy_rows(self, table, columns, rows, tx=tx)

    # -- atoms and sources (W2b1 batch; ADR-026) ---------------------------
    async def insert_atoms(
        self,
        parent_memory_id: int,
        atoms: Sequence[Any],
        *,
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Insert the memory atoms owned by one memory document (ADR-026)."""
        self._ensure_open()
        return await _atom_store.insert_many(self, atoms, tx=tx)

    async def list_atoms_by_parent(
        self,
        parent_memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> list[Any]:
        """Return the atoms owned by one memory document (oldest first)."""
        self._ensure_open()
        return await _atom_store.get_by_parent(self, parent_memory_id, tx=tx)

    async def delete_atoms_by_parent(
        self,
        parent_memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Delete the atoms of one memory document (rows deleted)."""
        self._ensure_open()
        return await _atom_store.delete_by_parent(self, parent_memory_id, tx=tx)

    async def count_atoms(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Number of atoms, optionally scoped by parent space (A9)."""
        self._ensure_open()
        return await _atom_store.count_atoms(self, space_ids=space_ids, tx=tx)

    async def sweep_atom_decay(self, *, now: float, limit: int = 500) -> dict[str, int]:
        """M4 decay sweep over memory_atoms (see atom_store.sweep_decay)."""
        self._ensure_open()
        return await _atom_store.sweep_decay(self, now=now, limit=limit)

    async def archive_expired_valid(
        self, *, now: float, grace_seconds: float = 30 * 86400.0, limit: int = 200
    ) -> int:
        """Archive active docs whose validity ended past the grace window.

        Status transition only; the row stays readable via include
        statuses.  Grace keeps recently-ended facts recallable.
        """
        self._ensure_open()
        cutoff = float(now) - float(grace_seconds)
        async with self._atomic_write() as conn:
            rows = await self._fetchall(
                conn,
                "SELECT id FROM documents WHERE status = 'active' "
                "AND valid_to IS NOT NULL AND valid_to < ? "
                "ORDER BY id ASC LIMIT ?",
                (cutoff, int(limit)),
            )
            ids = [int(row[0]) for row in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                await conn.execute(
                    f"UPDATE documents SET status = 'archived' "
                    f"WHERE id IN ({placeholders})",
                    ids,
                )
        return len(ids)

    async def upsert_memory_source(
        self,
        memory_id: int,
        source: Sequence[Any],
        *,
        tx: TxHandle | None = None,
    ) -> None:
        """Store the original messages of one memory (upsert by memory_id)."""
        self._ensure_open()
        await _source_store.upsert_source(self, memory_id, source, tx=tx)

    async def get_memory_source(
        self,
        memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> list[Any] | None:
        """Return the stored source messages of one memory, or None."""
        self._ensure_open()
        return await _source_store.get_source(self, memory_id, tx=tx)

    async def delete_memory_source(
        self,
        memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Delete the stored source messages of one memory."""
        self._ensure_open()
        return await _source_store.delete_source(self, memory_id, tx=tx)

    async def rebuild_fts_table(
        self,
        fts_table: str,
        *,
        batch_size: int = 2000,
        tx: TxHandle | None = None,
    ) -> int:
        """Rebuild one ported FTS index from its base table (ADR-023).

        Content is the kernel-preprocessed text (jieba tokens + CJK
        bigrams) matching the frozen tokenize='unicode61' DDL.  Batched
        and repeatable: a second run yields the same row count and never
        duplicates a row.  Returns the number of indexed rows.
        """
        self._ensure_open()
        return await _rebuild_fts_table(self, fts_table, batch_size=batch_size, tx=tx)

    # -- graph artifacts (W2b2 batch; ADR-027) ---------------------------
    # The graph SQL lives in storage/graph_store.py; the port methods only
    # delegate, so the engine never sees a statement.
    async def store_graph_structure(
        self,
        nodes: Sequence[GraphNode],
        edges: Sequence[GraphEdge],
        entries: Sequence[GraphEntry],
        *,
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Store one memory's graph structure (ADR-027)."""
        self._ensure_open()
        return await _graph_store.store_graph_structure(
            self, nodes, edges, entries, tx=tx
        )

    async def delete_graph_for_memory(
        self,
        source_memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Delete the graph artifacts of one memory (ADR-027)."""
        self._ensure_open()
        return await _graph_store.delete_graph_for_memory(self, source_memory_id, tx=tx)

    async def search_graph_entries(
        self,
        fts_query: str,
        *,
        limit: int = 10,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[dict[str, Any]]:
        """Search the graph entry FTS index (ADR-027)."""
        self._ensure_open()
        return await _graph_store.search_entries_by_fts(
            self,
            fts_query,
            limit=limit,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )

    async def search_graph_node_ids(
        self,
        tokens: Sequence[str],
        *,
        limit: int = 20,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Node ids matching the given tokens (ADR-027)."""
        self._ensure_open()
        return await _graph_store.search_node_ids_by_tokens(
            self,
            tokens,
            limit=limit,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )

    async def list_graph_entries_for_nodes(
        self,
        node_ids: Sequence[int],
        *,
        limit: int = 20,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[dict[str, Any]]:
        """Entries linked to the given nodes (ADR-027)."""
        self._ensure_open()
        return await _graph_store.entries_for_node_ids(
            self,
            node_ids,
            limit=limit,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )

    async def list_graph_neighbor_node_ids(
        self,
        node_ids: Sequence[int],
        *,
        limit: int = 20,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Adjacent node ids through visible edges (ADR-027)."""
        self._ensure_open()
        return await _graph_store.neighbor_node_ids(
            self,
            node_ids,
            limit=limit,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )

    async def graph_snapshot(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        limit: int = 100,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> dict[str, Any]:
        """Scoped graph node/edge snapshot for the dashboard (P2)."""
        self._ensure_open()
        return await _graph_store.graph_snapshot(
            self, space_ids=space_ids, limit=limit, statuses=statuses, tx=tx
        )

    async def graph_stats(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        tx: TxHandle | None = None,
    ) -> dict[str, int]:
        """Counts of graph nodes / edges / entries (ADR-027, scoped A9)."""
        self._ensure_open()
        return await _graph_store.graph_stats(self, space_ids=space_ids, tx=tx)

    # -- vector scope + graph vector half (W2c batch; ADR-029 / A8) ----------
    async def list_document_ids(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[int]:
        """In-scope document ids for the vector route's pre-filter (A8)."""
        self._ensure_open()
        query = DocumentQuery(
            space_ids=tuple(space_ids) if space_ids else None,
            persona_id=persona_id,
            statuses=tuple(statuses),
        )
        where, params = _build_filters(query)
        conn = self._conn_for(tx)
        rows = await self._fetchall(
            conn, f"SELECT id FROM documents{where} ORDER BY id ASC", params
        )
        return [int(row[0]) for row in rows]

    async def list_graph_vector_entry_ids(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[int]:
        """In-scope graph vector_doc_ids only (P2 latency pre-filter)."""
        self._ensure_open()
        return await _graph_store.list_vector_entry_ids(
            self,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )

    async def get_graph_vector_entries(
        self,
        vector_doc_ids: Sequence[int],
        *,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[dict[str, Any]]:
        """Graph vector entry details for hit ids, scope re-checked."""
        self._ensure_open()
        return await _graph_store.get_vector_entries(
            self,
            vector_doc_ids,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )

    async def update_graph_entry_vector_doc_ids(
        self,
        entry_vector_doc_ids: Mapping[int, int],
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Persist graph-vector document ids on graph entries (A8)."""
        self._ensure_open()
        return await _graph_store.update_entry_vector_doc_ids(
            self, entry_vector_doc_ids, tx=tx
        )

    async def list_graph_vector_entries(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[dict[str, Any]]:
        """Graph entries carrying a vector_doc_id, scope-filtered (A8)."""
        self._ensure_open()
        return await _graph_store.list_vector_entries(
            self,
            space_ids=space_ids,
            persona_id=persona_id,
            statuses=statuses,
            tx=tx,
        )


def create_document_store(
    db_path: str,
    *,
    text_processor: object | None = None,
    busy_timeout_ms: int = 10000,
) -> SQLiteDocumentStore:
    """Factory for the SQLite DocumentStore (frozen signature).

    text_processor: object providing preprocess_for_bm25(text) -> str;
    defaults to the standalone kernel TextProcessor (jieba + CJK bigrams).
    """
    if not isinstance(db_path, str) or not db_path.strip():
        raise InvalidRequestError("db_path must be a non-empty string")
    if (
        isinstance(busy_timeout_ms, bool)
        or not isinstance(busy_timeout_ms, int)
        or busy_timeout_ms <= 0
    ):
        raise InvalidRequestError("busy_timeout_ms must be a positive integer")
    if text_processor is not None and not callable(
        getattr(text_processor, "preprocess_for_bm25", None)
    ):
        raise InvalidRequestError(
            "text_processor must provide preprocess_for_bm25(text) -> str"
        )
    return SQLiteDocumentStore(
        db_path, text_processor=text_processor, busy_timeout_ms=busy_timeout_ms
    )
