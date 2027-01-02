"""WritePort - authoritative memory writes (FROZEN, M1).

Shared by MCP `save_memory`, HTTP `POST /memories` and reflection write-back.

Error semantics
---------------
* InvalidRequestError        - empty text, space missing, importance outside
                               [0, 1], unknown status, invalid temporal range
                               (valid_to < valid_from), bad patch.
* PermissionDeniedError      - `atom.space_id` (or the target memory's space)
                               lacks a write grant.
* NotFoundError              - update/supersede target does not exist or is not visible.
* ConflictError              - update on a superseded/deleted row without `reindex`.
* IdempotencyConflictError   - same idempotency_key, different payload.
* CapabilityUnavailableError - never raised for a disabled vector index: the
                               write succeeds with vector_indexed=False.
* TransientError / ClosedError as usual.

Transaction boundary
--------------------
`write()` is ONE atomic SQLite transaction: documents row + FTS row + atoms +
graph entries + source record + idempotency record either all commit or all
roll back.  Vector-index updates happen after commit (FAISS is a derived
index): if the vector step fails the row stays written with vector_indexed=False
and is picked up by the next rebuild/reconcile pass.  Passing `tx` joins the
caller's transaction instead; in that case the vector step is skipped and the
caller must re-index afterwards.

Async: coroutine; writes are serialised on the single writer connection.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from .context import RequestContext, TxHandle
from .types import MemoryPatch, MemoryWrite, WriteResult


@runtime_checkable
class WritePort(Protocol):
    async def write(
        self,
        ctx: RequestContext,
        atom: MemoryWrite,
        *,
        idempotency_key: str | None = None,
        tx: TxHandle | None = None,
    ) -> WriteResult:
        """Create (or deduplicate/merge) one memory.

        * `idempotency_key` (also accepted on ctx) is stored with the request
          fingerprint; a replay returns the original WriteResult with
          idempotent_replay=True; a different payload raises IdempotencyConflictError.
        * Dedup keeps the upstream rule: with `atom.dedup=True` compare against
          recent memories in the same space, threshold 0.92 -> action="merged"
          or "duplicate".
        * Dual temporal invariant: tx_from = now; valid_from defaults to
          observed_at/now; tx_to/valid_to stay NULL on creation.
        * `atom.origin` and `source_agent` are set from ctx.identity, never
          from client supplied values.
        """
        ...

    async def update(
        self,
        ctx: RequestContext,
        memory_id: int,
        patch: MemoryPatch,
        *,
        tx: TxHandle | None = None,
    ) -> WriteResult:
        """Partial update; re-embeds and rebuilds FTS/vector rows when text changes."""
        ...

    async def supersede(
        self,
        ctx: RequestContext,
        old_memory_id: int,
        *,
        by_memory_id: int,
        reason: str | None = None,
        tx: TxHandle | None = None,
    ) -> None:
        """Mark `old` replaced by `by`: superseded_by/superseded_at set,
        tx_to = superseded_at = now, status = "superseded", valid_to capped to
        now when unset.  Old row is kept (never deleted).  Idempotent.
        Both memories must be writable by ctx.
        """
        ...

    async def archive(
        self,
        ctx: RequestContext,
        memory_ids: Sequence[int],
        *,
        reason: str | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Soft archive (status="archived", restorable).  Returns rows changed."""
        ...

    async def forget(
        self,
        ctx: RequestContext,
        memory_ids: Sequence[int],
        *,
        reason: str | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Soft delete (status="deleted", removed from FTS and vector index).
        Physical purge is a lifecycle task, not part of this call.
        """
        ...
