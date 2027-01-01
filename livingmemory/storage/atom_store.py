"""Atom storage - upstream `storage/atom_store.py` re-homed (W2b1).

Port of the upstream persistence surface: insert / insert_many / get /
get_by_parent / delete_by_parent / batch_delete_by_parent / counts.  Host
seams replaced:

* upstream opened its own aiosqlite connection per call -> this module uses
  the DocumentStore connections (ADR-005: one writer connection, WAL readers);
* `from astrbot.api import logger` -> `livingmemory.logging.logger`;
* upstream wrote the atom FTS payload with the bare tokenizer (jieba tokens
  only).  The standalone library uses the kernel BM25 preprocessing (jieba
  tokens + CJK bigrams) on the index side, matching what M1.5 already wrote
  into the migrated `memory_atoms_fts` and the `fts_format='tokenized'`
  marker frozen by ADR-023 A4 (see ADR-026 section 3).

Deliberately NOT ported here (they belong to the atom / graph retrieval
batch W2b2): the scope filtered `search_fts` route, `touch` /
`reinforce` and the expiry sweeps.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Sequence
from typing import Any

from livingmemory.logging import logger
from livingmemory.models.json_utils import safe_json_dict
from livingmemory.models.memory_atom import (
    AtomStatus,
    AtomType,
    DecayType,
    MemoryAtom,
    compute_ttl,
)

# 旧版本写入的 atom_type（例如 1.x 的 "rule"）在枚举收敛后就不再合法。
# 读库路径上遇到未知类型不能抛异常：route_execution 会吞掉异常并返回空列表，
# 那等于把整条 atoms 检索路由静默清空。这里统一降级为 UNKNOWN，且只告警一次。
_warned_legacy_atom_types: set[str] = set()

_ATOM_COLUMNS = (
    "id",
    "parent_memory_id",
    "atom_type",
    "content",
    "entities",
    "importance",
    "confidence",
    "created_at",
    "last_accessed_at",
    "last_reinforced_at",
    "event_time",
    "ttl_days",
    "expires_at",
    "status",
    "reinforcement_count",
    "decay_type",
    "session_id",
    "persona_id",
    "metadata",
)

_INSERT_SQL = """
    INSERT INTO memory_atoms (
        parent_memory_id, atom_type, content, entities,
        importance, confidence, created_at, last_accessed_at,
        last_reinforced_at, event_time, ttl_days, expires_at,
        status, reinforcement_count, decay_type,
        session_id, persona_id, metadata
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _coerce_atom_type(raw: Any) -> AtomType:
    """把库里的 atom_type 转成枚举；未知值降级为 UNKNOWN，而不是抛 ValueError。"""
    try:
        return AtomType(raw)
    except ValueError:
        key = str(raw)
        if key not in _warned_legacy_atom_types:
            _warned_legacy_atom_types.add(key)
            logger.warning(
                "memory_atoms 中出现未知的 atom_type=%r（通常来自旧版本数据），已按 unknown 处理；"
                "如需保留原语义，可手动迁移该类型。",
                raw,
            )
        return AtomType.UNKNOWN


@contextlib.asynccontextmanager
async def _write_scope(store: Any, tx: Any):
    """Writer connection for one write: own transaction (tx=None) or the
    caller's transaction (tx=<handle>), which is never committed here."""
    if tx is None:
        async with store._atomic_write() as conn:
            yield conn
    else:
        store._validate_tx(tx)
        yield store._writer


def _prepare_atom_for_insert(atom: MemoryAtom) -> None:
    """Populate time-derived fields before persistence (upstream semantics)."""
    now = time.time()
    atom.created_at = now
    atom.last_accessed_at = now
    ttl, decay = compute_ttl(
        atom.atom_type, atom.importance, atom.reinforcement_count, atom.event_time
    )
    atom.ttl_days = ttl
    atom.decay_type = decay
    atom.expires_at = now + ttl * 86400.0


def _row_to_atom(row: Sequence[Any]) -> MemoryAtom:
    """Map a database row to a MemoryAtom instance."""
    data = dict(zip(_ATOM_COLUMNS, row))
    return MemoryAtom(
        atom_id=int(data["id"]),
        parent_memory_id=int(data["parent_memory_id"]),
        atom_type=_coerce_atom_type(data["atom_type"]),
        content=data["content"],
        entities=json.loads(data["entities"]) if data["entities"] else [],
        importance=float(data["importance"]),
        confidence=float(data["confidence"]),
        created_at=float(data["created_at"]),
        last_accessed_at=float(data["last_accessed_at"]),
        last_reinforced_at=data["last_reinforced_at"],
        event_time=data["event_time"],
        ttl_days=float(data["ttl_days"]),
        expires_at=float(data["expires_at"]),
        status=AtomStatus(data["status"]),
        reinforcement_count=int(data["reinforcement_count"]),
        decay_type=DecayType(data["decay_type"]),
        session_id=data["session_id"],
        persona_id=data["persona_id"],
        metadata=safe_json_dict(data["metadata"]),
    )


async def insert_many(
    store: Any, atoms: Sequence[MemoryAtom], *, tx: Any = None
) -> list[int]:
    """Insert atoms and return their ids (upstream recomputes the time fields)."""
    if not atoms:
        return []
    prepared: list[MemoryAtom] = []
    for atom in atoms:
        _prepare_atom_for_insert(atom)
        prepared.append(atom)
    processed = await asyncio.to_thread(
        lambda: [store._preprocess(atom.content) for atom in prepared]
    )
    async with _write_scope(store, tx) as conn:
        for atom, fts_content in zip(prepared, processed):
            cursor = await conn.execute(
                _INSERT_SQL,
                (
                    atom.parent_memory_id,
                    atom.atom_type.value,
                    atom.content,
                    json.dumps(atom.entities, ensure_ascii=False),
                    atom.importance,
                    atom.confidence,
                    atom.created_at,
                    atom.last_accessed_at,
                    atom.last_reinforced_at,
                    atom.event_time,
                    atom.ttl_days,
                    atom.expires_at,
                    atom.status.value,
                    atom.reinforcement_count,
                    atom.decay_type.value,
                    atom.session_id,
                    atom.persona_id,
                    json.dumps(atom.metadata, ensure_ascii=False),
                ),
            )
            atom.atom_id = int(cursor.lastrowid)
            await conn.execute(
                "INSERT INTO memory_atoms_fts(atom_id, content) VALUES (?, ?)",
                (atom.atom_id, fts_content),
            )
    return [atom.atom_id for atom in prepared]


async def get(store: Any, atom_id: int, *, tx: Any = None) -> MemoryAtom | None:
    """Retrieve a single atom by id."""
    rows = await store._fetchall(
        store._reader, "SELECT * FROM memory_atoms WHERE id = ?", (int(atom_id),)
    )
    if not rows:
        return None
    return _row_to_atom(rows[0])


async def get_by_parent(
    store: Any, parent_memory_id: int, *, tx: Any = None
) -> list[MemoryAtom]:
    """Retrieve all atoms belonging to a parent memory document."""
    rows = await store._fetchall(
        store._reader,
        "SELECT * FROM memory_atoms WHERE parent_memory_id = ? ORDER BY id ASC",
        (int(parent_memory_id),),
    )
    return [_row_to_atom(row) for row in rows]


async def delete_by_parent(store: Any, parent_memory_id: int, *, tx: Any = None) -> int:
    """Delete all atoms belonging to a parent memory. Returns count."""
    async with _write_scope(store, tx) as conn:
        rows = await store._fetchall(
            conn,
            "SELECT id FROM memory_atoms WHERE parent_memory_id = ?",
            (int(parent_memory_id),),
        )
        atom_ids = [int(row[0]) for row in rows]
        if not atom_ids:
            return 0
        placeholders = ",".join("?" * len(atom_ids))
        await conn.execute(
            f"DELETE FROM memory_atoms_fts WHERE atom_id IN ({placeholders})", atom_ids
        )
        await conn.execute(
            f"DELETE FROM memory_atoms WHERE id IN ({placeholders})", atom_ids
        )
    return len(atom_ids)


async def batch_delete_by_parent(
    store: Any, parent_memory_ids: Sequence[int], *, tx: Any = None
) -> int:
    """Delete atoms for multiple parent memories in bulk."""
    normalized_ids = sorted({int(item) for item in parent_memory_ids})
    if not normalized_ids:
        return 0
    deleted_count = 0
    async with _write_scope(store, tx) as conn:
        for start in range(0, len(normalized_ids), 500):
            batch = normalized_ids[start : start + 500]
            parent_placeholders = ",".join("?" * len(batch))
            rows = await store._fetchall(
                conn,
                "SELECT id FROM memory_atoms "
                f"WHERE parent_memory_id IN ({parent_placeholders})",
                batch,
            )
            atom_ids = [int(row[0]) for row in rows]
            if not atom_ids:
                continue
            atom_placeholders = ",".join("?" * len(atom_ids))
            await conn.execute(
                f"DELETE FROM memory_atoms_fts WHERE atom_id IN ({atom_placeholders})",
                atom_ids,
            )
            await conn.execute(
                f"DELETE FROM memory_atoms WHERE id IN ({atom_placeholders})", atom_ids
            )
            deleted_count += len(atom_ids)
    return deleted_count


async def count_atoms(store: Any, *, space_ids: Any = None, tx: Any = None) -> int:
    """Return the number of atoms, optionally scoped by parent space (A9).

    ``space_ids=None`` counts every atom (trusted admin path); a tuple
    restricts to atoms whose parent document is in one of those spaces;
    an empty tuple counts nothing (never falls back to unfiltered).
    """
    if space_ids is None:
        rows = await store._fetchall(
            store._reader, "SELECT COUNT(*) FROM memory_atoms", ()
        )
    elif len(space_ids) == 0:
        return 0
    else:
        placeholders = ",".join("?" * len(space_ids))
        rows = await store._fetchall(
            store._reader,
            "SELECT COUNT(*) FROM memory_atoms a "
            "JOIN documents d ON d.id = a.parent_memory_id "
            f"WHERE d.space_id IN ({placeholders})",
            tuple(space_ids),
        )
    return int(rows[0][0]) if rows else 0


async def count_by_type(store: Any, *, tx: Any = None) -> dict[str, int]:
    """Return per-type atom counts."""
    rows = await store._fetchall(
        store._reader,
        "SELECT atom_type, COUNT(*) FROM memory_atoms GROUP BY atom_type",
        (),
    )
    return {str(row[0]): int(row[1]) for row in rows}


async def get_stats(store: Any, *, tx: Any = None) -> dict[str, int]:
    """Return per-status atom counts."""
    rows = await store._fetchall(
        store._reader,
        "SELECT status, COUNT(*) FROM memory_atoms GROUP BY status",
        (),
    )
    stats: dict[str, int] = {status.value: 0 for status in AtomStatus}
    for row in rows:
        stats[str(row[0])] = int(row[1])
    return stats


__all__ = [
    "insert_many",
    "get",
    "get_by_parent",
    "delete_by_parent",
    "batch_delete_by_parent",
    "count_atoms",
    "count_by_type",
    "get_stats",
]


async def sweep_decay(
    store: Any, *, now: float, limit: int = 500
) -> dict[str, int]:
    """M4 decay sweep: expire past-TTL atoms, dormancy for long-idle ones.

    Status transitions only (active -> expired / dormant); rows and FTS
    entries are kept, matching the upstream lifecycle semantics.  An
    atom is dormant when it has not been accessed for twice its TTL
    but has not passed its hard expiry.
    """
    async with _write_scope(store, None) as conn:
        rows = await store._fetchall(
            conn,
            "SELECT id, expires_at, last_accessed_at, ttl_days "
            "FROM memory_atoms WHERE status = 'active' AND ("
            "(expires_at > 0 AND expires_at <= ?) OR "
            "last_accessed_at + ttl_days * 172800.0 < ?) "
            "ORDER BY id ASC LIMIT ?",
            (float(now), float(now), int(limit)),
        )
        expired = [int(r[0]) for r in rows if r[1] and float(r[1]) <= now]
        dormant = [int(r[0]) for r in rows if int(r[0]) not in set(expired)]
        for status, ids in (("expired", expired), ("dormant", dormant)):
            if not ids:
                continue
            placeholders = ",".join("?" for _ in ids)
            await conn.execute(
                f"UPDATE memory_atoms SET status = ? WHERE id IN ({placeholders})",
                (status, *ids),
            )
    return {"expired": len(expired), "dormant": len(dormant)}
