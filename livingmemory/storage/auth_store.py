"""Auth persistence: agents / spaces / tokens / grants (storage layer).

Moved verbatim from ``livingmemory/auth.py`` in the P0 productization
pass so that all SQL lives under ``livingmemory/storage/**`` (handoff
hard constraint 3).  Behaviour is unchanged: only the SHA-256 hash of a
token is stored, plaintext is returned exactly once at creation, and
unknown / malformed / revoked / disabled-agent credentials all raise
:class:`AuthenticationError` without disclosing which condition hit.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from livingmemory.ports.context import AgentIdentity, SpaceGrant
from livingmemory.ports.errors import AuthenticationError, PermissionDeniedError

DEFAULT_REQUEST_LIMIT_PER_MIN = 60
DEFAULT_WRITE_LIMIT_PER_MIN = 20
TOKEN_PREFIX = "lm_"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lm_agents (
    agent_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    role TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lm_spaces (
    space_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'shared',
    owner_agent_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lm_tokens (
    token_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES lm_agents(agent_id),
    key_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    request_limit_per_min INTEGER NOT NULL DEFAULT 60,
    write_limit_per_min INTEGER NOT NULL DEFAULT 20,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS lm_grants (
    agent_id TEXT NOT NULL REFERENCES lm_agents(agent_id),
    space_id TEXT NOT NULL,
    can_read INTEGER NOT NULL DEFAULT 0,
    can_write INTEGER NOT NULL DEFAULT 0,
    space_type TEXT NOT NULL DEFAULT 'shared',
    granted_by TEXT NOT NULL DEFAULT 'admin-cli',
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent_id, space_id)
);
CREATE INDEX IF NOT EXISTS idx_lm_tokens_key_hash ON lm_tokens(key_hash);
CREATE INDEX IF NOT EXISTS idx_lm_grants_agent ON lm_grants(agent_id);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def hash_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


class AuthStore:
    """SQLite-backed agents/tokens/grants store + identity resolver."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self.ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def ensure_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(lm_agents)")}
            if "role" not in cols:  # 多 Agent beta：旧库补角色列
                conn.execute(
                    "ALTER TABLE lm_agents ADD COLUMN role TEXT NOT NULL DEFAULT ''"
                )

    # -- admin operations --------------------------------------------------
    def create_agent(
        self, agent_id: str, name: str = "", role: str = ""
    ) -> dict[str, Any]:
        if not agent_id.strip():
            raise ValueError("agent_id must not be blank")
        if role not in ("", "code", "chat", "admin"):
            raise ValueError(f"invalid role {role!r} (code|chat|admin)")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO lm_agents(agent_id, name, status, role, created_at)"
                " VALUES (?, ?, 'active', ?, ?)"
                " ON CONFLICT(agent_id) DO UPDATE SET name = excluded.name,"
                " role = excluded.role",
                (agent_id, name, role, _now_iso()),
            )
        return {"agent_id": agent_id, "name": name, "status": "active", "role": role}

    def agent_role(self, agent_id: str) -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT role FROM lm_agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
        return str(row[0]) if row else ""

    def disable_agent(self, agent_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE lm_agents SET status = 'disabled' WHERE agent_id = ?",
                (agent_id,),
            )

    def create_token(
        self,
        agent_id: str,
        *,
        label: str = "",
        request_limit_per_min: int = DEFAULT_REQUEST_LIMIT_PER_MIN,
        write_limit_per_min: int = DEFAULT_WRITE_LIMIT_PER_MIN,
    ) -> tuple[str, str]:
        """Create a token; returns ``(token_id, plaintext)``.

        The plaintext is returned here and nowhere else: only its SHA-256
        hash is persisted.
        """
        plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
        token_id = uuid.uuid4().hex
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM lm_agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown agent {agent_id!r}; create it first")
            conn.execute(
                "INSERT INTO lm_tokens(token_id, agent_id, key_hash, label,"
                " request_limit_per_min, write_limit_per_min, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    token_id,
                    agent_id,
                    hash_token(plaintext),
                    label,
                    int(request_limit_per_min),
                    int(write_limit_per_min),
                    _now_iso(),
                ),
            )
        return token_id, plaintext

    def grant(
        self,
        agent_id: str,
        space_id: str,
        *,
        can_read: bool = True,
        can_write: bool = False,
        space_type: str = "shared",
        granted_by: str = "admin-cli",
    ) -> dict[str, Any]:
        if space_type not in ("shared", "private", "session"):
            raise ValueError(f"invalid space_type {space_type!r}")
        owner = agent_id if space_type == "private" else None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM lm_agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown agent {agent_id!r}; create it first")
            conn.execute(
                "INSERT INTO lm_spaces(space_id, type, owner_agent_id, created_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(space_id) DO NOTHING",
                (space_id, space_type, owner, _now_iso()),
            )
            conn.execute(
                "INSERT INTO lm_grants(agent_id, space_id, can_read, can_write,"
                " space_type, granted_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(agent_id, space_id) DO UPDATE SET"
                " can_read = excluded.can_read, can_write = excluded.can_write,"
                " space_type = excluded.space_type,"
                " granted_by = excluded.granted_by",
                (
                    agent_id,
                    space_id,
                    int(can_read),
                    int(can_write),
                    space_type,
                    granted_by,
                    _now_iso(),
                ),
            )
        return {
            "agent_id": agent_id,
            "space_id": space_id,
            "can_read": can_read,
            "can_write": can_write,
            "space_type": space_type,
        }

    def revoke_token(self, token_id: str) -> None:
        """Idempotent: revoking an unknown/revoked token is a no-op."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE lm_tokens SET revoked_at = ?"
                " WHERE token_id = ? AND revoked_at IS NULL",
                (_now_iso(), token_id),
            )

    async def revoke(self, token_id: str) -> None:
        self.revoke_token(token_id)

    def list_all(self) -> dict[str, Any]:
        """Agents/tokens/grants for the admin CLI.  No hashes, no plaintext."""
        with self._lock, self._connect() as conn:
            agents = [
                dict(r)
                for r in conn.execute(
                    "SELECT agent_id, name, status, role, created_at FROM lm_agents"
                    " ORDER BY agent_id"
                )
            ]
            tokens = [
                dict(r)
                for r in conn.execute(
                    "SELECT token_id, agent_id, label, request_limit_per_min,"
                    " write_limit_per_min, created_at, revoked_at, last_used_at"
                    " FROM lm_tokens ORDER BY created_at"
                )
            ]
            grants = [
                {
                    **dict(r),
                    "can_read": bool(r["can_read"]),
                    "can_write": bool(r["can_write"]),
                }
                for r in conn.execute(
                    "SELECT agent_id, space_id, can_read, can_write, space_type,"
                    " granted_by, created_at FROM lm_grants"
                    " ORDER BY agent_id, space_id"
                )
            ]
        return {"agents": agents, "tokens": tokens, "grants": grants}

    # -- AgentIdentityResolver ---------------------------------------------
    def resolve_sync(self, credential: str) -> AgentIdentity:
        if not credential or not credential.strip():
            raise AuthenticationError("missing credential")
        digest = hash_token(credential.strip())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT t.token_id, t.agent_id, t.key_hash, t.revoked_at,"
                " t.request_limit_per_min, t.write_limit_per_min,"
                " t.last_used_at, a.status AS agent_status"
                " FROM lm_tokens t JOIN lm_agents a ON a.agent_id = t.agent_id"
                " WHERE t.key_hash = ?",
                (digest,),
            ).fetchone()
            if (
                row is None
                or not hmac.compare_digest(row["key_hash"], digest)
                or row["revoked_at"] is not None
                or row["agent_status"] != "active"
            ):
                raise AuthenticationError("invalid credential")
            grant_rows = conn.execute(
                "SELECT space_id, can_read, can_write, space_type FROM lm_grants"
                " WHERE agent_id = ? ORDER BY created_at, space_id",
                (row["agent_id"],),
            ).fetchall()
            self._touch_last_used(conn, row["token_id"], row["last_used_at"])
        grants = tuple(
            SpaceGrant(
                space_id=r["space_id"],
                can_read=bool(r["can_read"]),
                can_write=bool(r["can_write"]),
                space_type=r["space_type"],
            )
            for r in grant_rows
        )
        return AgentIdentity(
            agent_id=row["agent_id"],
            token_id=row["token_id"],
            grants=grants,
            default_space_id=grants[0].space_id if grants else None,
            request_limit_per_min=row["request_limit_per_min"],
            write_limit_per_min=row["write_limit_per_min"],
            status=row["agent_status"],
        )

    @staticmethod
    def _touch_last_used(
        conn: sqlite3.Connection, token_id: str, last_used_at: str | None
    ) -> None:
        """Best-effort last_used_at, throttled to one write per minute."""
        try:
            if last_used_at:
                previous = datetime.fromisoformat(last_used_at)
                if _now() - previous < timedelta(seconds=60):
                    return
            conn.execute(
                "UPDATE lm_tokens SET last_used_at = ? WHERE token_id = ?",
                (_now_iso(), token_id),
            )
        except Exception:  # noqa: BLE001 - must not fail resolution
            pass

    async def resolve(self, credential: str) -> AgentIdentity:
        return self.resolve_sync(credential)

    def authorize(
        self, identity: AgentIdentity, *, space_id: str, need: str
    ) -> SpaceGrant:
        grant = identity.grant_for(space_id)
        allowed = grant is not None and (
            grant.can_write if need == "write" else grant.can_read
        )
        if not allowed:
            raise PermissionDeniedError(f"no {need} grant for space {space_id!r}")
        return grant
