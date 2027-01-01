"""Cross-domain audit persistence (storage layer).

Moved verbatim from ``livingmemory/multi_agent.py`` in the P0
productization pass so that all SQL lives under
``livingmemory/storage/**`` (handoff hard constraint 3).  Behaviour is
unchanged: audit failures never block the read path, and no memory
content is recorded.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lm_cross_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL,
    memory_id INTEGER NOT NULL,
    domain TEXT NOT NULL,
    sensitivity TEXT NOT NULL,
    mode TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lm_cross_audit_ts ON lm_cross_audit(ts);
"""


class CrossDomainAudit:
    """跨域调取审计：谁、何时、调了哪条、投影还是原文。不记内容。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        if db_path != ":memory:":
            with self._lock, self._connect() as conn:
                conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def record(
        self,
        *,
        agent_id: str,
        role: str | None,
        tool: str,
        memory_id: int,
        domain: str,
        sensitivity: str,
        mode: str,
    ) -> None:
        if self.db_path == ":memory:":
            return
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    "INSERT INTO lm_cross_audit"
                    "(ts, agent_id, role, tool, memory_id, domain, sensitivity, mode)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        datetime.now(timezone.utc).isoformat(),
                        agent_id,
                        role or "",
                        tool,
                        int(memory_id),
                        domain,
                        sensitivity,
                        mode,
                    ),
                )
        except sqlite3.Error:
            pass  # 审计失败不阻断读取路径（与 AuditLog 同口径）

    def list_recent(self, limit: int = 100) -> list[dict[str, Any]]:
        if self.db_path == ":memory:":
            return []
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            rows = conn.execute(
                "SELECT ts, agent_id, role, tool, memory_id, domain,"
                " sensitivity, mode FROM lm_cross_audit ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(r) for r in rows]
