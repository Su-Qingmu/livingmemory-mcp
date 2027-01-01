"""SearchPort - low level retrieval, detail read and statistics (FROZEN, M1).

Error semantics
---------------
* InvalidRequestError      - bad spec (empty query when a query route is used,
                             k outside 1..100, unknown route name, bad cursor).
* PermissionDeniedError    - requested space not readable.
* NotFoundError            - `get()` target missing OR not visible to ctx
                             (existence of other agents' memories is never disclosed).
* TransientError / ClosedError as usual.

Transaction boundary: read-only; `spec.track_access=True` follows the same
"separate short write after read" rule as RecallPort.

Async convention: coroutine; concurrency safe; no blocking I/O on the event
loop (implementations offload SQLite/FAISS work with asyncio.to_thread when it
can exceed ~10 ms).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from .context import RequestContext
from .types import MemoryDetail, MemoryPage, MemoryStats, SearchResult, SearchSpec


@runtime_checkable
class SearchPort(Protocol):
    async def search(self, ctx: RequestContext, spec: SearchSpec) -> SearchResult:
        """Run the configured retrieval stack (BM25 / vector / graph / hybrid / recent).

        * `spec.routes` selects which routes participate; "hybrid" is the
          production default and MUST keep the upstream fusion parameters
          (score fusion 0.5*bm25 + 0.5*vector + 0.25*consensus or RRF k=60).
        * `spec.fusion_mode` None -> config default; "score" | "rrf".
        * Result hits are filtered to documents visible to `ctx` and, unless
          include_superseded=True, to active non-superseded rows.
        * `route_stats` reports per-route candidate counts for the four routes
          (keys "bm25", "vector", "graph", "hybrid") for Recall@5 accounting.
        """
        ...

    async def get(
        self,
        ctx: RequestContext,
        memory_id: int,
        *,
        include_source: bool = False,
        include_atoms: bool = False,
    ) -> MemoryDetail:
        """Read one memory.  Raises NotFoundError when missing or not visible."""
        ...

    async def list(
        self,
        ctx: RequestContext,
        *,
        space_ids: Sequence[str] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        statuses: Sequence[str] = ("active",),
    ) -> MemoryPage:
        """Cursor-paginated listing, newest first; limit 1..100."""
        ...

    async def stats(
        self,
        ctx: RequestContext | None = None,
        *,
        space_ids: Sequence[str] | None = None,
    ) -> MemoryStats:
        """Counts for health/diagnostics, scoped by grant (A9).

        ``ctx=None`` is the trusted local admin path and counts the whole
        store.  With a ctx, every count (documents / atoms / graph /
        vectors) is restricted to the spaces the caller may read;
        ``space_ids`` narrows further and each id must be readable
        (PermissionDeniedError otherwise).  A caller with no readable
        space gets zeroes, never global counts.
        """
        ...
