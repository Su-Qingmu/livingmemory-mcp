"""Crash-resume cursor for vector rebuilds (W1-vector).

The frozen IndexMetadata DTO has no cursor fields, and the vector layer must
not open SQLite itself.  The per-batch SQL counters (built_count / total_count
/ last_memory_id, ADR-017 row) therefore go to DocumentStore for observability,
while the authoritative resume cursor - including the shadow index file path -
lives in a small JSON file next to the index, written atomically
(tmp + os.replace) after each batch.  This mirrors the upstream metadata_path
checkpoint in core/validators/index_vector_rebuild.py.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

from livingmemory.ports.types import RebuildCheckpoint

CHECKPOINT_FILENAME = "rebuild-checkpoint.json"


@dataclass(frozen=True, slots=True)
class RebuildCursor:
    """Full resumable build state; JSON-serialisable by design."""

    generation: int
    fingerprint: str
    embedding_model: str
    index_version: str
    dimension: int
    last_memory_id: int
    processed: int
    total: int
    vector_count: int
    vectors_file: str
    updated_at: float


def cursor_to_dto(cursor: RebuildCursor) -> RebuildCheckpoint:
    """Project the cursor onto the frozen RebuildCheckpoint DTO."""
    return RebuildCheckpoint(
        generation=cursor.generation,
        embedding_model=cursor.embedding_model,
        dimension=cursor.dimension,
        fingerprint=cursor.fingerprint,
        last_memory_id=cursor.last_memory_id,
        processed=cursor.processed,
        total=cursor.total,
        updated_at=cursor.updated_at,
    )


class RebuildCheckpointFile:
    """Atomic JSON read/write for the rebuild cursor."""

    def __init__(self, index_dir: str) -> None:
        self._index_dir = index_dir
        self._path = os.path.join(index_dir, CHECKPOINT_FILENAME)

    def save(self, cursor: RebuildCursor) -> None:
        os.makedirs(self._index_dir, exist_ok=True)
        tmp_path = self._path + ".writing"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(asdict(cursor), handle)
        os.replace(tmp_path, self._path)

    def load(self) -> RebuildCursor | None:
        """Return the cursor, or None when absent/corrupt (never raises)."""
        try:
            with open(self._path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            return None
        required = (
            "generation",
            "fingerprint",
            "embedding_model",
            "index_version",
            "dimension",
            "last_memory_id",
            "processed",
            "total",
            "vector_count",
            "vectors_file",
            "updated_at",
        )
        if not isinstance(payload, dict) or any(key not in payload for key in required):
            return None
        try:
            return RebuildCursor(
                generation=int(payload["generation"]),
                fingerprint=str(payload["fingerprint"]),
                embedding_model=str(payload["embedding_model"]),
                index_version=str(payload["index_version"]),
                dimension=int(payload["dimension"]),
                last_memory_id=int(payload["last_memory_id"]),
                processed=int(payload["processed"]),
                total=int(payload["total"]),
                vector_count=int(payload["vector_count"]),
                vectors_file=str(payload["vectors_file"]),
                updated_at=float(payload["updated_at"]),
            )
        except (TypeError, ValueError):
            return None

    def clear(self) -> None:
        try:
            os.remove(self._path)
        except OSError:
            pass
