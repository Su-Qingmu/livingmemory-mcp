"""DialogueIngestionPort - append dialogue turns and enqueue reflection
(FROZEN, M1).

The service has no chat pipeline; clients push completed turns.  This port is
the only public write path for conversation history and the only producer that
may enqueue reflection tasks on behalf of a request.

Error semantics
---------------
* InvalidRequestError   - empty message list, unknown role, content above the
                          configured size limit, session id mismatch.
* PermissionDeniedError - ctx has no write grant for `session.space_id`.
* NotFoundError         - get_session/get_messages for an unknown session.
* ConflictError         - idempotency_key reused with a different payload.
* TransientError / ClosedError as usual.

Transaction boundary
--------------------
`append()` is ONE atomic transaction: session upsert + all new messages +
session counters (message_count, last_activity_at, summary cursor untouched) +
optional reflection_tasks row (unique by (session_id, window_end_message_id)).
Replay safety: messages carrying a platform `message_id` are deduplicated by
(session_id, message_id); repeating the same batch appends 0 rows and returns
skipped_duplicates=n, reflection_enqueued=False.

Async: coroutine; safe for concurrent calls on different sessions; calls on the
same session are serialised by the single writer connection.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from .context import RequestContext
from .types import DialogueMessage, IngestResult, SessionInfo, SessionRef, StoredMessage


@runtime_checkable
class DialogueIngestionPort(Protocol):
    async def append(
        self,
        ctx: RequestContext,
        session: SessionRef,
        messages: Sequence[DialogueMessage],
        *,
        idempotency_key: str | None = None,
        enqueue_reflection: bool = True,
    ) -> IngestResult:
        """Append turns to a session (creating it on first use).

        * `enqueue_reflection=True` evaluates the upstream trigger rules
          (rounds=10 / idle=180 min window) and, when due, inserts a
          ReflectionTask with idempotency key f"{session_id}:{window_end_message_id}"
          in the same transaction.
        * Returns appended / skipped counts and the enqueued task id.
        """
        ...

    async def ensure_session(
        self, ctx: RequestContext, session: SessionRef
    ) -> SessionInfo:
        """Create the session if missing (idempotent) and return its info."""
        ...

    async def get_session(self, ctx: RequestContext, session_id: str) -> SessionInfo:
        """NotFoundError when unknown or not visible to ctx."""
        ...

    async def get_messages(
        self,
        ctx: RequestContext,
        session_id: str,
        *,
        after_index: int | None = None,
        limit: int = 50,
    ) -> tuple[StoredMessage, ...]:
        """Chronological read (ascending message_index), limit 1..500."""
        ...
