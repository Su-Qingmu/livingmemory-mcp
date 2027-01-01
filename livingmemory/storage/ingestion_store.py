"""Ingestion queue persistence: tasks + summary usage (storage layer).

Moved from ``livingmemory/ingestion.py`` in the P0 productization pass
so that all SQL lives under ``livingmemory/storage/**`` (handoff hard
constraint 3).  Behaviour is unchanged: same tables, same transactions
(short sync transactions, never held across an await), same recovery
and daily-limit accounting.  The worker in ``livingmemory/ingestion.py``
keeps validation, extraction and memory writing; this store only owns
the two bookkeeping tables and returns plain dicts.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

TASK_STATES = ("pending", "running", "done", "failed")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lm_ingestion_tasks (
    task_id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    messages_json TEXT NOT NULL,
    session_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    extracted_json TEXT,
    result_json TEXT,
    last_error TEXT,
    deferred_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL,
    UNIQUE (namespace, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_lm_ingestion_tasks_status
    ON lm_ingestion_tasks (status, created_at);
CREATE TABLE IF NOT EXISTS lm_summary_usage (
    day TEXT PRIMARY KEY,
    calls INTEGER NOT NULL DEFAULT 0
);
"""

# Columns a caller may update through update_task (worker bookkeeping).
_UPDATABLE = frozenset(
    {
        "status",
        "attempts",
        "extracted_json",
        "result_json",
        "last_error",
        "deferred_reason",
        "completed_at",
    }
)


class IngestionStore:
    """SQLite bookkeeping for the ingestion worker (same db file)."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        # Autocommit: single statements land immediately; multi-statement
        # critical sections use explicit BEGIN IMMEDIATE / COMMIT below.
        conn = sqlite3.connect(self._db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(_SCHEMA)

    def initialize(self, now: float) -> int:
        """Create tables; reset tasks a previous process left running."""
        with self._db() as conn:
            self._ensure_schema(conn)
            cursor = conn.execute(
                "UPDATE lm_ingestion_tasks SET status='pending', updated_at=? "
                "WHERE status='running'",
                (now,),
            )
            return cursor.rowcount

    def _recover_stale(
        self, conn: sqlite3.Connection, now: float, running_timeout: float
    ) -> int:
        cursor = conn.execute(
            "UPDATE lm_ingestion_tasks SET status='pending', updated_at=? "
            "WHERE status='running' AND updated_at < ?",
            (now, now - running_timeout),
        )
        return cursor.rowcount

    def queue_task(
        self,
        *,
        task_id: str,
        namespace: str,
        idempotency_key: str,
        payload_hash: str,
        messages_json: str,
        session_id: str | None,
        now: float,
    ) -> dict[str, Any] | None:
        """Insert a pending task; return the existing row on duplicate.

        None means the task was inserted.  A dict means
        ``(namespace, idempotency_key)`` already existed (the caller
        compares payload hashes and decides duplicate vs conflict).
        """
        with self._db() as conn:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT task_id, status, payload_hash FROM lm_ingestion_tasks "
                "WHERE namespace=? AND idempotency_key=?",
                (namespace, idempotency_key),
            ).fetchone()
            if row is not None:
                conn.execute("COMMIT")
                return dict(row)
            conn.execute(
                "INSERT INTO lm_ingestion_tasks (task_id, namespace, "
                "idempotency_key, payload_hash, messages_json, session_id, "
                "status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    task_id,
                    namespace,
                    idempotency_key,
                    payload_hash,
                    messages_json,
                    session_id,
                    now,
                    now,
                ),
            )
            conn.execute("COMMIT")
        return None

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._db() as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM lm_ingestion_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def claim_next(
        self, exclude: set[str], now: float, running_timeout: float
    ) -> dict[str, Any] | None:
        """Atomically claim the oldest pending task (pending -> running)."""
        with self._db() as conn:
            self._ensure_schema(conn)
            self._recover_stale(conn, now, running_timeout)
            conn.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in exclude)
            sql = (
                "SELECT * FROM lm_ingestion_tasks WHERE status='pending' "
                + (f"AND task_id NOT IN ({placeholders}) " if exclude else "")
                + "ORDER BY created_at, task_id LIMIT 1"
            )
            row = conn.execute(sql, tuple(exclude)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            conn.execute(
                "UPDATE lm_ingestion_tasks SET status='running', "
                "attempts=attempts+1, deferred_reason=NULL, updated_at=? "
                "WHERE task_id=? AND status='pending'",
                (now, row["task_id"]),
            )
            claimed = conn.execute(
                "SELECT * FROM lm_ingestion_tasks WHERE task_id=?",
                (row["task_id"],),
            ).fetchone()
            conn.execute("COMMIT")
            return dict(claimed) if claimed is not None else None

    def _calls_today(self, conn: sqlite3.Connection, today: str) -> int:
        row = conn.execute(
            "SELECT calls FROM lm_summary_usage WHERE day=?", (today,)
        ).fetchone()
        return int(row["calls"]) if row is not None else 0

    def reserve_summary_call(
        self, today: str, daily_limit: int | None
    ) -> bool:
        """Atomically count one summarizer call against today's limit."""
        if daily_limit is None:
            with self._db() as conn:
                self._ensure_schema(conn)
                conn.execute(
                    "INSERT INTO lm_summary_usage (day, calls) VALUES (?, 1) "
                    "ON CONFLICT(day) DO UPDATE SET calls=calls+1",
                    (today,),
                )
            return True
        with self._db() as conn:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            if self._calls_today(conn, today) >= daily_limit:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                "INSERT INTO lm_summary_usage (day, calls) VALUES (?, 1) "
                "ON CONFLICT(day) DO UPDATE SET calls=calls+1",
                (today,),
            )
            conn.execute("COMMIT")
            return True

    def update_task(self, task_id: str, now: float, **fields: Any) -> None:
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"unknown ingestion task fields: {sorted(unknown)}")
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self._db() as conn:
            self._ensure_schema(conn)
            conn.execute(
                f"UPDATE lm_ingestion_tasks SET {assignments}, updated_at=? "
                "WHERE task_id=?",
                (*fields.values(), now, task_id),
            )

    def mark_pending_deferred(self, reason: str, now: float) -> int:
        with self._db() as conn:
            self._ensure_schema(conn)
            cursor = conn.execute(
                "UPDATE lm_ingestion_tasks SET "
                "deferred_reason=?, updated_at=? "
                "WHERE status='pending'",
                (reason, now),
            )
            return cursor.rowcount

    def health(self, today: str) -> tuple[dict[str, int], int]:
        """(task counts by status, summary calls today)."""
        with self._db() as conn:
            self._ensure_schema(conn)
            counts = dict.fromkeys(TASK_STATES, 0)
            for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM lm_ingestion_tasks GROUP BY status"
            ):
                counts[row["status"]] = int(row["n"])
            calls_today = self._calls_today(conn, today)
        return counts, calls_today
