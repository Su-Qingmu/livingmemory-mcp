"""Generation metadata plumbing for ADR-017 (W1-vector).

Every vector_index_generations write goes through the injected DocumentStore
port (freeze amendment A1).  This module never imports sqlite3/aiosqlite and
never opens a database connection itself; it only coordinates the six frozen
generation methods and the on-disk index artefacts in data_dir/faiss/.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Sequence
from typing import Any

from livingmemory.ports.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
)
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


class FileGenerationStore:
    """JSON-file generation metadata for a secondary vector index (W2c).

    The document vector index keeps its generation rows in SQLite through
    the DocumentStore port (ADR-017 / A1).  The graph vector index is a
    second, independent FAISS index (upstream keeps a dedicated graph-vector
    store); sharing the single-active-generation table would make the two
    indexes retire each other's generations.  This store implements the same
    six generation methods against a JSON file inside the graph index's own
    data directory, so the graph index reuses FaissVectorIndex unchanged and
    no SQL appears outside the storage layer.  Writes are atomic
    (temp file + os.replace), mirroring the index artefact policy.
    """

    def __init__(self, path: str) -> None:
        self._path = str(path)
        self._rows: dict[int, dict[str, Any]] | None = None
        self._next_generation = 1

    # -- persistence ---------------------------------------------------------
    def _load(self) -> dict[int, dict[str, Any]]:
        if self._rows is None:
            self._rows = {}
            try:
                with open(self._path, encoding="utf-8") as handle:
                    payload = json.load(handle)
            except (OSError, ValueError):
                payload = {}
            for raw in payload.get("generations", []):
                row = dict(raw)
                generation = int(row["generation"])
                self._rows[generation] = row
                self._next_generation = max(self._next_generation, generation + 1)
        return self._rows

    def _save(self) -> None:
        rows = self._load()
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = {
            "generations": [rows[key] for key in sorted(rows)],
        }
        fd, tmp_path = tempfile.mkstemp(
            prefix=".lm_generations_", suffix=".json.tmp", dir=directory or "."
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            os.replace(tmp_path, self._path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _to_meta(row: dict[str, Any]) -> IndexMetadata:
        return IndexMetadata(
            embedding_model=str(row["embedding_model"]),
            dimension=int(row["dimension"]),
            version=str(row["index_version"]),
            fingerprint=str(row["fingerprint"]),
            generation=int(row["generation"]),
            created_at=float(row["created_at"]),
            vector_updated_at=row.get("vector_updated_at"),
            state=str(row["state"]),
            count=int(row.get("built_count") or 0),
        )

    # -- the six generation methods (same semantics as the SQLite store) -----
    async def create_vector_generation(
        self, meta: IndexMetadata, *, tx: Any = None
    ) -> int:
        rows = self._load()
        if meta.state == "active" and any(
            row["state"] == "active" for row in rows.values()
        ):
            raise ConflictError("an active vector generation already exists")
        if meta.state == "building" and any(
            row["state"] == "building" and row["fingerprint"] == meta.fingerprint
            for row in rows.values()
        ):
            raise ConflictError(
                "a building generation already exists for this fingerprint"
            )
        generation = self._next_generation
        self._next_generation += 1
        rows[generation] = {
            "generation": generation,
            "embedding_model": meta.embedding_model,
            "dimension": int(meta.dimension),
            "index_version": meta.version,
            "fingerprint": meta.fingerprint,
            "state": meta.state,
            "created_at": float(meta.created_at),
            "activated_at": None,
            "vector_updated_at": meta.vector_updated_at,
            "built_count": int(meta.count),
            "total_count": None,
            "last_memory_id": None,
            "error": None,
        }
        self._save()
        return generation

    async def update_vector_generation(
        self,
        generation: int,
        *,
        state: str | None = None,
        vector_updated_at: float | None = None,
        built_count: int | None = None,
        total_count: int | None = None,
        last_memory_id: int | None = None,
        error: str | None = None,
        tx: Any = None,
    ) -> None:
        rows = self._load()
        row = rows.get(int(generation))
        if row is None:
            raise NotFoundError(f"unknown vector generation {generation!r}")
        for key, value in (
            ("state", state),
            ("vector_updated_at", vector_updated_at),
            ("built_count", built_count),
            ("total_count", total_count),
            ("last_memory_id", last_memory_id),
            ("error", error),
        ):
            if value is not None:
                row[key] = value
        self._save()

    async def activate_vector_generation(
        self, generation: int, *, tx: Any = None
    ) -> None:
        rows = self._load()
        target = rows.get(int(generation))
        if target is None:
            raise NotFoundError(f"unknown vector generation {generation!r}")
        for row in rows.values():
            if row["state"] == "active" and row is not target:
                row["state"] = "retired"
        target["state"] = "active"
        target["activated_at"] = time.time()
        self._save()

    async def get_vector_generation(
        self, generation: int | None = None, *, tx: Any = None
    ) -> IndexMetadata | None:
        rows = self._load()
        if generation is not None:
            row = rows.get(int(generation))
            return self._to_meta(row) if row is not None else None
        for row in rows.values():
            if row["state"] == "active":
                return self._to_meta(row)
        return None

    async def list_vector_generations(
        self, *, states: Sequence[str] | None = None
    ) -> list[IndexMetadata]:
        rows = self._load()
        selected = [
            row for row in rows.values() if states is None or row["state"] in states
        ]
        selected.sort(key=lambda row: int(row["generation"]), reverse=True)
        return [self._to_meta(row) for row in selected]

    async def delete_vector_generation(
        self, generation: int, *, tx: Any = None
    ) -> bool:
        rows = self._load()
        row = rows.get(int(generation))
        if row is None:
            return False
        if row["state"] == "active":
            raise ConflictError("cannot delete the active vector generation")
        del rows[int(generation)]
        self._save()
        return True
