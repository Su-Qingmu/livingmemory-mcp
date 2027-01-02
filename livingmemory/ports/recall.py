"""RecallPort - scope-filtered recall entry point (FROZEN, M1).

Used by the MCP `search_memory` tool and HTTP `POST /recall`.  It is the
high-level read path; SearchPort is the lower-level, more expressive one.

Error semantics
---------------
* InvalidRequestError      - empty/blank query, k outside 1..20, malformed cursor.
* PermissionDeniedError    - a requested space is not readable, or the caller
                             has no readable space at all.
* TransientError           - retryable storage failure.
* ClosedError              - port not initialised or already closed.

Degradation: when the vector index is disabled the call MUST still succeed on
BM25 + graph and report SearchResult(vector_status="disabled", degraded=True).
It never raises CapabilityUnavailableError for a disabled vector index.

Transaction boundary: read-only.  When track_access=True the access-counter
update is a separate short write transaction after the results were computed;
its failure MUST NOT fail the recall (log and continue).

Async convention: coroutine; concurrency safe; cancellation must not leave a
transaction open; the port never swallows asyncio.CancelledError.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from .context import RequestContext
from .types import SearchResult


@runtime_checkable
class RecallPort(Protocol):
    async def recall(
        self,
        ctx: RequestContext,
        query: str,
        *,
        k: int = 5,
        space_ids: Sequence[str] | None = None,
        cursor: str | None = None,
        budget_tokens: int | None = None,
        track_access: bool = True,
    ) -> SearchResult:
        """Rank memories relevant to `query`.

        * `k` is clamped/validated to 1..20 (public contract); k outside -> InvalidRequestError.
        * `space_ids=None` = every space readable by `ctx.identity`.
        * Only active, non-superseded, visible documents are returned.
        * `budget_tokens` optionally truncates the hit list to fit a token budget
          (never returns a partial memory text; drops whole hits).
        * `cursor` is an opaque continuation token from a previous SearchResult.
        """
        ...

    async def recent(
        self,
        ctx: RequestContext,
        *,
        limit: int = 10,
        space_ids: Sequence[str] | None = None,
        track_access: bool = False,
    ) -> SearchResult:
        """Newest-first chronological read (limit 1..20, scores are None)."""
        ...
