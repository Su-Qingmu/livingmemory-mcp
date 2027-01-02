"""DocumentStore - authoritative document persistence on a single SQLite file
(FROZEN, M1).

Why this port also owns transactions
------------------------------------
ADR-005 makes one SQLite file + one writer connection the service authority, and
the eight-port freeze has no separate unit-of-work port.  DocumentStore is
therefore the owner of the database lifecycle: connection, WAL/pragma policy,
versioned migrations, FTS maintenance and the write-transaction factory.
Every other storage-backed port receives a `TxHandle` produced here.

Lifecycle
---------
1. `await initialize()`   - open connections, ensure tables, apply pragmas.
                             Idempotent; may be called again after close().
2. `await migrate()`      - apply lm_schema_version migrations (never destructive,
                             never in-place on the read-only source database).
3. ... service runs ...
4. `await close()`        - flush, checkpoint WAL, close.  Idempotent.
Any method called before initialize() or after close() raises ClosedError.

Transaction contract
--------------------
* `transaction()` is an async context manager.  Entry acquires the single
  writer connection (BEGIN IMMEDIATE, busy_timeout=10000 ms) under an asyncio
  lock and yields a TxHandle; normal exit commits, exception rolls back and the
  original exception is re-raised unchanged.
* Nested / concurrent `transaction()` on the same store raises
  TransactionBoundaryError (no savepoints in v1).
* Each write method is atomic on its own when `tx=None`; with `tx=<handle>` it
  joins the caller's transaction and MUST NOT commit or roll back.
* Reads accept `tx` as well so a caller sees its own uncommitted writes.
* Cancellation: a cancelled await inside `transaction()` triggers rollback and
  CancelledError propagates.

Error semantics
---------------
* InvalidRequestError   - malformed query (negative limit, bad status, bad cursor).
* NotFoundError         - delete/get by id of a non-existing row when the caller
                          requested strict behaviour (default: None / False).
* ConflictError         - unique doc_id collision with different content.
* DataIntegrityError    - checksum/version mismatch, broken supersede chain.
* TransientError        - SQLite busy/locked after busy_timeout, disk full.
* ClosedError           - lifecycle violation.

Derived-index contract
----------------------
FTS rows are synchronised inside the same transaction as the document write
(no triggers); `rebuild_fts()` rebuilds the whole index from `documents`
resumably.  Vector rows are NOT touched by this port.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol, runtime_checkable

from livingmemory.models.graph_models import GraphEdge, GraphEntry, GraphNode
from livingmemory.models.memory_atom import MemoryAtom

from .context import TxHandle
from .types import (
    DocumentQuery,
    FtsHit,
    FtsRebuildReport,
    IndexMetadata,
    MemoryDoc,
    SchemaMigrationReport,
    StorageHealth,
)

# Tables the migration tool may bulk-import (ADR-023).  These are the ported
# upstream runtime tables; the frozen core objects (documents, FTS tables,
# lm_schema_version, vector_index_generations) are managed by their own
# dedicated methods and are therefore NOT listed here.
PORTABLE_LEGACY_TABLES: frozenset[str] = frozenset(
    {
        "memory_atoms",
        "atom_store_fts_state",
        "graph_nodes",
        "graph_edges",
        "graph_entries",
        "graph_entry_nodes",
        "memory_sources",
        "memory_profiles",
        "memory_profile_history",
        "sessions",
        "messages",
        "external_api_keys",
        "external_api_idempotency",
    }
)

# FTS indexes that can be rebuilt from their base table.
PORTABLE_FTS_TABLES: frozenset[str] = frozenset(
    {"memory_atoms_fts", "livingmemory_graph_entries_fts"}
)


@runtime_checkable
class DocumentStore(Protocol):
    # -- lifecycle ---------------------------------------------------------
    async def initialize(self) -> None:
        """Open the database, ensure schema, apply pragmas.  Idempotent."""
        ...

    async def close(self) -> None:
        """Flush and release connections.  Idempotent."""
        ...

    async def migrate(self) -> SchemaMigrationReport:
        """Apply pending versioned migrations; returns what was applied.

        Must be safe to run on every start; must never modify a database it was
        not pointed at (the legacy source database is opened read-only by the
        migration tool, never here).
        """
        ...

    def transaction(self) -> AbstractAsyncContextManager[TxHandle]:
        """Open the single write transaction (BEGIN IMMEDIATE) - see contract above."""
        ...

    # -- writes (all accept an optional tx) --------------------------------
    async def upsert(self, doc: MemoryDoc, *, tx: TxHandle | None = None) -> int:
        """Insert or update by (id | doc_id) and keep the FTS row in sync.

        Returns the memory id (rowid).  `created_at`/`tx_from` are set from
        `doc` when provided, otherwise to now; `updated_at` is always set to
        now.  On update the previous values of `valid_to`/`tx_to` are
        preserved unless explicitly given.
        """
        ...

    async def upsert_many(
        self, docs: Sequence[MemoryDoc], *, tx: TxHandle | None = None
    ) -> list[int]:
        """Batch variant; same atomicity rules (single transaction)."""
        ...

    async def update_fields(
        self, memory_id: int, fields: dict[str, object], *, tx: TxHandle | None = None
    ) -> bool:
        """Targeted column update (physical columns + metadata merge).

        Only whitelisted columns may be updated; unknown keys raise
        InvalidRequestError.  Keeps the FTS row in sync when `text` changes.
        """
        ...

    async def touch_access(
        self,
        memory_ids: Sequence[int],
        *,
        access_time: float | None = None,
        increment: int = 1,
        tx: TxHandle | None = None,
    ) -> int:
        """Bump access_count/last_access_time (upstream access reinforcement)."""
        ...

    async def delete(
        self, memory_id: int, *, hard: bool = False, tx: TxHandle | None = None
    ) -> bool:
        """Soft delete (status="deleted", FTS row removed) or hard delete (row removed)."""
        ...

    # -- reads -------------------------------------------------------------
    async def get(
        self, memory_id: int, *, tx: TxHandle | None = None
    ) -> MemoryDoc | None: ...

    async def get_by_doc_id(
        self, doc_id: str, *, tx: TxHandle | None = None
    ) -> MemoryDoc | None: ...

    async def get_many(
        self, memory_ids: Sequence[int], *, tx: TxHandle | None = None
    ) -> list[MemoryDoc]: ...

    async def list(
        self, query: DocumentQuery | None = None, *, tx: TxHandle | None = None
    ) -> list[MemoryDoc]:
        """Filtered read; `query.limit` caps the result (None = no limit)."""
        ...

    async def iterate(
        self,
        query: DocumentQuery | None = None,
        *,
        batch_size: int = 500,
    ) -> AsyncIterator[MemoryDoc]:
        """Streaming read ordered by id ASC (rebuild/export paths)."""
        ...

    async def count(
        self, query: DocumentQuery | None = None, *, tx: TxHandle | None = None
    ) -> int: ...

    async def search_fts(
        self,
        match_expr: str,
        *,
        limit: int = 10,
        query: DocumentQuery | None = None,
        tx: TxHandle | None = None,
    ) -> list[FtsHit]:
        """Run an FTS5 MATCH over the memories index.

        `match_expr` is already tokenised by the retrieval layer (jieba tokens +
        CJK bigrams, OR-joined) - this port does not tokenise.  Rows are
        restricted to documents matching `query` (status/space filters).
        """
        ...

    async def rebuild_fts(
        self,
        *,
        batch_size: int = 2000,
        resume: bool = True,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FtsRebuildReport:
        """Rebuild the memories FTS index from `documents`; resumable, batched.

        Uses the upstream preprocessing (jieba + CJK bigrams) via the injected
        text processor.  Re-running after an interruption must not duplicate
        rows (insert-or-replace by memory id).
        """
        ...

    async def health(self) -> StorageHealth:
        """Cheap diagnostic snapshot (pragma quick_check, journal mode, counts)."""
        ...

    # -- vector generation metadata (ADR-017; amendment A1 of M1 freeze) ----
    # All SQL for vector_index_generations stays in the storage layer; the
    # VectorIndex adapter calls these methods instead of opening its own
    # SQLite connection.
    async def create_vector_generation(
        self, meta: IndexMetadata, *, tx: TxHandle | None = None
    ) -> int:
        """Insert a generation row (state usually "building"); returns generation id.

        Raises ConflictError when another "building" row exists for the same
        fingerprint or an "active" row already exists and state=="active".
        """
        ...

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
        """Update checkpoint / counters / state of a generation (None = unchanged)."""
        ...

    async def activate_vector_generation(
        self, generation: int, *, tx: TxHandle | None = None
    ) -> None:
        """Atomic switch: previous active -> retired, target -> active (+activated_at)."""
        ...

    async def get_vector_generation(
        self, generation: int | None = None, *, tx: TxHandle | None = None
    ) -> IndexMetadata | None:
        """Generation metadata; generation=None returns the active one."""
        ...

    async def list_vector_generations(
        self, *, states: Sequence[str] | None = None
    ) -> list[IndexMetadata]:
        """All generations (optionally filtered by state), newest first."""
        ...

    async def delete_vector_generation(
        self, generation: int, *, tx: TxHandle | None = None
    ) -> bool:
        """Delete a retired/failed generation row (active rows are refused -> ConflictError)."""
        ...

    # -- legacy bulk import (M1.5 batch; ADR-023) -------------------------
    # Migration support only: the storage layer owns every SQL statement for
    # the ported runtime tables, so the migration tool never touches business
    # tables directly (no second storage implementation).
    async def import_legacy_rows(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[object]],
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Bulk-insert rows into one ported runtime table.

        * `table` must be one of PORTABLE_LEGACY_TABLES (see below); any
          other name -> InvalidRequestError.
        * `columns` must exist in that table (validated against the table's
          own DDL) and every row must have exactly that width -> otherwise
          InvalidRequestError.
        * Plain INSERT (no upsert): a duplicate primary key / unique value
          raises ConflictError and the whole batch is rolled back.
        * Foreign-key relations are NOT resolved here. The caller imports
          parents first (documents -> atoms / graph_nodes -> graph_edges ->
          graph_entries -> graph_entry_nodes -> sessions -> messages) and
          reports dangling references itself.
        * The call is one transaction (or joins `tx`); returns the number of
          inserted rows.
        """
        ...

    # -- atoms and sources (W2b1 batch; ADR-026) ---------------------------
    # The engine owns no SQL: atoms and source messages live in the storage
    # layer like every other business table, and the engine reaches them
    # through these narrow port methods.
    async def insert_atoms(
        self,
        parent_memory_id: int,
        atoms: Sequence[MemoryAtom],
        *,
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Insert the memory atoms owned by one memory document.

        * The time-derived fields (created_at / last_accessed_at / ttl_days /
          decay_type / expires_at) are recomputed by the storage layer, as
          upstream does.
        * Each atom also gets one FTS row in the same transaction.
        * Returns the new atom ids in input order.
        """
        ...

    async def list_atoms_by_parent(
        self,
        parent_memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> list[MemoryAtom]:
        """Return the atoms owned by one memory document (oldest first)."""
        ...

    async def delete_atoms_by_parent(
        self,
        parent_memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Delete the atoms of one memory document (rows deleted)."""
        ...

    async def count_atoms(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Number of atoms; ``space_ids`` restricts to atoms whose parent
        document lives in one of those spaces (empty tuple = 0, A9)."""
        ...

    async def upsert_memory_source(
        self,
        memory_id: int,
        source: Sequence[Mapping[str, Any]],
        *,
        tx: TxHandle | None = None,
    ) -> None:
        """Store the original messages of one memory (upsert by memory_id)."""
        ...

    async def get_memory_source(
        self,
        memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> list[Mapping[str, Any]] | None:
        """Return the stored source messages of one memory, or None."""
        ...

    async def delete_memory_source(
        self,
        memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Delete the stored source messages of one memory."""
        ...

    async def rebuild_fts_table(
        self,
        fts_table: str,
        *,
        batch_size: int = 2000,
        tx: TxHandle | None = None,
    ) -> int:
        """Rebuild a ported FTS index from its base table; returns rows indexed.

        * `fts_table` must be one of PORTABLE_FTS_TABLES; anything else ->
          InvalidRequestError.
        * Content is the kernel-preprocessed text (jieba tokens + CJK bigrams),
          matching the tokenize='unicode61' DDL in the frozen schema.
        * Batched and resumable: re-running must not duplicate rows.
        """
        ...

    # -- graph artifacts (W2b2 batch; ADR-027) -----------------------------
    # The graph tables (graph_nodes / graph_edges / graph_entries /
    # graph_entry_nodes) live in the storage layer like every other business
    # table; the engine reaches them through these narrow port methods.
    async def store_graph_structure(
        self,
        nodes: Sequence[GraphNode],
        edges: Sequence[GraphEdge],
        entries: Sequence[GraphEntry],
        *,
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Write one memory's graph nodes, edges and entries.

        * Every entry gets its FTS row in the same transaction.
        * The entry scope column carries the standalone space_id
          (ADR-027 section 3).
        * Returns the new entry ids.
        """
        ...

    async def delete_graph_for_memory(
        self,
        source_memory_id: int,
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Delete the graph artifacts of one memory (entries deleted)."""
        ...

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
        """Search the graph entry FTS index.

        The scope filter is applied in SQL before LIMIT so other spaces
        cannot crowd out the candidates.  `fts_query` is already tokenised by
        the retrieval layer; this port does not tokenise.  `statuses` is the
        visible-status口径 shared by every route (default active only;
        include_superseded widens it in the engine).
        """
        ...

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
        """Node ids whose canonical value matches one of the tokens.

        Structural scope/persona/status filtering: a node only linked
        from another space/persona or a non-visible memory does not match.
        """
        ...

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
        """Entries linked to the given nodes (one hop expansion)."""
        ...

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
        """Nodes adjacent through visible edges (scope/persona/status)."""
        ...

    async def graph_stats(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        tx: TxHandle | None = None,
    ) -> dict[str, int]:
        """Counts of graph nodes / edges / entries.  ``space_ids``
        restricts entries/edges to source documents in those spaces and
        nodes to those reachable from them (empty tuple = zeroes, A9)."""
        ...

    # -- vector scope + graph vector half (W2c batch; ADR-029 / A8) ----------
    # The vector route must narrow its candidate set by scope BEFORE the
    # FAISS top-k (same rule as BM25/Graph, ADR-025): the engine asks for the
    # in-scope document ids and passes them as the port's allowed_ids
    # selector.  The graph vector half additionally persists the graph-vector
    # document id on graph_entries (upstream update_entry_vector_doc_ids).
    async def list_document_ids(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[int]:
        """Ids of documents in scope (space/persona/status), ascending.

        This is the pre-filter candidate set for the vector route: filtering
        happens before the FAISS limit, so other spaces cannot crowd out the
        in-scope candidates.  An empty result means "no candidates", not
        "no filter".
        """
        ...

    async def update_graph_entry_vector_doc_ids(
        self,
        entry_vector_doc_ids: Mapping[int, int],
        *,
        tx: TxHandle | None = None,
    ) -> int:
        """Persist graph-vector document ids on graph entries (upstream seam).

        ``entry_vector_doc_ids`` maps graph entry id -> vector_doc_id.  The
        upstream manager stores the aggregated per-memory vector id on the
        first entry only; this port stores exactly the mapping it is given.
        Returns rows updated.
        """
        ...

    async def list_graph_vector_entries(
        self,
        *,
        space_ids: Sequence[str] | None = None,
        persona_id: str | None = None,
        statuses: Sequence[str] = ("active",),
        tx: TxHandle | None = None,
    ) -> list[dict[str, Any]]:
        """Graph entries carrying a vector_doc_id, scope-filtered in SQL.

        Each row: entry_id / source_memory_id / vector_doc_id / content /
        metadata (dict).  This is the candidate set + hydration source for
        the graph vector route, filtered before any vector limit.
        """
        ...
