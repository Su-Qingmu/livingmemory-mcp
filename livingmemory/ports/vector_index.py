"""VectorIndex - FAISS-backed vector index with generation management
(FROZEN, M1).

Owns the embedding provider binding: callers pass text (search_by_text) or
vectors (search_by_vector) and never touch faiss directly (ADR-004/ADR-014).
`enabled` is False when faiss is unavailable or no embedding provider is
configured (ADR-016); the service then runs BM25-only.

Error semantics
---------------
* CapabilityUnavailableError - add/search/rebuild while enabled is False, or
                               the configured provider returns no vectors.
* InvalidRequestError        - vector length != dimension, k outside 1..100.
* DataIntegrityError         - persisted index metadata/fingerprint mismatch.
* TransientError             - provider timeout / IO failure (retryable).
* ClosedError                - lifecycle violation.

Transaction boundary
--------------------
FAISS is a derived index outside SQLite.  `add`/`remove` update the in-memory
index and persist it atomically (temp file + os.replace) *after* the caller's
SQLite commit; generation metadata in SQLite is written through the shared
`tx` when supplied.  A failed vector update never rolls back a committed
document - it is reconciled by the next rebuild/repair pass.

Generation lifecycle (ADR-017)
------------------------------
1. `rebuild()` creates a NEW generation with state="building", writes metadata
   (embedding_model / dimension / version / fingerprint / created_at) and
   checkpoints after every batch (last_memory_id, processed, total).
2. Interruption -> the building generation and its checkpoint survive; calling
   rebuild() again with the same fingerprint and resume=True continues from
   last_memory_id.  A different fingerprint starts a fresh generation.
3. On completion the generation becomes "active" atomically (single UPDATE in a
   transaction) and the previous one becomes "retired"; retired generations are
   kept until cleanup_generations(keep=1).

Fingerprint = sha256(f"{embedding_model}:{dimension}:{index_version}").hexdigest()[:16]
with index_version = "flat-idmap-v1" unless an ADR changes the index type.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from typing import (
    Protocol,
    runtime_checkable,
)

from .context import TxHandle
from .types import (
    IndexMetadata,
    RebuildCheckpoint,
    RebuildReport,
    VectorHit,
    VectorIndexStats,
)

EmbedTexts = Callable[[Sequence[str]], Awaitable[Sequence[Sequence[float]]]]


@runtime_checkable
class VectorIndex(Protocol):
    async def initialize(self) -> None:
        """Load or create the active index; resolve the embedding provider.

        Never raises when faiss/provider is missing: sets enabled=False instead.
        Idempotent.
        """
        ...

    async def close(self) -> None:
        """Flush the index to disk and release resources.  Idempotent."""
        ...

    @property
    def enabled(self) -> bool:
        """False = BM25-only mode (no faiss, no provider, or dimension unknown)."""
        ...

    @property
    def dimension(self) -> int:
        """Embedding dimension; 0 when unknown/disabled."""
        ...

    async def metadata(self) -> IndexMetadata | None:
        """Active generation metadata, or None when disabled/before first build."""
        ...

    # -- mutations ---------------------------------------------------------
    async def add(
        self,
        memory_ids: Sequence[int],
        vectors: Sequence[Sequence[float]],
        *,
        tx: TxHandle | None = None,
    ) -> None:
        """Add/replace vectors for memory ids (ids are FAISS ids = documents rowid)."""
        ...

    async def remove(
        self, memory_ids: Sequence[int], *, tx: TxHandle | None = None
    ) -> None:
        """Remove ids from the index; unknown ids are ignored (idempotent)."""
        ...

    async def add_texts(
        self,
        memory_ids: Sequence[int],
        texts: Sequence[str],
        *,
        embed: EmbedTexts | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Embed and add; `embed=None` uses the configured provider.
        Returns the number of vectors added (0 in BM25-only mode)."""
        ...

    # -- reads -------------------------------------------------------------
    async def search_by_vector(
        self,
        query_vector: Sequence[float],
        *,
        k: int = 5,
        allowed_ids: set[int] | None = None,
    ) -> list[VectorHit]:
        """Top-k nearest by similarity.  `allowed_ids` = scope/visibility filter
        (upstream used a FAISS IDSelector, batching <=8192 ids and widening when
        the candidate set is truncated)."""
        ...

    async def search_by_text(
        self,
        text: str,
        *,
        k: int = 5,
        allowed_ids: set[int] | None = None,
    ) -> list[VectorHit]:
        """Embed `text` (query prefix rules from config) and search."""
        ...

    # -- rebuild -----------------------------------------------------------
    async def rebuild(
        self,
        source: Iterable[tuple[int, str]] | AsyncIterator[tuple[int, str]],
        *,
        embed: EmbedTexts | None = None,
        batch_size: int = 64,
        resume: bool = True,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> RebuildReport:
        """Build a new generation from (memory_id, text) pairs; see lifecycle above."""
        ...

    async def checkpoint(self) -> RebuildCheckpoint | None:
        """Current resumable checkpoint, or None when nothing is in flight."""
        ...

    async def activate_generation(self, generation: int) -> None:
        """Atomically promote a building generation to active (retire the old)."""
        ...

    async def cleanup_generations(self, keep: int = 1) -> int:
        """Delete retired generation artefacts, keeping the newest `keep` generations."""
        ...

    async def stats(
        self, *, allowed_ids: set[int] | None = None
    ) -> VectorIndexStats:
        """Index statistics.  ``allowed_ids`` restricts ``count`` to
        vectors whose memory id is in the set (grant-scoped stats, A9);
        None counts the whole index."""
        ...

    async def reconcile(
        self,
        expected_ids: set[int],
        *,
        remove_orphans: bool = True,
    ) -> dict[str, int]:
        """Compare the index against the authoritative document ids.

        Returns {"missing": n, "orphan": n, "repaired": n}.  Orphans (index
        entries without a document) are removed when remove_orphans=True;
        missing vectors are only reported (the caller re-embeds).
        """
        ...
