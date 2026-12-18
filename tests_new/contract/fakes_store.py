# Fake DocumentStore implementation for contract tests.
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from livingmemory.ports import (
    ClosedError,
    ConflictError,
    IndexMetadata,
    InvalidRequestError,
    MemoryDoc,
    NotFoundError,
)
from livingmemory.ports.document_store import (
    PORTABLE_FTS_TABLES,
    PORTABLE_LEGACY_TABLES,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _now() -> float:
    return time.time()


def _require_open(store: "FakeDocumentStore") -> None:
    if not store._open:
        raise ClosedError("DocumentStore is not initialized")


# ---------------------------------------------------------------------------
# FakeDocumentStore
# ---------------------------------------------------------------------------
@dataclass
class _Generation:
    meta: IndexMetadata


class FakeDocumentStore:
    """Minimal conforming DocumentStore: rows in a dict, FTS as substring match."""

    def __init__(self) -> None:
        self._open = False
        self._rows: dict[int, MemoryDoc] = {}
        self._next_id = 1
        self._tx_depth = 0
        self._generations: dict[int, IndexMetadata] = {}
        self._next_generation = 1
        self._legacy_rows: dict[str, list[tuple]] = {}

    # -- lifecycle ---------------------------------------------------------
    async def initialize(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False

    async def migrate(self):
        from livingmemory.ports import SchemaMigrationReport
        return SchemaMigrationReport(from_version=1, to_version=1, applied=(), checksum_ok=True, duration_ms=0.0, already_current=True)

    def transaction(self):
        return _FakeTx(self)

    async def _begin(self):
        if not self._open:
            raise ClosedError("store closed")
        if self._tx_depth:
            from livingmemory.ports import TransactionBoundaryError
            raise TransactionBoundaryError("nested transaction")
        self._tx_depth += 1
        return _FakeTxHandle(self)

    # -- writes ------------------------------------------------------------
    async def upsert(self, doc: MemoryDoc, *, tx=None) -> int:
        _require_open(self)
        memory_id = doc.memory_id or self._next_id
        self._next_id = max(self._next_id, memory_id + 1)
        stored = replace(doc, memory_id=memory_id)
        if memory_id in self._rows:
            old = self._rows[memory_id]
            stored = replace(stored, created_at=old.created_at)
        self._rows[memory_id] = stored
        return memory_id

    async def upsert_many(self, docs, *, tx=None) -> list:
        ids = []
        for d in docs:
            ids.append(await self.upsert(d, tx=tx))
        return ids

    _FIELD_WHITELIST = {"importance", "status", "text", "metadata", "access_count"}

    async def update_fields(self, memory_id: int, fields: dict, *, tx=None) -> bool:
        _require_open(self)
        if memory_id not in self._rows:
            return False
        unknown = set(fields) - self._FIELD_WHITELIST
        if unknown:
            raise InvalidRequestError(f"unknown fields: {sorted(unknown)}")
        row = self._rows[memory_id]
        updates = dict(fields)
        meta = updates.pop("metadata", None)
        new_values = {}
        for f in ("importance", "status", "text"):
            if f in updates:
                new_values[f] = updates[f]
        if meta is not None:
            new_values["metadata"] = {**(row.metadata or {}), **meta}
        self._rows[memory_id] = replace(row, **new_values)
        return True

    async def touch_access(self, memory_ids, *, access_time=None, increment=1, tx=None) -> int:
        _require_open(self)
        n = 0
        for mid in memory_ids:
            row = self._rows.get(mid)
            if row is not None:
                self._rows[mid] = replace(row, access_count=row.access_count + increment, last_access_time=access_time or _now())
                n += 1
        return n

    async def delete(self, memory_id: int, *, hard: bool = False, tx=None) -> bool:
        _require_open(self)
        row = self._rows.get(memory_id)
        if row is None:
            return False
        if hard:
            del self._rows[memory_id]
        else:
            self._rows[memory_id] = replace(row, status="deleted")
        return True

    # -- reads -------------------------------------------------------------
    async def get(self, memory_id: int, *, tx=None):
        _require_open(self)
        return self._rows.get(memory_id)

    async def get_by_doc_id(self, doc_id: str, *, tx=None):
        _require_open(self)
        for row in self._rows.values():
            if row.doc_id == doc_id:
                return row
        return None

    async def get_many(self, memory_ids, *, tx=None) -> list:
        out = []
        for mid in memory_ids:
            row = self._rows.get(mid)
            if row is not None:
                out.append(row)
        return out

    def _filter(self, query):
        rows = list(self._rows.values())
        if query is None:
            return rows
        if query.space_ids is not None:
            rows = [r for r in rows if r.space_id in query.space_ids]
        rows = [r for r in rows if r.status in (query.statuses or ("active",))]
        if query.after_id is not None:
            rows = [r for r in rows if r.memory_id > query.after_id]
        if query.created_after is not None:
            rows = [r for r in rows if r.created_at > query.created_after]
        if query.created_before is not None:
            rows = [r for r in rows if r.created_at < query.created_before]
        if query.limit is not None:
            rows = rows[: query.limit]
        return rows

    async def list(self, query=None, *, tx=None) -> list:
        _require_open(self)
        rows = self._filter(query)
        rows.sort(key=lambda r: r.memory_id)
        return rows

    async def iterate(self, query=None, *, batch_size: int = 500):
        _require_open(self)
        rows = self._filter(query)
        rows.sort(key=lambda r: r.memory_id)
        for r in rows:
            yield r

    async def count(self, query=None, *, tx=None) -> int:
        _require_open(self)
        return len(self._filter(query))

    async def search_fts(self, match_expr: str, *, limit: int = 10, query=None, tx=None) -> list:
        from livingmemory.ports import FtsHit
        _require_open(self)
        terms = [t for t in match_expr.replace(" OR ", " ").split() if t]
        rows = self._filter(query)
        hits = []
        for row in sorted(rows, key=lambda r: r.memory_id):
            if any(t.lower() in row.text.lower() for t in terms):
                hits.append(FtsHit(memory_id=row.memory_id, rank=-float(len(terms))))
            if len(hits) >= limit:
                break
        return hits

    async def rebuild_fts(self, *, batch_size: int = 2000, resume: bool = True, on_progress=None):
        from livingmemory.ports import FtsRebuildReport
        _require_open(self)
        total = len(self._rows)
        if on_progress:
            on_progress(total, total)
        return FtsRebuildReport(total=total, indexed=total, duration_ms=0.0)

    async def health(self):
        from livingmemory.ports import StorageHealth
        _require_open(self)
        return StorageHealth(ok=True, db_path=":memory:", journal_mode="wal", schema_version=1, documents_total=len(self._rows), fts_rows=len(self._rows), busy_timeout_ms=10000)

    # -- vector generation metadata (amendment A1) --------------------------
    async def create_vector_generation(self, meta: IndexMetadata, *, tx=None) -> int:
        _require_open(self)
        g = self._next_generation
        self._next_generation += 1
        stored = replace(meta, generation=g)
        self._generations[g] = stored
        return g

    async def update_vector_generation(self, generation: int, *, state=None, vector_updated_at=None, built_count=None, total_count=None, last_memory_id=None, error=None, tx=None) -> None:
        _require_open(self)
        meta = self._generations[generation]
        updates = {}
        if state is not None:
            updates["state"] = state
        if vector_updated_at is not None:
            updates["vector_updated_at"] = vector_updated_at
        if built_count is not None:
            updates["count"] = built_count
        self._generations[generation] = replace(meta, **updates)

    async def activate_vector_generation(self, generation: int, *, tx=None) -> None:
        _require_open(self)
        if generation not in self._generations:
            raise NotFoundError(f"generation {generation} not found")
        for g, meta in self._generations.items():
            if meta.state == "active":
                self._generations[g] = replace(meta, state="retired")
        self._generations[generation] = replace(self._generations[generation], state="active")

    async def get_vector_generation(self, generation=None, *, tx=None):
        _require_open(self)
        if generation is None:
            for meta in self._generations.values():
                if meta.state == "active":
                    return meta
            return None
        return self._generations.get(generation)

    async def list_vector_generations(self, *, states=None) -> list:
        _require_open(self)
        metas = sorted(self._generations.values(), key=lambda m: m.generation, reverse=True)
        if states is not None:
            metas = [m for m in metas if m.state in states]
        return metas

    async def delete_vector_generation(self, generation: int, *, tx=None) -> bool:
        _require_open(self)
        meta = self._generations.get(generation)
        if meta is None:
            return False
        if meta.state == "active":
            raise ConflictError("cannot delete the active generation")
        del self._generations[generation]
        return True

    # -- legacy bulk import (M1.5 batch; ADR-023) ---------------------------
    async def import_legacy_rows(self, table, columns, rows, *, tx=None) -> int:
        _require_open(self)
        if table not in PORTABLE_LEGACY_TABLES:
            raise InvalidRequestError(
                f"table {table!r} is not a portable legacy table"
            )
        width = len(list(columns))
        materialized: list[tuple] = []
        for row in rows:
            values = tuple(row)
            if len(values) != width:
                raise InvalidRequestError("row width does not match the columns")
            materialized.append(values)
        self._legacy_rows.setdefault(table, []).extend(materialized)
        return len(materialized)

    async def rebuild_fts_table(self, fts_table, *, batch_size: int = 2000, tx=None) -> int:
        _require_open(self)
        if fts_table not in PORTABLE_FTS_TABLES:
            raise InvalidRequestError(
                f"fts_table {fts_table!r} is not a portable FTS table"
            )
        return 0


class _FakeTxHandle:
    def __init__(self, store) -> None:
        self._store = store
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def _invalidate(self) -> None:
        self._active = False
        self._store._tx_depth -= 1

class _FakeTx:
    def __init__(self, store) -> None:
        self._store = store
        self._handle = None

    async def __aenter__(self):
        self._handle = await self._store._begin()
        return self._handle

    async def __aexit__(self, exc_type, exc, tb):
        self._handle._invalidate()
        return False
