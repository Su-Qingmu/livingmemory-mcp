"""Fixtures and a minimal in-memory DocumentStore fake for W1-vector tests."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import pytest
import pytest_asyncio

from livingmemory.ports.errors import ConflictError, InvalidRequestError, NotFoundError
from livingmemory.ports.types import IndexMetadata
from livingmemory.vector import FaissVectorIndex, HashingEmbedder

VALID_STATES = ("building", "active", "retired", "failed")


class FakeGenerationStore:
    """Implements the six frozen DocumentStore vector-generation methods."""

    def __init__(self) -> None:
        self._rows: dict[int, dict[str, Any]] = {}
        self._next_id = 1
        self.update_calls: list[dict[str, Any]] = []
        self.activate_calls: list[int] = []
        self.create_tx: list[Any] = []

    # -- test helpers -----------------------------------------------------
    def row(self, generation: int) -> dict[str, Any]:
        return dict(self._rows[int(generation)])

    def rows(self) -> list[dict[str, Any]]:
        return [dict(self._rows[g]) for g in sorted(self._rows)]

    def states(self) -> dict[int, str]:
        return {g: row["state"] for g, row in self._rows.items()}

    def _require(self, generation: int) -> dict[str, Any]:
        try:
            return self._rows[int(generation)]
        except (KeyError, TypeError, ValueError) as exc:
            raise NotFoundError(f"unknown vector generation {generation!r}") from exc

    @staticmethod
    def _to_meta(row: dict[str, Any]) -> IndexMetadata:
        return IndexMetadata(
            embedding_model=row["embedding_model"],
            dimension=row["dimension"],
            version=row["index_version"],
            fingerprint=row["fingerprint"],
            generation=row["generation"],
            created_at=row["created_at"],
            vector_updated_at=row["vector_updated_at"],
            state=row["state"],
            count=row["built_count"],
        )

    # -- DocumentStore generation API ------------------------------------
    async def create_vector_generation(
        self, meta: IndexMetadata, *, tx: Any = None
    ) -> int:
        self.create_tx.append(tx)
        if meta.state not in VALID_STATES:
            raise InvalidRequestError(f"invalid generation state {meta.state!r}")
        if meta.state == "active" and any(
            r["state"] == "active" for r in self._rows.values()
        ):
            raise ConflictError("an active vector generation already exists")
        if meta.state == "building" and any(
            r["state"] == "building" and r["fingerprint"] == meta.fingerprint
            for r in self._rows.values()
        ):
            raise ConflictError(
                "a building generation already exists for this fingerprint"
            )
        generation = self._next_id
        self._next_id += 1
        self._rows[generation] = {
            "generation": generation,
            "embedding_model": meta.embedding_model,
            "dimension": int(meta.dimension),
            "index_version": meta.version,
            "fingerprint": meta.fingerprint,
            "state": meta.state,
            "created_at": float(meta.created_at),
            "activated_at": float(time.time()) if meta.state == "active" else None,
            "vector_updated_at": meta.vector_updated_at,
            "built_count": int(meta.count),
            "total_count": None,
            "last_memory_id": None,
            "error": None,
        }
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
        self.update_calls.append(
            {
                "generation": int(generation),
                "state": state,
                "vector_updated_at": vector_updated_at,
                "built_count": built_count,
                "total_count": total_count,
                "last_memory_id": last_memory_id,
                "error": error,
                "tx": tx,
            }
        )
        row = self._require(generation)
        if state is not None:
            if state not in VALID_STATES:
                raise InvalidRequestError(f"invalid generation state {state!r}")
            if state == "active" and any(
                other["generation"] != row["generation"] and other["state"] == "active"
                for other in self._rows.values()
            ):
                raise ConflictError("an active vector generation already exists")
            row["state"] = state
            if state == "active" and row["activated_at"] is None:
                row["activated_at"] = float(time.time())
        if vector_updated_at is not None:
            row["vector_updated_at"] = float(vector_updated_at)
        if built_count is not None:
            row["built_count"] = int(built_count)
        if total_count is not None:
            row["total_count"] = int(total_count)
        if last_memory_id is not None:
            row["last_memory_id"] = int(last_memory_id)
        if error is not None:
            row["error"] = str(error)

    async def activate_vector_generation(
        self, generation: int, *, tx: Any = None
    ) -> None:
        self.activate_calls.append(int(generation))
        row = self._require(generation)
        if row["state"] == "failed":
            raise ConflictError("a failed generation cannot be activated")
        for other in self._rows.values():
            if other["generation"] != row["generation"] and other["state"] == "active":
                other["state"] = "retired"
                other["activated_at"] = None
        row["state"] = "active"
        row["activated_at"] = float(time.time())

    async def get_vector_generation(
        self, generation: int | None = None, *, tx: Any = None
    ) -> IndexMetadata | None:
        if generation is None:
            active = [row for row in self._rows.values() if row["state"] == "active"]
            if not active:
                return None
            return self._to_meta(active[0])
        row = self._rows.get(int(generation))
        return None if row is None else self._to_meta(row)

    async def list_vector_generations(
        self, *, states: Sequence[str] | None = None
    ) -> list[IndexMetadata]:
        wanted = set(states) if states is not None else None
        rows = [
            row
            for row in sorted(
                self._rows.values(), key=lambda item: item["generation"], reverse=True
            )
            if wanted is None or row["state"] in wanted
        ]
        return [self._to_meta(row) for row in rows]

    async def delete_vector_generation(
        self, generation: int, *, tx: Any = None
    ) -> bool:
        row = self._rows.get(int(generation))
        if row is None:
            return False
        if row["state"] not in ("retired", "failed"):
            raise ConflictError("only retired or failed generations may be deleted")
        del self._rows[int(generation)]
        return True


@pytest.fixture
def store() -> FakeGenerationStore:
    return FakeGenerationStore()


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "lm-data"


@pytest.fixture
def provider() -> HashingEmbedder:
    return HashingEmbedder(dim=64, model="hashing-test-v1")


@pytest.fixture
def make_index(store, data_dir):
    def _make(
        *,
        provider: Any = None,
        index_version: str = "flat-idmap-v1",
        store_override: Any = None,
        data_dir_override: Any = None,
    ) -> FaissVectorIndex:
        target_store = store if store_override is None else store_override
        target_dir = data_dir if data_dir_override is None else data_dir_override
        return FaissVectorIndex(
            str(target_dir),
            target_store,
            provider=provider,
            index_version=index_version,
        )

    return _make


@pytest_asyncio.fixture
async def vector_index(make_index, provider):
    index = make_index(provider=provider)
    await index.initialize()
    try:
        yield index
    finally:
        await index.close()


@pytest_asyncio.fixture
async def disabled_index(make_index):
    index = make_index(provider=None)
    await index.initialize()
    try:
        yield index
    finally:
        await index.close()
