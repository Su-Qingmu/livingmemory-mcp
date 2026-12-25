"""Generation metadata plumbing for ADR-017 (W1-vector).

Every vector_index_generations write goes through the injected DocumentStore
port (freeze amendment A1).  This module never imports sqlite3/aiosqlite and
never opens a database connection itself; it only coordinates the six frozen
generation methods and the on-disk index artefacts in data_dir/faiss/.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Sequence
from typing import Any

from livingmemory.ports.errors import InvalidRequestError
from livingmemory.ports.types import IndexMetadata


def compute_fingerprint(model: str, dimension: int, index_version: str) -> str:
    """Frozen ADR-017 fingerprint: sha256(model:dim:version) truncated to 16."""
    material = f"{model}:{int(dimension):d}:{index_version}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def sanitize_error(exc: BaseException) -> str:
    """Log/error-metadata safe rendering: type + short message, no payloads."""
    message = " ".join(str(exc).split())[:200]
    if message:
        return exc.__class__.__name__ + ": " + message
    return exc.__class__.__name__


class GenerationManager:
    """Coordinates generation rows (via DocumentStore) and index files."""

    def __init__(self, store: Any, index_dir: str) -> None:
        self._store = store
        self._index_dir = index_dir

    # -- metadata construction ----------------------------------------------
    def build_metadata(
        self, *, model: str, dimension: int, index_version: str
    ) -> IndexMetadata:
        return IndexMetadata(
            embedding_model=str(model),
            dimension=int(dimension),
            version=str(index_version),
            fingerprint=compute_fingerprint(model, dimension, index_version),
            generation=0,
            created_at=time.time(),
            vector_updated_at=None,
            state="building",
            count=0,
        )

    # -- store passthrough (all SQL stays in the storage layer) --------------
    async def create_building(self, meta: IndexMetadata) -> int:
        return int(await self._store.create_vector_generation(meta))

    async def find_building(self, fingerprint: str) -> IndexMetadata | None:
        rows = await self.list(states=("building",))
        for row in rows:
            if row.fingerprint == fingerprint:
                return row
        return None

    async def get(self, generation: int | None = None) -> IndexMetadata | None:
        return await self._store.get_vector_generation(generation)

    async def list(self, states: Sequence[str] | None = None) -> list[IndexMetadata]:
        return list(await self._store.list_vector_generations(states=states))

    async def activate(self, generation: int) -> None:
        await self._store.activate_vector_generation(generation)

    async def touch(
        self,
        generation: int,
        *,
        built_count: int | None = None,
        total_count: int | None = None,
        last_memory_id: int | None = None,
        vector_updated_at: float | None = None,
        tx: Any = None,
    ) -> None:
        await self._store.update_vector_generation(
            generation,
            built_count=built_count,
            total_count=total_count,
            last_memory_id=last_memory_id,
            vector_updated_at=vector_updated_at,
            tx=tx,
        )

    async def fail(self, generation: int, exc: BaseException) -> None:
        await self._store.update_vector_generation(
            generation, state="failed", error=sanitize_error(exc)
        )

    async def delete(self, generation: int) -> bool:
        return bool(await self._store.delete_vector_generation(generation))

    # -- index artefacts ------------------------------------------------------
    def final_path(self, generation: int) -> str:
        return os.path.join(self._index_dir, f"index-{int(generation):d}.index")

    def building_path(self, generation: int) -> str:
        return os.path.join(self._index_dir, f"building-{int(generation):d}.index")

    async def remove_files(
        self, generation: int, *, include_final: bool = False
    ) -> None:
        candidates = [
            self.building_path(generation),
            self.building_path(generation) + ".writing",
        ]
        if include_final:
            candidates.append(self.final_path(generation))
        for path in candidates:
            try:
                os.remove(path)
            except OSError:
                pass

    async def cleanup_retired(self, keep: int) -> int:
        """Delete retired/failed generations beyond the newest 'keep' rows.

        Active/building rows are never touched: the storage layer refuses
        deleting the active row, and this method only lists retired/failed
        states.
        """
        if not isinstance(keep, int) or isinstance(keep, bool) or keep < 1:
            raise InvalidRequestError("keep must be an integer >= 1")
        rows = await self.list(states=("retired", "failed"))
        deleted = 0
        for row in rows[keep:]:
            if await self.delete(row.generation):
                await self.remove_files(row.generation, include_final=True)
                deleted += 1
        return deleted
