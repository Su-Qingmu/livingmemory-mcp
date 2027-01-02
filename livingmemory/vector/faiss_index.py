"""FaissVectorIndex - frozen VectorIndex port implementation (W1-vector).

Index type: IndexIDMap2(IndexFlatL2), index_version "flat-idmap-v1" (ADR-014).
FAISS ids equal documents.id.  Unit-vector L2 semantics, similarity =
1 - L2^2 / 2 exactly as upstream core/retrieval/vector_search.py.

Dimension-mismatch policy (documented choice, ports-contract S2/S4):

* caller-supplied vectors with the wrong shape/dimension (add,
  search_by_vector) -> InvalidRequestError (HTTP 400, malformed request);
* embedding provider output with wrong count/dimension or non-finite values
  -> DataIntegrityError (the embedding space itself is broken);
* persisted index file / generation metadata fingerprint or dimension
  mismatch at load -> DataIntegrityError.

Transaction boundary (ports-contract S5 + A10): FAISS sits outside SQLite.
Every confirmed mutation is first appended to a write-ahead journal
(``journal.py``) and fsync-ed, so a crash never loses a write that
returned success; the full index file is rewritten only at throttled
checkpoints (op count / journal bytes / age, and on close) via
same-directory temp file + fsync + os.replace + directory fsync, after
which the journal is truncated.  On startup the journal is replayed over
the checkpointed index.  Generation metadata is written through the
DocumentStore port and the caller's tx handle is forwarded.  A failed vector
update never rolls back a committed document - reconcile repairs afterwards.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from typing import Any

from livingmemory.ports.context import TxHandle
from livingmemory.ports.errors import (
    CapabilityUnavailableError,
    ClosedError,
    ConflictError,
    DataIntegrityError,
    InvalidRequestError,
    TransientError,
)
from livingmemory.ports.types import (
    IndexMetadata,
    RebuildCheckpoint,
    RebuildReport,
    VectorHit,
    VectorIndexStats,
)

from .checkpoint import RebuildCheckpointFile, RebuildCursor, cursor_to_dto
from .generations import GenerationManager, compute_fingerprint, sanitize_error
from .journal import OP_ADD, OP_REMOVE, VectorJournal, _fsync_dir

try:
    import faiss as _faiss
except Exception:  # pragma: no cover - exercised only without faiss-cpu
    _faiss = None

try:
    import numpy as _np
except Exception:  # pragma: no cover - exercised only without numpy
    _np = None

K_MIN = 1
K_MAX = 100
#: Upstream vector_search.py uses one IDSelectorBatch for at most 8192 ids and
#: falls back to widened re-search above that.
SELECTOR_BATCH_LIMIT = 8192
DEFAULT_BATCH_SIZE = 64
#: Checkpoint throttling (A10): rewrite the full index file at most once
#: per this many journaled mutations / journal bytes / seconds of pending
#: journal age.  Durability does not depend on these: every mutation is
#: journal-fsync-ed before it returns.
DEFAULT_JOURNAL_MAX_OPS = 64
DEFAULT_JOURNAL_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_JOURNAL_MAX_AGE_SECONDS = 5.0
_INDEX_TYPE = "IndexIDMap2(IndexFlatL2)"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _write_index_atomic(index: Any, path: str) -> None:
    """Write the index to a same-directory temp file, fsync, os.replace,
    then fsync the directory so the rename itself is durable (A10)."""
    dirname = os.path.dirname(path) or "."
    os.makedirs(dirname, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".lm_faiss_", suffix=".index.tmp", dir=dirname
    )
    os.close(fd)
    try:
        _faiss.write_index(index, tmp_path)
        with open(tmp_path, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(dirname)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _read_index(path: str) -> Any:
    return _faiss.read_index(path)


def _check_pair(pair: Any) -> tuple[int, str]:
    if not isinstance(pair, (tuple, list)) or len(pair) != 2:
        raise InvalidRequestError(
            "rebuild source items must be (memory_id, text) pairs"
        )
    memory_id, text = pair
    if not _is_int(memory_id) or memory_id <= 0:
        raise InvalidRequestError("memory ids must be positive integers")
    if not isinstance(text, str):
        raise InvalidRequestError("rebuild source texts must be strings")
    return int(memory_id), text


class FaissVectorIndex:
    """VectorIndex port backed by a FAISS IndexIDMap2(IndexFlatL2)."""

    def __init__(
        self,
        data_dir: str,
        store: Any,
        *,
        provider: Any = None,
        index_version: str = "flat-idmap-v1",
        journal_max_ops: int = DEFAULT_JOURNAL_MAX_OPS,
        journal_max_bytes: int = DEFAULT_JOURNAL_MAX_BYTES,
        journal_max_age_seconds: float = DEFAULT_JOURNAL_MAX_AGE_SECONDS,
    ) -> None:
        self._data_dir = str(data_dir)
        self._store = store
        self._provider = provider
        self._index_version = str(index_version)
        self._index_dir = os.path.join(self._data_dir, "faiss")
        self._generations = GenerationManager(store, self._index_dir)
        self._checkpoints = RebuildCheckpointFile(self._index_dir)
        self._journal = VectorJournal(
            os.path.join(self._index_dir, "faiss-journal.bin")
        )
        self._journal_max_ops = max(1, int(journal_max_ops))
        self._journal_max_bytes = max(1, int(journal_max_bytes))
        self._journal_max_age = max(0.0, float(journal_max_age_seconds))
        self._pending_ops = 0
        self._pending_since: float | None = None
        self._checkpoint_handle: Any = None
        self._checkpoint_task: Any = None
        self._lock = asyncio.Lock()
        self._enabled = False
        self._dimension = 0
        self._index: Any = None
        self._active_generation: int | None = None
        self._initialized = False
        self._closed = False

    # -- lifecycle ------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        """False = BM25-only mode (no faiss, no provider, dimension unknown)."""
        return self._enabled

    @property
    def dimension(self) -> int:
        return self._dimension

    async def initialize(self) -> None:
        """Load/create the active generation; resolve the provider. Idempotent."""
        if self._closed:
            raise ClosedError("VectorIndex was closed; cannot initialize")
        if self._initialized:
            return
        self._initialized = True
        if _faiss is None or _np is None or self._provider is None:
            return  # enabled stays False -> BM25-only (ADR-016)
        try:
            dimension = int(self._provider.get_dim())
        except (TypeError, ValueError) as exc:
            raise DataIntegrityError("provider dimension is not an integer") from exc
        if dimension <= 0:
            return
        self._dimension = dimension
        try:
            os.makedirs(self._index_dir, exist_ok=True)
        except OSError as exc:
            raise TransientError("cannot create index directory") from exc
        active = await self._generations.get(None)
        if active is not None:
            expected_fp = compute_fingerprint(
                self._provider.model, dimension, self._index_version
            )
            if (
                active.fingerprint != expected_fp
                or active.version != self._index_version
            ):
                raise DataIntegrityError(
                    "active generation fingerprint mismatch: persisted index belongs to a different embedding space"
                )
            path = self._generations.final_path(active.generation)
            if os.path.exists(path):
                index = await asyncio.to_thread(_read_index, path)
                if int(getattr(index, "d", -1)) != dimension:
                    raise DataIntegrityError(
                        "persisted index dimension does not match provider dimension"
                    )
                self._index = index
                self._active_generation = int(active.generation)
        self._enabled = True
        await self._replay_journal()

    async def close(self) -> None:
        """Checkpoint (shutdown flush) and release resources.  Idempotent.

        Even if the checkpoint fails, confirmed writes survive in the
        journal and are replayed on the next initialize().
        """
        if self._closed:
            return
        self._closed = True
        self._cancel_checkpoint_timer()
        try:
            async with self._lock:
                await self._checkpoint_locked()
        except Exception:  # noqa: BLE001 - journal still holds the writes
            pass
        self._index = None
        self._enabled = False

    async def flush(self) -> None:
        """Force a checkpoint now: full index file + journal truncation."""
        self._ensure_open()
        async with self._lock:
            await self._checkpoint_locked()

    async def _checkpoint_locked(self) -> None:
        """Rewrite the full index file and truncate the journal.

        Caller must hold ``self._lock`` (mutations are journaled under the
        same lock, so no confirmed write can slip between the index
        snapshot and the journal truncation).
        """
        self._cancel_checkpoint_timer()
        if self._index is not None and self._active_generation is not None:
            path = self._generations.final_path(self._active_generation)
            await asyncio.to_thread(_write_index_atomic, self._index, path)
            await asyncio.to_thread(self._journal.clear)
        self._pending_ops = 0
        self._pending_since = None

    def _cancel_checkpoint_timer(self) -> None:
        if self._checkpoint_handle is not None:
            self._checkpoint_handle.cancel()
            self._checkpoint_handle = None

    def _note_journaled(self, journal_size: int) -> bool:
        """Account one journaled mutation; True = checkpoint due now."""
        self._pending_ops += 1
        if self._pending_since is None:
            self._pending_since = time.monotonic()
        if (
            self._pending_ops >= self._journal_max_ops
            or journal_size >= self._journal_max_bytes
        ):
            return True
        self._schedule_checkpoint()
        return False

    def _schedule_checkpoint(self) -> None:
        """Checkpoint once the oldest pending record reaches max age."""
        if self._closed or self._checkpoint_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = self._journal_max_age
        if self._pending_since is not None:
            delay = max(0.0, self._pending_since + delay - time.monotonic())
        self._checkpoint_handle = loop.call_later(delay, self._checkpoint_due)

    def _checkpoint_due(self) -> None:
        self._checkpoint_handle = None
        if self._closed:
            return
        self._checkpoint_task = asyncio.ensure_future(self._checkpoint_bg())

    async def _checkpoint_bg(self) -> None:
        try:
            async with self._lock:
                if self._pending_ops:
                    await self._checkpoint_locked()
        except Exception:  # noqa: BLE001 - journal retains the writes
            pass

    async def _replay_journal(self) -> None:
        """Replay confirmed-but-not-checkpointed mutations (A10)."""
        records, good_bytes, total_bytes = await asyncio.to_thread(self._journal.replay)
        if total_bytes > good_bytes:
            # Torn tail from a crash mid-append: that write never
            # returned success, so dropping it is correct.
            await asyncio.to_thread(self._journal.truncate_to, good_bytes)
        applicable = [
            r
            for r in records
            if self._active_generation is not None
            and r.generation == self._active_generation
            and (r.op == OP_REMOVE or r.dim == self._dimension)
        ]
        if not applicable:
            if records:
                # Records for a retired generation / other dimension can
                # never apply to the active index.
                await asyncio.to_thread(self._journal.clear)
            return
        if self._index is None:
            self._index = self._new_index()
        for record in applicable:
            ids = list(record.ids)
            if not ids:
                continue
            present = [i for i in ids if i in self._index_ids()]
            if present:
                self._index.remove_ids(_np.asarray(present, dtype=_np.int64))
            if record.op == OP_ADD:
                arr = _np.frombuffer(record.vectors, dtype="<f4").reshape(
                    len(ids), record.dim
                )
                self._index.add_with_ids(
                    _np.ascontiguousarray(arr, dtype=_np.float32),
                    _np.asarray(ids, dtype=_np.int64),
                )
        self._pending_ops = len(applicable)
        self._pending_since = time.monotonic()
        self._schedule_checkpoint()

    # -- guards ---------------------------------------------------------------
    def _ensure_open(self) -> None:
        if self._closed or not self._initialized:
            raise ClosedError("VectorIndex used before initialize() or after close()")

    def _ensure_enabled(self) -> None:
        if not self._enabled:
            raise CapabilityUnavailableError(
                "vector index disabled: no faiss runtime or no embedding provider (BM25-only mode)"
            )

    # -- internal helpers -------------------------------------------------------
    def _new_index(self) -> Any:
        return _faiss.IndexIDMap2(_faiss.IndexFlatL2(self._dimension))

    def _current_count(self) -> int:
        return 0 if self._index is None else int(self._index.ntotal)

    def _index_ids(self) -> set[int]:
        if self._index is None:
            return set()
        raw = _faiss.vector_to_array(self._index.id_map)
        return {int(value) for value in raw.tolist()}

    async def _touch_generation(self, *, tx: TxHandle | None = None) -> None:
        if self._active_generation is None:
            return
        await self._generations.touch(
            self._active_generation,
            built_count=self._current_count(),
            vector_updated_at=time.time(),
            tx=tx,
        )

    async def _ensure_active_generation(self) -> int:
        if self._active_generation is not None:
            return self._active_generation
        meta = self._generations.build_metadata(
            model=self._provider.model,
            dimension=self._dimension,
            index_version=self._index_version,
        )
        generation = await self._generations.create_building(meta)
        if self._index is None:
            self._index = self._new_index()
        await asyncio.to_thread(
            _write_index_atomic, self._index, self._generations.final_path(generation)
        )
        await self._generations.activate(generation)
        self._active_generation = generation
        return generation

    def _check_ids(self, memory_ids: Sequence[int]) -> list[int]:
        try:
            values = list(memory_ids)
        except TypeError as exc:
            raise InvalidRequestError("memory_ids must be a sequence of ids") from exc
        out: list[int] = []
        for value in values:
            if not _is_int(value) or value <= 0:
                raise InvalidRequestError("memory ids must be positive integers")
            out.append(int(value))
        if len(set(out)) != len(out):
            raise InvalidRequestError("duplicate memory ids in one call")
        return out

    def _check_k(self, k: int) -> int:
        if not _is_int(k) or not (K_MIN <= k <= K_MAX):
            raise InvalidRequestError(f"k must be an integer in [{K_MIN:d}, {K_MAX:d}]")
        return int(k)

    def _check_allowed(self, allowed_ids: Any) -> set[int] | None:
        if allowed_ids is None:
            return None
        try:
            values = set(allowed_ids)
        except TypeError as exc:
            raise InvalidRequestError(
                "allowed_ids must be a set of memory ids"
            ) from exc
        checked: set[int] = set()
        for value in values:
            if not _is_int(value) or value <= 0:
                raise InvalidRequestError("allowed_ids must contain positive integers")
            checked.add(int(value))
        return checked

    def _as_vector_matrix(
        self, vectors: Any, *, expected_rows: int | None, caller: str = "vectors"
    ) -> Any:
        try:
            arr = _np.asarray(vectors, dtype=_np.float32)
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(caller + " must be numeric") from exc
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        if arr.ndim != 2 or (
            expected_rows is not None and arr.shape[0] != expected_rows
        ):
            raise InvalidRequestError(caller + " count mismatch")
        if arr.shape[1] != self._dimension:
            raise InvalidRequestError(
                f"vector dimension mismatch: expected {self._dimension:d}, "
                f"got {int(arr.shape[1]):d}"
            )
        if not _np.isfinite(arr).all():
            raise InvalidRequestError(caller + " contain non-finite values")
        return _np.ascontiguousarray(arr, dtype=_np.float32)

    def _validate_embed_output(self, raw: Any, expected_count: int) -> Any:
        if raw is None:
            raise DataIntegrityError("embedding provider returned no vectors")
        try:
            rows = list(raw)
        except TypeError as exc:
            raise DataIntegrityError("embedding provider returned no vectors") from exc
        if len(rows) != expected_count:
            raise DataIntegrityError(
                "embedding provider returned mismatched vector count"
            )
        try:
            arr = _np.asarray(rows, dtype=_np.float32)
        except (TypeError, ValueError) as exc:
            raise DataIntegrityError(
                "embedding provider sent non-numeric vectors"
            ) from exc
        if (
            arr.ndim != 2
            or arr.shape[0] != expected_count
            or arr.shape[1] != self._dimension
        ):
            raise DataIntegrityError(
                f"embedding dimension mismatch: expected {self._dimension:d}"
            )
        if not _np.isfinite(arr).all():
            raise DataIntegrityError("embedding provider sent non-finite vectors")
        return _np.ascontiguousarray(arr, dtype=_np.float32)

    async def _embed(self, texts: list[str]) -> Any:
        if self._provider is None:
            raise CapabilityUnavailableError("no embedding provider configured")
        raw = await self._provider.embed_texts(texts)
        return self._validate_embed_output(raw, len(texts))

    # -- mutations ------------------------------------------------------------
    async def add(
        self,
        memory_ids: Sequence[int],
        vectors: Sequence[Sequence[float]],
        *,
        tx: TxHandle | None = None,
    ) -> None:
        """Add/replace vectors for memory ids (ids are FAISS ids = documents.id)."""
        self._ensure_open()
        self._ensure_enabled()
        ids = self._check_ids(memory_ids)
        if len(ids) == 0:
            return
        arr = self._as_vector_matrix(vectors, expected_rows=len(ids))
        async with self._lock:
            self._ensure_open()
            generation = await self._ensure_active_generation()
            # WAL first (A10): fsync the journal before mutating, so a
            # crash after this point replays the write even though the
            # caller may not have seen success yet (idempotent by id).
            journal_size = await asyncio.to_thread(
                self._journal.append_add, generation, ids, arr
            )
            ids_array = _np.asarray(ids, dtype=_np.int64)
            current = self._index_ids()
            stale = sorted(set(ids) & current)
            if stale:
                self._index.remove_ids(_np.asarray(stale, dtype=_np.int64))
            self._index.add_with_ids(arr, ids_array)
            await self._touch_generation(tx=tx)
            if self._note_journaled(journal_size):
                await self._checkpoint_locked()

    async def remove(
        self, memory_ids: Sequence[int], *, tx: TxHandle | None = None
    ) -> None:
        """Remove ids from the index; unknown ids are ignored (idempotent)."""
        self._ensure_open()
        if not self._enabled:
            return
        ids = self._check_ids(memory_ids)
        if self._index is None or len(ids) == 0:
            return
        async with self._lock:
            self._ensure_open()
            current = self._index_ids()
            present = [mid for mid in ids if mid in current]
            if not present:
                return
            journal_size = await asyncio.to_thread(
                self._journal.append_remove, self._active_generation, present
            )
            self._index.remove_ids(_np.asarray(present, dtype=_np.int64))
            await self._touch_generation(tx=tx)
            if self._note_journaled(journal_size):
                await self._checkpoint_locked()

    async def add_texts(
        self,
        memory_ids: Sequence[int],
        texts: Sequence[str],
        *,
        embed: Any = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Embed and add; embed=None uses the configured provider."""
        self._ensure_open()
        if not self._enabled:
            return 0
        ids = self._check_ids(memory_ids)
        try:
            texts_list = list(texts)
        except TypeError as exc:
            raise InvalidRequestError("texts must be a sequence of strings") from exc
        if len(texts_list) != len(ids):
            raise InvalidRequestError("memory_ids and texts must have equal length")
        for text in texts_list:
            if not isinstance(text, str):
                raise InvalidRequestError("texts must be strings")
        if len(texts_list) == 0:
            return 0
        if embed is not None:
            raw = await embed(texts_list)
            arr = self._validate_embed_output(raw, len(texts_list))
        else:
            arr = await self._embed(texts_list)
        await self.add(ids, arr, tx=tx)
        return len(ids)

    # -- reads ----------------------------------------------------------------
    async def search_by_vector(
        self,
        query_vector: Sequence[float],
        *,
        k: int = 5,
        allowed_ids: set[int] | None = None,
    ) -> list[VectorHit]:
        """Top-k nearest by similarity 1 - L2^2 / 2 (upstream semantics)."""
        self._ensure_open()
        self._ensure_enabled()
        kk = self._check_k(k)
        query = self._as_vector_matrix(
            [query_vector], expected_rows=1, caller="query vector"
        )
        allowed = self._check_allowed(allowed_ids)
        if self._index is None or self._current_count() == 0:
            return []
        if allowed is not None and not allowed:
            return []
        async with self._lock:
            self._ensure_open()
            return await asyncio.to_thread(self._search_flat, query, kk, allowed)

    async def search_by_text(
        self,
        text: str,
        *,
        k: int = 5,
        allowed_ids: set[int] | None = None,
    ) -> list[VectorHit]:
        """Embed text with the configured provider and search."""
        self._ensure_open()
        self._ensure_enabled()
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequestError("query text must be a non-empty string")
        matrix = await self._embed([text])
        return await self.search_by_vector(matrix[0], k=k, allowed_ids=allowed_ids)

    @staticmethod
    def _hit(distance: float, memory_id: int) -> VectorHit:
        similarity = 1.0 - float(distance) / 2.0
        return VectorHit(
            memory_id=memory_id, score=similarity, distance=float(distance)
        )

    def _hits(self, distances: Any, labels: Any) -> list[VectorHit]:
        out: list[VectorHit] = []
        for distance, label in zip(distances[0].tolist(), labels[0].tolist()):
            if label >= 0:
                out.append(self._hit(distance, int(label)))
        return out

    @staticmethod
    def _make_selector(ids_array: Any) -> Any:
        try:
            return _faiss.IDSelectorBatch(ids_array)
        except Exception:
            try:  # older faiss needs (n, labels)
                return _faiss.IDSelectorBatch(int(len(ids_array)), ids_array)
            except Exception:
                return None

    def _search_flat(
        self, query: Any, k: int, allowed: set[int] | None
    ) -> list[VectorHit]:
        ntotal = self._current_count()
        if allowed is None:
            distances, labels = self._index.search(query, min(k, ntotal))
            return self._hits(distances, labels)
        ids_array = _np.asarray(sorted(allowed), dtype=_np.int64)
        if len(ids_array) <= SELECTOR_BATCH_LIMIT:
            selector = self._make_selector(ids_array)
            if selector is not None:
                try:
                    params = _faiss.SearchParameters(sel=selector)
                    distances, labels = self._index.search(
                        query, min(k, ntotal), params=params
                    )
                    return self._hits(distances, labels)
                except Exception:
                    pass  # selector/params unsupported -> widened fallback below
        return self._widened_search(query, k, allowed, ntotal)

    def _widened_search(
        self, query: Any, k: int, allowed: set[int], ntotal: int
    ) -> list[VectorHit]:
        """Widened re-search for large candidate sets (upstream semantic):
        double fetch_k each round and filter in Python until k hits are found
        or the window is exhausted."""
        fetch_k = min(ntotal, max(k, k * 4))
        collected: list[VectorHit] = []
        seen: set[int] = set()
        while True:
            distances, labels = self._index.search(query, fetch_k)
            valid = 0
            for distance, label in zip(distances[0].tolist(), labels[0].tolist()):
                if label < 0:
                    continue
                valid += 1
                memory_id = int(label)
                if memory_id in allowed and memory_id not in seen:
                    seen.add(memory_id)
                    collected.append(self._hit(distance, memory_id))
                    if len(collected) >= k:
                        return collected
            exhausted = valid < fetch_k
            if exhausted or fetch_k >= ntotal:
                return collected
            fetch_k = min(ntotal, fetch_k * 2)

    # -- rebuild (ADR-017) ------------------------------------------------------
    async def rebuild(
        self,
        source: Iterable[tuple[int, str]] | AsyncIterator[tuple[int, str]],
        *,
        embed: Any = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        resume: bool = True,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> RebuildReport:
        """Build a new generation from (memory_id, text) pairs.

        Creates a building generation, checkpoints every batch through the
        DocumentStore port plus a file cursor, and on completion atomically
        activates the new generation (previous active -> retired).  With the
        same fingerprint and resume=True an interrupted build continues from
        last_memory_id; a new fingerprint starts a fresh generation and
        lingering building rows are marked failed.
        """
        self._ensure_open()
        self._ensure_enabled()
        if not _is_int(batch_size) or batch_size < 1:
            raise InvalidRequestError("batch_size must be a positive integer")
        if on_progress is not None and not callable(on_progress):
            raise InvalidRequestError("on_progress must be callable")
        items = await self._collect_source(source)
        started = time.perf_counter()
        if not items:
            # Nothing to index: keep or create the active generation as is.
            generation = await self._ensure_active_generation()
            return RebuildReport(
                generation=generation,
                index_version=self._index_version,
                dimension=self._dimension,
                embedding_model=self._provider.model,
                processed=0,
                completed=True,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        async with self._lock:
            self._ensure_open()
            return await self._rebuild_locked(
                items, embed, int(batch_size), resume, on_progress, started
            )

    async def _collect_source(self, source: Any) -> list[tuple[int, str]]:
        pairs: list[tuple[int, str]] = []
        if hasattr(source, "__aiter__"):
            async for pair in source:
                pairs.append(_check_pair(pair))
        elif hasattr(source, "__iter__"):
            for pair in source:
                pairs.append(_check_pair(pair))
        else:
            raise InvalidRequestError(
                "rebuild source must be an iterable or async iterator of (memory_id, text) pairs"
            )
        merged: dict[int, str] = dict(pairs)
        return sorted(merged.items())

    async def _rebuild_locked(
        self, items, embed, batch_size, resume, on_progress, started
    ) -> RebuildReport:
        fingerprint = compute_fingerprint(
            self._provider.model, self._dimension, self._index_version
        )
        generation: int
        shadow: Any
        cursor: RebuildCursor | None = None
        building = await self._generations.find_building(fingerprint)
        if building is not None and resume:
            resumed = await self._try_resume(building, fingerprint, items)
            if resumed is not None:
                generation, shadow, cursor = resumed
        if cursor is None:
            # No resumable state: discard lingering building rows and start a
            # fresh generation (rebuild is a singleton operation on data_dir).
            await self._discard_buildings()
            meta = self._generations.build_metadata(
                model=self._provider.model,
                dimension=self._dimension,
                index_version=self._index_version,
            )
            generation = await self._generations.create_building(meta)
            shadow = self._new_index()
        last_memory_id = 0 if cursor is None else cursor.last_memory_id
        processed = 0 if cursor is None else cursor.processed
        total = len(items)

        resumed_dto: RebuildCheckpoint | None = None
        if cursor is not None:
            resumed_dto = cursor_to_dto(cursor)
        else:
            await self._generations.touch(
                generation,
                built_count=processed,
                total_count=total,
                last_memory_id=last_memory_id,
            )

        remaining = [pair for pair in items if pair[0] > last_memory_id]
        for batch in _chunks(remaining, batch_size):
            texts = [text for _, text in batch]
            try:
                if embed is not None:
                    arr = self._validate_embed_output(await embed(texts), len(texts))
                else:
                    arr = await self._embed(texts)
            except asyncio.CancelledError:
                # Checkpoint from the previous batch survives; the caller can
                # resume by fingerprint (ADR-017 step 2).
                raise
            except DataIntegrityError as exc:
                await self._abort_failed(generation, exc)
                raise
            except Exception as exc:
                await self._abort_resumable(generation, exc)
                raise TransientError(
                    f"vector rebuild interrupted at batch cursor {batch[-1][0]:d} "
                    f"({exc.__class__.__name__})"
                ) from exc
            ids = [memory_id for memory_id, _ in batch]
            shadow.add_with_ids(arr, _np.asarray(ids, dtype=_np.int64))
            processed += len(ids)
            last_memory_id = ids[-1]
            building_path = self._generations.building_path(generation)
            await asyncio.to_thread(_write_index_atomic, shadow, building_path)
            cursor = RebuildCursor(
                generation=generation,
                fingerprint=fingerprint,
                embedding_model=self._provider.model,
                index_version=self._index_version,
                dimension=self._dimension,
                last_memory_id=last_memory_id,
                processed=processed,
                total=total,
                vector_count=int(shadow.ntotal),
                vectors_file=building_path,
                updated_at=time.time(),
            )
            self._checkpoints.save(cursor)
            await self._generations.touch(
                generation,
                built_count=processed,
                total_count=total,
                last_memory_id=last_memory_id,
                vector_updated_at=cursor.updated_at,
            )
            if on_progress is not None:
                on_progress(processed, total)

        # Completion: persist the finished index, then atomic generation switch.
        await asyncio.to_thread(
            _write_index_atomic, shadow, self._generations.final_path(generation)
        )
        await self._generations.remove_files(generation)
        self._checkpoints.clear()
        await self._generations.activate(generation)
        self._index = shadow
        self._active_generation = generation
        # The rebuilt index supersedes every journaled mutation of the
        # previous generation; drop the journal so it cannot replay.
        self._cancel_checkpoint_timer()
        await asyncio.to_thread(self._journal.clear)
        self._pending_ops = 0
        self._pending_since = None
        await self._generations.touch(
            generation, built_count=int(shadow.ntotal), vector_updated_at=time.time()
        )
        return RebuildReport(
            generation=generation,
            index_version=self._index_version,
            dimension=self._dimension,
            embedding_model=self._provider.model,
            processed=processed,
            failed=0,
            skipped=0,
            completed=True,
            resumed_from=resumed_dto,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            error=None,
        )

    async def _try_resume(
        self, building, fingerprint: str, items
    ) -> tuple[int, Any, RebuildCursor] | None:
        cursor = self._checkpoints.load()
        if cursor is None or cursor.generation != int(building.generation):
            return None
        if cursor.fingerprint != fingerprint or cursor.total != len(items):
            return None  # source changed between runs -> rebuild fresh
        path = cursor.vectors_file or self._generations.building_path(
            building.generation
        )
        if not os.path.exists(path):
            return None
        try:
            shadow = await asyncio.to_thread(_read_index, path)
        except Exception:
            return None
        if int(getattr(shadow, "d", -1)) != self._dimension:
            return None
        if int(shadow.ntotal) != cursor.vector_count:
            return None
        return (int(building.generation), shadow, cursor)

    async def _discard_buildings(self) -> None:
        rows = await self._generations.list(states=("building",))
        for row in rows:
            await self._generations.fail(
                row.generation,
                RuntimeError("building generation superseded by a new rebuild"),
            )
            await self._generations.remove_files(row.generation)
            cp = self._checkpoints.load()
            if cp is not None and cp.generation == row.generation:
                self._checkpoints.clear()

    async def _abort_resumable(self, generation: int, exc: Exception) -> None:
        """Batch failed: keep the generation, checkpoint and shadow file."""
        await self._store.update_vector_generation(
            generation, state=None, error=sanitize_error(exc)
        )

    async def _abort_failed(self, generation: int, exc: DataIntegrityError) -> None:
        """Unrecoverable embed output: fail the generation, drop artefacts."""
        await self._generations.fail(generation, exc)
        cp = self._checkpoints.load()
        if cp is not None and cp.generation == generation:
            self._checkpoints.clear()
        await self._generations.remove_files(generation)

    # -- generation management ----------------------------------------------------
    async def activate_generation(self, generation: int) -> None:
        """Atomically promote a building generation to active (retire the old)."""
        self._ensure_open()
        self._ensure_enabled()
        if not _is_int(generation):
            raise InvalidRequestError("generation must be a positive integer")
        meta = await self._generations.get(generation)
        if meta is None:
            raise InvalidRequestError(f"unknown vector generation {generation:d}")
        if meta.state != "building":
            raise ConflictError(
                f"generation {generation:d} is {meta.state!r}; only building "
                "generations can be activated"
            )
        building_path = self._generations.building_path(generation)
        if not os.path.exists(building_path):
            raise DataIntegrityError(
                f"shadow index file of generation {generation:d} is missing"
            )
        shadow = await asyncio.to_thread(_read_index, building_path)
        if int(getattr(shadow, "d", -1)) != self._dimension:
            raise DataIntegrityError(
                "persisted index dimension does not match provider dimension"
            )
        async with self._lock:
            self._ensure_open()
            await asyncio.to_thread(
                _write_index_atomic, shadow, self._generations.final_path(generation)
            )
            await self._generations.remove_files(generation)
            cp = self._checkpoints.load()
            if cp is not None and cp.generation == generation:
                self._checkpoints.clear()
            await self._generations.activate(generation)
            self._index = shadow
            self._active_generation = generation
            self._cancel_checkpoint_timer()
            await asyncio.to_thread(self._journal.clear)
            self._pending_ops = 0
            self._pending_since = None
            await self._generations.touch(
                generation,
                built_count=int(shadow.ntotal),
                vector_updated_at=time.time(),
            )

    async def cleanup_generations(self, keep: int = 1) -> int:
        """Delete retired generation artefacts, keeping the newest keep rows."""
        self._ensure_open()
        return await self._generations.cleanup_retired(keep)

    # -- observability ----------------------------------------------------------
    async def checkpoint(self) -> RebuildCheckpoint | None:
        """Current resumable checkpoint, or None when nothing is in flight."""
        self._ensure_open()
        if not self._enabled:
            return None
        cursor = self._checkpoints.load()
        if cursor is None:
            return None
        meta = await self._generations.get(cursor.generation)
        if meta is None or meta.state != "building":
            return None
        return cursor_to_dto(cursor)

    async def metadata(self) -> IndexMetadata | None:
        """Active generation metadata, or None when disabled/before first build."""
        self._ensure_open()
        if not self._enabled:
            return None
        return await self._generations.get(None)

    async def stats(self, *, allowed_ids: set[int] | None = None) -> VectorIndexStats:
        self._ensure_open()
        if not self._enabled:
            return VectorIndexStats(enabled=False, dimension=self._dimension, count=0)
        allowed = self._check_allowed(allowed_ids)
        meta = await self._generations.get(None)
        persisted = (
            meta is not None
            and self._active_generation is not None
            and (
                os.path.exists(self._generations.final_path(self._active_generation))
                or self._journal.size() > 0
            )
        )
        count = (
            self._current_count()
            if allowed is None
            else len(self._index_ids() & allowed)
        )
        return VectorIndexStats(
            enabled=True,
            dimension=self._dimension,
            count=count,
            generation=self._active_generation,
            metadata=meta,
            index_type=_INDEX_TYPE,
            persisted=persisted,
        )

    async def reconcile(
        self,
        expected_ids: set[int],
        *,
        remove_orphans: bool = True,
    ) -> dict[str, int]:
        """Compare the index with the authoritative document ids.

        Orphans (index entries without a document) are removed when
        remove_orphans=True; missing vectors are only reported (the caller
        re-embeds).  When the index is disabled nothing is indexed, so every
        expected id is reported missing.
        """
        self._ensure_open()
        expected = self._check_allowed(
            expected_ids if expected_ids is not None else set()
        )
        if not self._enabled:
            return {
                "missing": 0 if expected is None else len(expected),
                "orphan": 0,
                "repaired": 0,
            }
        actual = expected or set()
        current = self._index_ids()
        missing = actual - current
        orphans = current - actual
        repaired = 0
        if orphans and remove_orphans:
            async with self._lock:
                self._ensure_open()
                order = sorted(orphans)
                journal_size = await asyncio.to_thread(
                    self._journal.append_remove, self._active_generation, order
                )
                self._index.remove_ids(_np.asarray(order, dtype=_np.int64))
                await self._touch_generation()
                if self._note_journaled(journal_size):
                    await self._checkpoint_locked()
            repaired = len(orphans)
        return {"missing": len(missing), "orphan": len(orphans), "repaired": repaired}
