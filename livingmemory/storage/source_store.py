"""memory_sources storage - upstream `save_memory_source` helper.

Upstream persists the original messages of a memory in the
`memory_sources` table (JSON payload, upsert by `memory_id`); the
standalone service keeps the same table and the same upsert semantics.

The frozen `MemoryWrite.source` DTO carries a single source record while
the upstream helper took a list of messages, so the payload is stored as a
one-element JSON array - the column keeps the array shape the migrated rows
already have.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Sequence
from typing import Any


@contextlib.asynccontextmanager
async def _write_scope(store: Any, tx: Any):
    """Writer connection for one write: own transaction or the caller's."""
    if tx is None:
        async with store._atomic_write() as conn:
            yield conn
    else:
        store._validate_tx(tx)
        yield store._writer


async def upsert_source(
    store: Any, memory_id: int, source: Sequence[dict[str, Any]], *, tx: Any = None
) -> None:
    """Persist the source messages of one memory (upsert by memory_id)."""
    payload = json.dumps(list(source), ensure_ascii=False)
    now = time.time()
    async with _write_scope(store, tx) as conn:
        await conn.execute(
            """
            INSERT INTO memory_sources(memory_id, source_json, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET
                source_json = excluded.source_json,
                updated_at = excluded.updated_at
            """,
            (int(memory_id), payload, now, now),
        )


async def get_source(
    store: Any, memory_id: int, *, tx: Any = None
) -> list[dict[str, Any]] | None:
    """Return the stored source messages of one memory, or None."""
    rows = await store._fetchall(
        store._reader,
        "SELECT source_json FROM memory_sources WHERE memory_id = ?",
        (int(memory_id),),
    )
    if not rows:
        return None
    try:
        payload = json.loads(rows[0][0])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, list):
        return None
    return [item for item in payload if isinstance(item, dict)]


async def delete_source(store: Any, memory_id: int, *, tx: Any = None) -> int:
    """Delete the stored source messages of one memory; returns rows deleted."""
    async with _write_scope(store, tx) as conn:
        cursor = await conn.execute(
            "DELETE FROM memory_sources WHERE memory_id = ?", (int(memory_id),)
        )
        return int(cursor.rowcount or 0)


__all__ = ["upsert_source", "get_source", "delete_source"]
