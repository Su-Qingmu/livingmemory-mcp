"""ReflectionQueue - persistent SQLite task queue for reflection workers
(FROZEN, M1).

Internal service port: not reachable from client requests.  There is therefore
no RequestContext parameter; the queue is driven by the worker loop and the
dialogue ingestion port.

State machine
-------------
pending --claim--> claimed --(worker starts)--> running --> done
                   |                             +--> failed --(retry_after)--> pending (attempts < max_attempts)
                   |                             +--> dead   (attempts >= max_attempts or permanent=True)
lease expiry (crash) --> requeue_expired() --> pending (attempts unchanged, lease cleared)

Error semantics
---------------
* InvalidRequestError - bad lease_seconds (<=0), unknown state transition.
* NotFoundError       - task id unknown.
* ConflictError       - complete/fail/heartbeat called by a worker that no
                        longer owns a live lease (lease lost) - the caller MUST
                        treat the task as requeued elsewhere.
* TransientError / ClosedError as usual.

Transaction boundary
--------------------
Every method is a single atomic transaction on the SQLite writer connection.
`claim()` is atomic across workers (BEGIN IMMEDIATE + UPDATE ... RETURNING or
equivalent): two workers can never claim the same task.  `complete()` is
idempotent per (task_id, worker_id): a duplicate completion is a no-op.

Idempotency key: f"{session_id}:{window_end_message_id}".  enqueue() with an
existing key returns the existing task (created=False) and never duplicates.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .types import (
    EnqueueResult,
    QueueStats,
    ReflectionResult,
    ReflectionTask,
    ReflectionTaskDraft,
)


@runtime_checkable
class ReflectionQueue(Protocol):
    async def enqueue(self, draft: ReflectionTaskDraft) -> EnqueueResult:
        """Idempotent by (session_id, window_end_message_id)."""
        ...

    async def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        limit: int = 1,
    ) -> tuple[ReflectionTask, ...]:
        """Atomically lease up to `limit` due pending tasks (not_before <= now)."""
        ...

    async def heartbeat(
        self, task_id: str, worker_id: str, *, lease_seconds: int = 60
    ) -> bool:
        """Extend the lease; False when the lease was already lost."""
        ...

    async def complete(
        self, task_id: str, worker_id: str, result: ReflectionResult
    ) -> None:
        """Mark done and persist the result summary (idempotent)."""
        ...

    async def fail(
        self,
        task_id: str,
        worker_id: str,
        error: str,
        *,
        retry_after: float = 0.0,
        permanent: bool = False,
    ) -> None:
        """Record a failure: attempts += 1, then back to pending (with
        not_before = now + retry_after) or dead when attempts >= max_attempts
        or permanent=True.  `error` must be sanitised (no secrets/content)."""
        ...

    async def requeue_expired(self, *, now: float | None = None) -> int:
        """Crash recovery: tasks whose lease expired go back to pending."""
        ...

    async def get(self, task_id: str) -> ReflectionTask | None: ...

    async def stats(self) -> QueueStats: ...
