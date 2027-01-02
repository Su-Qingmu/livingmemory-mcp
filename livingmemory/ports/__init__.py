"""The eight frozen ports of the LivingMemory standalone service (M1 freeze).

Import surface (stable, frozen)::

    from livingmemory.ports import (
        RecallPort, SearchPort, WritePort, DocumentStore, VectorIndex,
        DialogueIngestionPort, ReflectionQueue, AgentIdentityResolver,
        RequestContext, AgentIdentity, SpaceGrant, TxHandle,
        MemoryDoc, MemoryHit, MemoryWrite, WriteResult, SearchSpec, SearchResult,
        Vec... # see types.py for the full DTO list
    )

Freeze rules (ADR-022):
* Only the lead architect edits this package.
* Workers implement against it; they must not change signatures, DTO fields or
  error classes.  Needed changes go through an ADR revision first.
* `python -m livingmemory.ports.selftest` checks structural invariants.
"""

from __future__ import annotations

from .context import (
    AgentIdentity,
    RequestContext,
    SpaceGrant,
    TxHandle,
    ensure_space_grants,
)
from .dialogue import DialogueIngestionPort
from .document_store import DocumentStore
from .errors import (
    AuthenticationError,
    CapabilityUnavailableError,
    ClosedError,
    ConflictError,
    DataIntegrityError,
    IdempotencyConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    PortError,
    RateLimitedError,
    TransactionBoundaryError,
    TransientError,
)
from .identity import AgentIdentityResolver
from .recall import RecallPort
from .reflection_queue import ReflectionQueue
from .search import SearchPort
from .types import (
    DialogueMessage,
    DocumentQuery,
    EnqueueResult,
    FtsHit,
    FtsRebuildReport,
    IndexMetadata,
    IngestResult,
    MemoryDetail,
    MemoryDoc,
    MemoryHit,
    MemoryPage,
    MemoryPatch,
    MemoryStats,
    MemoryWrite,
    QueueStats,
    RebuildCheckpoint,
    RebuildReport,
    ReflectionResult,
    ReflectionTask,
    ReflectionTaskDraft,
    SchemaMigrationReport,
    SearchResult,
    SearchSpec,
    SessionInfo,
    SessionRef,
    StorageHealth,
    StoredMessage,
    TimeRange,
    VectorHit,
    VectorIndexStats,
    WriteResult,
)
from .vector_index import VectorIndex
from .write import WritePort

PORTS = (
    RecallPort,
    SearchPort,
    WritePort,
    DocumentStore,
    VectorIndex,
    DialogueIngestionPort,
    ReflectionQueue,
    AgentIdentityResolver,
)

__all__ = [
    # ports
    "RecallPort",
    "SearchPort",
    "WritePort",
    "DocumentStore",
    "VectorIndex",
    "DialogueIngestionPort",
    "ReflectionQueue",
    "AgentIdentityResolver",
    "PORTS",
    # context
    "RequestContext",
    "AgentIdentity",
    "SpaceGrant",
    "TxHandle",
    "ensure_space_grants",
    # errors
    "PortError",
    "InvalidRequestError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "IdempotencyConflictError",
    "RateLimitedError",
    "CapabilityUnavailableError",
    "TransientError",
    "ClosedError",
    "TransactionBoundaryError",
    "DataIntegrityError",
    # dto
    "TimeRange",
    "MemoryDoc",
    "DocumentQuery",
    "FtsHit",
    "SchemaMigrationReport",
    "FtsRebuildReport",
    "StorageHealth",
    "MemoryHit",
    "MemoryDetail",
    "MemoryPage",
    "SearchSpec",
    "SearchResult",
    "MemoryStats",
    "MemoryWrite",
    "MemoryPatch",
    "WriteResult",
    "VectorHit",
    "IndexMetadata",
    "RebuildCheckpoint",
    "RebuildReport",
    "VectorIndexStats",
    "DialogueMessage",
    "SessionRef",
    "SessionInfo",
    "StoredMessage",
    "IngestResult",
    "ReflectionTaskDraft",
    "ReflectionTask",
    "ReflectionResult",
    "EnqueueResult",
    "QueueStats",
]
