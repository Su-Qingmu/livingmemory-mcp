"""Frozen data-transfer objects shared by the eight ports (M1 freeze).

Conventions
-----------
* All timestamps are UTC epoch seconds (`float`), matching the upstream
  plugin.  `None` means unknown / unbounded.
* DTOs are frozen dataclasses with `slots`; treat every `dict`/`tuple` field as
  read-only after construction.
* DTO constructors perform only cheap shape checks (`ValueError`) - they are a
  programmer-error guard.  User input validation belongs to the port and MUST
  raise `InvalidRequestError`.
* `metadata` payloads must stay JSON-serialisable (dict/list/str/int/float/bool/None).
* Field names follow the upstream documents table where one exists
  (`doc_id`, `superseded_by`, `superseded_at`, `access_count`, ...) so the
  copy-on-extract kernel keeps working unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

MemoryStatus = Literal["active", "archived", "superseded", "deleted"]
Origin = Literal["owner", "agent", "untrusted", "system"]
RouteName = Literal["bm25", "vector", "graph", "hybrid", "recent", "agentic"]
WriteAction = Literal["created", "merged", "duplicate", "updated"]
TaskState = Literal["pending", "claimed", "running", "done", "failed", "dead"]


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TimeRange:
    """Half-open interval [start, end) in UTC epoch seconds."""

    start: float | None = None
    end: float | None = None


# --------------------------------------------------------------------------
# Documents (authoritative SQLite rows)
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class MemoryDoc:
    """One row of the standalone `documents` table.

    Dual temporal columns (ADR-019):
      * valid_from / valid_to  - when the fact holds in the real world.
      * tx_from / tx_to        - when the system recorded / retired this version.
    `superseded_by` / `superseded_at` are kept for upstream compatibility and
    MUST mirror tx_to on the superseded row.
    """

    doc_id: str
    text: str
    created_at: float
    updated_at: float
    space_id: str | None = None
    persona_id: str | None = None
    session_id: str | None = None
    importance: float = 0.5
    status: MemoryStatus = "active"
    access_count: int = 0
    last_access_time: float | None = None
    superseded_by: int | None = None
    superseded_at: float | None = None
    valid_from: float | None = None
    valid_to: float | None = None
    tx_from: float | None = None
    tx_to: float | None = None
    observed_at: float | None = None
    origin: Origin | None = None
    source_agent: str | None = None
    confidence: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    memory_id: int | None = None  # assigned by the store


@dataclass(frozen=True, slots=True)
class DocumentQuery:
    """Structured filter for DocumentStore reads."""

    space_ids: tuple[str, ...] | None = None
    statuses: tuple[str, ...] = ("active",)
    include_superseded: bool = False
    created_after: float | None = None
    created_before: float | None = None
    updated_after: float | None = None
    after_id: int | None = None
    limit: int | None = None
    # -- A5 (W2a): scope filters required by the upstream BM25 scope rule ----
    # The upstream BM25 route applies scope/status filters *before* LIMIT, so
    # the filters have to reach SQL.  Post-filtering in the engine would let
    # rows of other scopes crowd the candidate pool away (algorithm change).
    session_ids: tuple[str, ...] | None = None
    persona_id: str | None = None
    origins: tuple[str, ...] | None = None
    # Newest-first cursor: (created_at, id) strictly older than this pair.
    before: tuple[float, int] | None = None


@dataclass(frozen=True, slots=True)
class FtsHit:
    memory_id: int
    rank: float  # raw SQLite bm25() value (lower is better); normalisation is the caller's job


@dataclass(frozen=True, slots=True)
class SchemaMigrationReport:
    from_version: int
    to_version: int
    applied: tuple[int, ...]
    checksum_ok: bool
    duration_ms: float
    already_current: bool = False


@dataclass(frozen=True, slots=True)
class FtsRebuildReport:
    total: int
    indexed: int
    skipped: int = 0
    failed: int = 0
    resumed_from: int | None = None
    duration_ms: float = 0.0
    completed: bool = True
    error: str | None = None


@dataclass(frozen=True, slots=True)
class StorageHealth:
    ok: bool
    db_path: str
    journal_mode: str
    schema_version: int
    documents_total: int
    fts_rows: int
    busy_timeout_ms: int
    integrity: str = "ok"
    size_bytes: int | None = None


# --------------------------------------------------------------------------
# Query side
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class MemoryHit:
    """Public hit shape.  Serialises to upstream MemoryHit:
    {id: memory_id, text, score, metadata: {create_time, importance, ...}}.
    """

    memory_id: int
    text: str
    score: float | None = None
    space_id: str | None = None
    created_at: float | None = None
    importance: float | None = None
    route: RouteName | None = None
    doc_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        """Upstream-compatible wire shape (contract/memory-recall/__init__.pyi)."""
        meta: dict[str, Any] = {
            "create_time": self.created_at,
            "importance": self.importance,
        }
        meta.update(self.metadata)
        return {
            "id": self.memory_id,
            "text": self.text,
            "metadata": meta,
            "score": self.score,
        }


@dataclass(frozen=True, slots=True)
class MemoryDetail:
    memory_id: int
    text: str
    space_id: str | None
    status: str
    importance: float | None = None
    created_at: float | None = None
    updated_at: float | None = None
    valid_from: float | None = None
    valid_to: float | None = None
    tx_from: float | None = None
    tx_to: float | None = None
    superseded_by: int | None = None
    superseded_at: float | None = None
    origin: str | None = None
    source_agent: str | None = None
    confidence: float | None = None
    doc_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    atoms: tuple[dict[str, Any], ...] = ()
    source: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryPage:
    items: tuple[MemoryHit, ...]
    next_cursor: str | None = None
    total: int | None = None


@dataclass(frozen=True, slots=True)
class SearchSpec:
    """Structured request for SearchPort.search()."""

    query: str
    k: int = 5
    space_ids: tuple[str, ...] | None = None
    routes: tuple[RouteName, ...] = ("hybrid",)
    fusion_mode: str | None = None  # None -> config default (score)
    min_similarity: float | None = None
    time_range: TimeRange | None = None
    exclude_ids: tuple[int, ...] = ()
    include_superseded: bool = False
    # Persona filter (independent-review fix): threaded to the BM25, vector
    # and graph routes; None means no persona filtering.
    persona_id: str | None = None
    include_atoms: bool = False
    track_access: bool = False
    budget_tokens: int | None = None
    diagnostics: bool = False
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResult:
    """Result of SearchPort.search() / RecallPort.recall() / RecallPort.recent()."""

    hits: tuple[MemoryHit, ...]
    route_stats: dict[str, int] = field(
        default_factory=dict
    )  # {"bm25": n, "vector": n, "graph": n, "hybrid": n}
    degraded: bool = False
    vector_status: str = "disabled"  # enabled | disabled | error
    next_cursor: str | None = None
    trace_id: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MemoryStats:
    documents_total: int = 0
    documents_active: int = 0
    documents_archived: int = 0
    documents_superseded: int = 0
    atoms_total: int = 0
    graph_nodes: int = 0
    graph_entries: int = 0
    vector_enabled: bool = False
    vector_generation: int | None = None
    vector_count: int = 0


# --------------------------------------------------------------------------
# Write side
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class MemoryWrite:
    """Input of WritePort.write().  Mirrors upstream add_memory() arguments."""

    text: str
    space_id: str
    topics: tuple[str, ...] = ()
    key_facts: tuple[str, ...] = ()
    importance: float | None = None
    sentiment: str | None = None
    visibility: str = "private"  # private | shared
    session_id: str | None = None
    persona_id: str | None = None
    source: dict[str, Any] | None = None
    valid_from: float | None = None
    valid_to: float | None = None
    observed_at: float | None = None
    confidence: float | None = None
    origin: Origin = "agent"
    dedup: bool = True
    index_vector: bool = True
    atoms: tuple[dict[str, Any], ...] = ()
    graph: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MemoryPatch:
    """Partial update for WritePort.update(); None means "leave unchanged"."""

    text: str | None = None
    topics: tuple[str, ...] | None = None
    key_facts: tuple[str, ...] | None = None
    importance: float | None = None
    status: MemoryStatus | None = None
    valid_from: float | None = None
    valid_to: float | None = None
    confidence: float | None = None
    metadata: dict[str, Any] | None = None
    reindex: bool = True


@dataclass(frozen=True, slots=True)
class WriteResult:
    memory_id: int
    doc_id: str
    action: WriteAction
    merged_into: int | None = None
    superseded_ids: tuple[int, ...] = ()
    vector_indexed: bool = False
    atoms_written: int = 0
    # Count of graph entries written (the store returns entry ids; the
    # writer reports len(ids), never the list itself).
    graph_entries: int = 0
    # True when graph extraction failed and the document was written
    # without graph artifacts (degradation marker, see engine/write.py).
    graph_degraded: bool = False
    idempotent_replay: bool = False


# --------------------------------------------------------------------------
# Vector index
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class VectorHit:
    memory_id: int
    score: float  # similarity in [0, 1] (upstream: 1 - L2^2 / 2 on unit vectors)
    distance: float | None = None


@dataclass(frozen=True, slots=True)
class IndexMetadata:
    """Generation metadata frozen by ADR-017."""

    embedding_model: str
    dimension: int
    version: str
    fingerprint: str
    generation: int
    created_at: float
    vector_updated_at: float | None = None
    state: str = "building"  # building | active | retired | failed
    count: int = 0


@dataclass(frozen=True, slots=True)
class RebuildCheckpoint:
    generation: int
    embedding_model: str
    dimension: int
    fingerprint: str
    last_memory_id: int
    processed: int
    total: int
    updated_at: float


@dataclass(frozen=True, slots=True)
class RebuildReport:
    generation: int
    index_version: str
    dimension: int
    embedding_model: str
    processed: int
    failed: int = 0
    skipped: int = 0
    completed: bool = True
    resumed_from: RebuildCheckpoint | None = None
    duration_ms: float = 0.0
    error: str | None = None


@dataclass(frozen=True, slots=True)
class VectorIndexStats:
    enabled: bool
    dimension: int
    count: int
    generation: int | None = None
    metadata: IndexMetadata | None = None
    index_type: str | None = None
    persisted: bool = False


# --------------------------------------------------------------------------
# Dialogue ingestion
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class DialogueMessage:
    role: str  # user | assistant | system
    content: str
    sender_id: str | None = None
    sender_name: str | None = None
    timestamp: float | None = None
    message_id: str | None = None  # platform message id, used for idempotency
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionRef:
    session_id: str  # upstream unified_msg_origin string, preserved verbatim
    platform: str = ""
    space_id: str = ""


@dataclass(frozen=True, slots=True)
class SessionInfo:
    session_id: str
    platform: str
    space_id: str
    message_count: int = 0
    created_at: float | None = None
    last_activity_at: float | None = None
    summary_cursor: int | None = None


@dataclass(frozen=True, slots=True)
class StoredMessage:
    id: int
    session_id: str
    role: str
    content: str
    sender_id: str | None = None
    sender_name: str | None = None
    timestamp: float | None = None
    message_index: int | None = None
    message_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IngestResult:
    session_id: str
    space_id: str
    appended: int
    skipped_duplicates: int = 0
    message_ids: tuple[int, ...] = ()
    total_messages: int = 0
    reflection_task_id: str | None = None
    reflection_enqueued: bool = False


# --------------------------------------------------------------------------
# Reflection queue
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ReflectionTaskDraft:
    session_id: str
    space_id: str
    window_start_index: int
    window_end_index: int
    window_end_message_id: int
    payload: dict[str, Any] = field(default_factory=dict)
    priority: int = 0
    max_attempts: int = 3


@dataclass(frozen=True, slots=True)
class ReflectionTask:
    task_id: str
    session_id: str
    space_id: str
    window_start_index: int
    window_end_index: int
    window_end_message_id: int
    state: TaskState
    idempotency_key: str  # f"{session_id}:{window_end_message_id}"
    attempts: int = 0
    max_attempts: int = 3
    lease_owner: str | None = None
    lease_expires_at: float | None = None
    not_before: float | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    last_error: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ReflectionResult:
    task_id: str
    memories_written: tuple[int, ...] = ()
    superseded_ids: tuple[int, ...] = ()
    tokens_used: int = 0
    duration_ms: float = 0.0
    skipped: bool = False
    notes: str | None = None


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    task_id: str
    created: bool
    state: TaskState


@dataclass(frozen=True, slots=True)
class QueueStats:
    pending: int = 0
    claimed: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0
    dead: int = 0
    oldest_pending_age_s: float | None = None
