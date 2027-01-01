# Fake DocumentStore implementation for contract tests.
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any

from livingmemory.models.memory_atom import MemoryAtom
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


def _require_open(store: FakeDocumentStore) -> None:
    if not store._open:
        raise ClosedError("DocumentStore is not initialized")


# ---------------------------------------------------------------------------
# Ported runtime tables (M1.5 batch; ADR-023 / ports-contract §11 + A3)
# ---------------------------------------------------------------------------
# The contract layer owns its own schema for the ported tables: the fake must
# be able to validate "the column exists in the target table DDL" and "a
# unique-key conflict aborts the whole batch" without borrowing the storage
# implementation (the fakes exist so the SAME assertions can later run
# against the real adapter).
_PORTABLE_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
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

#: Unique constraints per portable table (single column or composite).
_PORTABLE_TABLE_UNIQUE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "memory_atoms": (("id",),),
    "atom_store_fts_state": (("key",),),
    "graph_nodes": (("id",), ("node_key",)),
    "graph_edges": (("id",), ("edge_key",)),
    "graph_entries": (("id",), ("entry_key",)),
    "graph_entry_nodes": (("entry_id", "node_id"),),
    "memory_sources": (("memory_id",),),
    "memory_profiles": (("id",), ("scope", "persona_id")),
    "memory_profile_history": (("id",),),
    "sessions": (("id",), ("session_id",)),
    "messages": (("id",),),
    "external_api_keys": (("id",), ("name",), ("key_hash",)),
    "external_api_idempotency": (("idempotency_key",),),
}

#: fts table -> (base table, id column, content column) for the rebuild.
_PORTABLE_FTS_BASE: dict[str, tuple[str, str, str]] = {
    "memory_atoms_fts": ("memory_atoms", "id", "content"),
    "livingmemory_graph_entries_fts": ("graph_entries", "id", "content"),
}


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
        # M1.5 batch: ported runtime tables + their rebuilt FTS indexes
        self._legacy_rows: dict[str, list[dict]] = {}
        self._fts_rows: dict[str, list[tuple[int, str]]] = {}
        # W2b1 batch (A6): atoms and source messages
        self._atoms: dict[int, MemoryAtom] = {}
        self._next_atom_id = 1
        self._sources: dict[int, list[dict]] = {}
        # W2b2 batch (A7): graph artifacts
        self._graph_nodes: dict[str, Any] = {}
        self._graph_node_ids: dict[str, int] = {}
        self._graph_edges: dict[str, Any] = {}
        self._graph_entries: dict[int, dict[str, Any]] = {}

    # -- lifecycle ---------------------------------------------------------
    async def initialize(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False

    async def migrate(self):
        from livingmemory.ports import SchemaMigrationReport

        return SchemaMigrationReport(
            from_version=1,
            to_version=1,
            applied=(),
            checksum_ok=True,
            duration_ms=0.0,
            already_current=True,
        )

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
        if meta is not None or "status" in new_values:
            merged = {**(row.metadata or {}), **(meta or {})}
            if "status" in new_values:
                merged["status"] = new_values["status"]
            new_values["metadata"] = merged
        self._rows[memory_id] = replace(row, **new_values)
        return True

    async def touch_access(
        self, memory_ids, *, access_time=None, increment=1, tx=None
    ) -> int:
        _require_open(self)
        n = 0
        for mid in memory_ids:
            row = self._rows.get(mid)
            if row is not None:
                self._rows[mid] = replace(
                    row,
                    access_count=row.access_count + increment,
                    last_access_time=access_time or _now(),
                )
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
            self._rows[memory_id] = replace(
                row,
                status="deleted",
                metadata={**(row.metadata or {}), "status": "deleted"},
            )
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

    async def search_fts(
        self, match_expr: str, *, limit: int = 10, query=None, tx=None
    ) -> list:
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

    async def rebuild_fts(
        self, *, batch_size: int = 2000, resume: bool = True, on_progress=None
    ):
        from livingmemory.ports import FtsRebuildReport

        _require_open(self)
        total = len(self._rows)
        if on_progress:
            on_progress(total, total)
        return FtsRebuildReport(total=total, indexed=total, duration_ms=0.0)

    async def health(self):
        from livingmemory.ports import StorageHealth

        _require_open(self)
        return StorageHealth(
            ok=True,
            db_path=":memory:",
            journal_mode="wal",
            schema_version=1,
            documents_total=len(self._rows),
            fts_rows=len(self._rows),
            busy_timeout_ms=10000,
        )

    # -- vector generation metadata (amendment A1) --------------------------
    async def create_vector_generation(self, meta: IndexMetadata, *, tx=None) -> int:
        _require_open(self)
        g = self._next_generation
        self._next_generation += 1
        stored = replace(meta, generation=g)
        self._generations[g] = stored
        return g

    async def update_vector_generation(
        self,
        generation: int,
        *,
        state=None,
        vector_updated_at=None,
        built_count=None,
        total_count=None,
        last_memory_id=None,
        error=None,
        tx=None,
    ) -> None:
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
        self._generations[generation] = replace(
            self._generations[generation], state="active"
        )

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
        metas = sorted(
            self._generations.values(), key=lambda m: m.generation, reverse=True
        )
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

    # -- legacy bulk import (M1.5 batch; ADR-023 / ports-contract §11 + A3) --
    @staticmethod
    def _key_fingerprints(table: str, row: dict) -> set:
        """Unique-constraint fingerprints of one row.

        A constraint whose columns contain NULL never conflicts (SQLite UNIQUE
        treats NULLs as distinct), so such rows are skipped.
        """
        out = set()
        for cols in _PORTABLE_TABLE_UNIQUE_KEYS[table]:
            values = [row.get(c) for c in cols]
            if any(v is None for v in values):
                continue
            out.add(tuple(values))
        return out

    async def import_legacy_rows(self, table, columns, rows, *, tx=None) -> int:
        """Bulk-insert rows into one ported runtime table.

        Contract (ports-contract §11, clarified by A3):
        * the table must be one of PORTABLE_LEGACY_TABLES;
        * every column must exist in the target table DDL;
        * every row must have exactly the column count;
        * plain INSERT (no upsert): a unique-key conflict raises ConflictError
          and the WHOLE batch is rolled back;
        * foreign keys are NOT resolved - dangling references are imported and
          counted by the migration tool (A3 #3).
        """
        _require_open(self)
        if table not in PORTABLE_LEGACY_TABLES:
            raise InvalidRequestError(f"table {table!r} is not a portable legacy table")
        known = _PORTABLE_TABLE_COLUMNS[table]
        cols = tuple(columns)
        unknown = [c for c in cols if c not in known]
        if unknown:
            raise InvalidRequestError(
                f"unknown columns for table {table!r}: {sorted(unknown)}"
            )
        width = len(cols)
        prepared = []
        for row in rows:
            values = tuple(row)
            if len(values) != width:
                raise InvalidRequestError(
                    f"row width {len(values):d} does not match the column count "
                    f"{width:d}"
                )
            prepared.append(dict(zip(cols, values)))
        existing = list(self._legacy_rows.get(table, ()))
        seen = set()
        for item in existing:
            seen |= self._key_fingerprints(table, item)
        staged = list(existing)
        for item in prepared:
            fingerprints = self._key_fingerprints(table, item)
            if fingerprints & seen:
                # ConflictError aborts the batch: nothing is written.
                raise ConflictError(
                    f"unique key conflict while importing into table {table!r}"
                )
            seen |= fingerprints
            staged.append(item)
        self._legacy_rows[table] = staged
        return len(prepared)

    async def rebuild_fts_table(
        self, fts_table, *, batch_size: int = 2000, tx=None
    ) -> int:
        """Rebuild one ported FTS index from its base table.

        Contract (ports-contract §11, clarified by A3 #1): every base-table row
        is indexable (no status / expires_at filter), the return value is the
        CURRENT total index rows, and re-running must not grow the index.

        The fake stores the raw content: the kernel preprocessing (jieba +
        CJK bigrams) belongs to the storage layer, the contract only freezes
        the row-count semantics.
        """
        _require_open(self)
        if fts_table not in PORTABLE_FTS_TABLES:
            raise InvalidRequestError(
                f"FTS table {fts_table!r} is not a portable FTS table"
            )
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or batch_size <= 0
        ):
            raise InvalidRequestError("batch_size must be a positive integer")
        base_table, id_column, content_column = _PORTABLE_FTS_BASE[fts_table]
        index = []
        for item in self._legacy_rows.get(base_table, ()):
            row_id = item.get(id_column)
            content = item.get(content_column)
            if row_id is None or content is None:
                continue
            index.append((int(row_id), str(content)))
        self._fts_rows[fts_table] = index
        return len(index)

    # -- atoms and sources (W2b1 batch; ADR-026) ---------------------------
    async def insert_atoms(self, parent_memory_id, atoms, *, tx=None) -> list:
        _require_open(self)
        ids = []
        for atom in atoms:
            atom_id = self._next_atom_id
            self._next_atom_id += 1
            self._atoms[atom_id] = replace(
                atom, atom_id=atom_id, parent_memory_id=parent_memory_id
            )
            ids.append(atom_id)
        return ids

    async def list_atoms_by_parent(self, parent_memory_id, *, tx=None) -> list:
        _require_open(self)
        return [
            atom
            for atom in self._atoms.values()
            if atom.parent_memory_id == parent_memory_id
        ]

    async def delete_atoms_by_parent(self, parent_memory_id, *, tx=None) -> int:
        _require_open(self)
        doomed = [
            atom_id
            for atom_id, atom in self._atoms.items()
            if atom.parent_memory_id == parent_memory_id
        ]
        for atom_id in doomed:
            del self._atoms[atom_id]
        return len(doomed)

    async def count_atoms(self, *, space_ids=None, tx=None) -> int:
        _require_open(self)
        if space_ids is None:
            return len(self._atoms)
        return sum(
            1
            for atom in self._atoms.values()
            if (doc := self._rows.get(atom.parent_memory_id)) is not None
            and doc.space_id in space_ids
        )

    async def upsert_memory_source(self, memory_id, source, *, tx=None) -> None:
        _require_open(self)
        self._sources[int(memory_id)] = [dict(item) for item in source]

    async def get_memory_source(self, memory_id, *, tx=None):
        _require_open(self)
        stored = self._sources.get(int(memory_id))
        return list(stored) if stored is not None else None

    async def delete_memory_source(self, memory_id, *, tx=None) -> int:
        _require_open(self)
        return 1 if self._sources.pop(int(memory_id), None) is not None else 0

    # -- graph artifacts (W2b2 batch; ADR-027) ---------------------------
    async def store_graph_structure(self, nodes, edges, entries, *, tx=None) -> list:
        """Store one memory's graph structure (fake)."""
        _require_open(self)
        entry_ids = []
        for node in nodes:
            if node.node_key not in self._graph_nodes:
                self._graph_node_ids[node.node_key] = len(self._graph_node_ids) + 1
            self._graph_nodes[node.node_key] = node
        for edge in edges:
            self._graph_edges[edge.edge_key] = edge
        for entry in entries:
            entry_id = len(self._graph_entries) + 1
            self._graph_entries[entry_id] = {
                "entry_key": entry.entry_key,
                "source_memory_id": entry.source_memory_id,
                "session_id": entry.session_id,
                "persona_id": entry.persona_id,
                "entry_type": entry.entry_type,
                "relation_type": entry.relation_type,
                "content": entry.content,
                "metadata": dict(entry.metadata or {}),
                "node_keys": list(entry.node_keys),
            }
            entry_ids.append(entry_id)
        return entry_ids

    async def delete_graph_for_memory(self, source_memory_id, *, tx=None) -> int:
        _require_open(self)
        doomed = [
            entry_id
            for entry_id, row in self._graph_entries.items()
            if row["source_memory_id"] == int(source_memory_id)
        ]
        for entry_id in doomed:
            del self._graph_entries[entry_id]
        return len(doomed)

    def _graph_entry_visible(self, row, space_ids, persona_id, statuses) -> bool:
        if space_ids is not None and row["session_id"] not in space_ids:
            return False
        if persona_id is not None and row["persona_id"] != persona_id:
            return False
        doc = self._rows.get(row["source_memory_id"])
        return doc is None or doc.status in statuses

    async def search_graph_entries(
        self,
        fts_query,
        *,
        limit=10,
        space_ids=None,
        persona_id=None,
        statuses=("active",),
        tx=None,
    ) -> list:
        _require_open(self)
        terms = [t for t in str(fts_query).replace(" OR ", " ").split() if t]
        hits = []
        for entry_id, row in sorted(self._graph_entries.items()):
            if not self._graph_entry_visible(row, space_ids, persona_id, statuses):
                continue
            if any(term.lower() in str(row["content"]).lower() for term in terms):
                hits.append(
                    {
                        "entry_id": entry_id,
                        "source_memory_id": row["source_memory_id"],
                        "content": row["content"],
                        "metadata": dict(row["metadata"]),
                        "entry_type": row["entry_type"],
                        "relation_type": row["relation_type"],
                        "score": 1.0,
                    }
                )
            if len(hits) >= limit:
                break
        return hits

    async def search_graph_node_ids(
        self,
        tokens,
        *,
        limit=20,
        space_ids=None,
        persona_id=None,
        statuses=("active",),
        tx=None,
    ) -> list:
        _require_open(self)
        wanted = [str(token) for token in tokens if str(token)]
        ids = []
        for node_key, node in sorted(self._graph_nodes.items()):
            if not any(token in node.canonical_value for token in wanted):
                continue
            linked = [
                row
                for row in self._graph_entries.values()
                if node_key in row["node_keys"]
            ]
            if linked:
                if not any(
                    self._graph_entry_visible(row, space_ids, persona_id, statuses)
                    for row in linked
                ):
                    continue
            elif space_ids is not None or persona_id is not None:
                continue
            ids.append(self._graph_node_ids[node_key])
            if len(ids) >= limit:
                break
        return ids

    async def list_graph_entries_for_nodes(
        self,
        node_ids,
        *,
        limit=20,
        space_ids=None,
        persona_id=None,
        statuses=("active",),
        tx=None,
    ) -> list:
        _require_open(self)
        wanted_ids = {int(node_id) for node_id in node_ids}
        wanted_keys = {
            key
            for key, node_id in self._graph_node_ids.items()
            if node_id in wanted_ids
        }
        hits = []
        for entry_id, row in sorted(self._graph_entries.items()):
            if not wanted_keys.intersection(row["node_keys"]):
                continue
            if not self._graph_entry_visible(row, space_ids, persona_id, statuses):
                continue
            hits.append(
                {
                    "entry_id": entry_id,
                    "source_memory_id": row["source_memory_id"],
                    "content": row["content"],
                    "metadata": dict(row["metadata"]),
                    "entry_type": row["entry_type"],
                    "relation_type": row["relation_type"],
                    "score": 1.0,
                    "hit_count": 1,
                    "hub_penalty": 1.0,
                }
            )
            if len(hits) >= limit:
                break
        return hits

    async def list_graph_neighbor_node_ids(
        self,
        node_ids,
        *,
        limit=20,
        space_ids=None,
        persona_id=None,
        statuses=("active",),
        tx=None,
    ) -> list:
        _require_open(self)
        wanted = {int(node_id) for node_id in node_ids}
        key_by_id = {v: k for k, v in self._graph_node_ids.items()}
        neighbors: list[int] = []
        for edge in self._graph_edges.values():
            if getattr(edge, "status", "active") != "active":
                continue
            doc = self._rows.get(edge.source_memory_id)
            if doc is not None and doc.status not in statuses:
                continue
            if space_ids is not None or persona_id is not None:
                proof = any(
                    self._graph_entry_visible(row, space_ids, persona_id, statuses)
                    and edge.source_key in row["node_keys"]
                    and edge.target_key in row["node_keys"]
                    for row in self._graph_entries.values()
                )
                if not proof and not (
                    space_ids is not None
                    and doc is not None
                    and doc.space_id in space_ids
                    and persona_id is None
                ):
                    continue
            source_id = self._graph_node_ids.get(edge.source_key)
            target_id = self._graph_node_ids.get(edge.target_key)
            for mine, other in ((source_id, target_id), (target_id, source_id)):
                if mine in wanted and other is not None and other not in wanted:
                    if other not in neighbors and key_by_id.get(other) is not None:
                        neighbors.append(other)
        return neighbors[:limit]

    async def graph_stats(self, *, space_ids=None, tx=None) -> dict:
        _require_open(self)
        if space_ids is None:
            return {
                "graph_nodes": len(self._graph_nodes),
                "graph_edges": len(self._graph_edges),
                "graph_entries": len(self._graph_entries),
            }

        def in_scope(memory_id) -> bool:
            doc = self._rows.get(memory_id)
            return doc is not None and doc.space_id in space_ids

        entries = [
            e for e in self._graph_entries.values() if in_scope(e["source_memory_id"])
        ]
        edges = [
            e for e in self._graph_edges.values() if in_scope(e.source_memory_id)
        ]
        node_keys = {e.source_key for e in edges} | {e.target_key for e in edges}
        return {
            "graph_nodes": len(node_keys),
            "graph_edges": len(edges),
            "graph_entries": len(entries),
        }

    # -- vector scope + graph vector half (W2c batch; ADR-029 / A8) ----------
    async def list_document_ids(
        self, *, space_ids=None, persona_id=None, statuses=("active",), tx=None
    ) -> list:
        _require_open(self)
        return sorted(
            memory_id
            for memory_id, row in self._rows.items()
            if (not space_ids or row.space_id in space_ids)
            and (persona_id is None or row.persona_id == persona_id)
            and row.status in statuses
        )

    async def update_graph_entry_vector_doc_ids(
        self, entry_vector_doc_ids, *, tx=None
    ) -> int:
        _require_open(self)
        updated = 0
        for entry_id, vector_doc_id in entry_vector_doc_ids.items():
            row = self._graph_entries.get(int(entry_id))
            if row is not None:
                row["vector_doc_id"] = int(vector_doc_id)
                updated += 1
        return updated

    async def list_graph_vector_entries(
        self, *, space_ids=None, persona_id=None, statuses=("active",), tx=None
    ) -> list:
        _require_open(self)
        hits = []
        for entry_id, row in sorted(self._graph_entries.items()):
            if row.get("vector_doc_id") is None:
                continue
            if space_ids and row["session_id"] not in space_ids:
                continue
            if persona_id is not None and row["persona_id"] != persona_id:
                continue
            source = self._rows.get(row["source_memory_id"])
            if source is not None and source.status not in statuses:
                continue
            hits.append(
                {
                    "entry_id": entry_id,
                    "source_memory_id": row["source_memory_id"],
                    "vector_doc_id": int(row["vector_doc_id"]),
                    "content": row["content"],
                    "metadata": dict(row["metadata"]),
                }
            )
        return hits

    # -- test helpers (not part of the port) --------------------------------
    def legacy_table(self, table: str) -> list:
        """Rows imported into one portable table."""
        return list(self._legacy_rows.get(table, ()))

    def fts_index(self, fts_table: str) -> list:
        """Current content of one rebuilt portable FTS index."""
        return list(self._fts_rows.get(fts_table, ()))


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
