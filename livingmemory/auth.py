"""Identity, tokens, grants, rate limiting and audit for the HTTP transport.

M2 implementation of ``docs/standalone/identity-and-permission.md``:

* ``lm_agents`` / ``lm_tokens`` / ``lm_grants`` / ``lm_spaces`` tables live in
  the same SQLite database as the memories.  Only the SHA-256 hash of a
  token is stored; the plaintext is returned exactly once at creation.
* :class:`AuthStore` is the ``AgentIdentityResolver`` implementation:
  unknown / malformed / revoked / disabled-agent credentials all raise
  :class:`AuthenticationError` (401) without disclosing which condition hit.
* :class:`AuthMiddleware` is a plain ASGI wrapper around the MCP SDK's
  streamable-HTTP app.  It authenticates every HTTP request (loopback
  included), checks the requested namespace against the token's grants
  (403), applies per-token rate limits (429 + ``Retry-After``), strips
  client-supplied ``agent_id`` / ``space_id`` tool arguments so forged
  identity values never take effect, and writes a JSONL audit record per
  request (never the token plaintext, never memory content).
* The resolved identity is handed to the tool layer through a contextvar;
  tools never construct identity from client input.

Note on the storage single-point rule (handoff hard constraint 3): these
are auth tables, not memory business tables, and the M2 task scope only
allows ``livingmemory/auth.py`` + ``mcp_server.py``; moving this SQL into
``livingmemory/storage/`` is a follow-up for whoever owns that layer.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from livingmemory.ports.context import AgentIdentity, SpaceGrant
from livingmemory.ports.errors import (
    AuthenticationError,
    PermissionDeniedError,
    RateLimitedError,
)

DEFAULT_REQUEST_LIMIT_PER_MIN = 60
DEFAULT_WRITE_LIMIT_PER_MIN = 20
TOKEN_PREFIX = "lm_"
READ_TOOLS = frozenset({"recall", "search", "list", "stats"})
WRITE_TOOLS = frozenset(
    {"remember", "forget", "ingest_conversation", "process_ingestion"}
)
# Client-supplied identity fields are intent at best, forgery at worst:
# they are removed before the MCP layer sees the call.
_FORGED_ARGUMENTS = ("agent_id", "agentId", "space_id", "spaceId", "token_id")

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

_current_identity: contextvars.ContextVar[AgentIdentity | None] = (
    contextvars.ContextVar("lm_current_identity", default=None)
)


def get_current_identity() -> AgentIdentity | None:
    """Identity resolved by :class:`AuthMiddleware` for this request."""
    return _current_identity.get()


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


class RateLimiter:
    """Sliding-window per-token limiter: reads 60/min, writes 20/min default.

    Limits come from the token row (via the resolved identity); ``None``
    falls back to the defaults above.  In-process only: a multi-process
    deployment would need a shared store (registered limitation).
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def check(self, identity: AgentIdentity, *, write: bool) -> None:
        kind = "write" if write else "read"
        limit = (
            identity.write_limit_per_min if write else identity.request_limit_per_min
        )
        if limit is None:
            limit = (
                DEFAULT_WRITE_LIMIT_PER_MIN if write else DEFAULT_REQUEST_LIMIT_PER_MIN
            )
        if limit <= 0:
            raise RateLimitedError(retry_after=60.0)
        now = self._clock()
        key = (identity.token_id, kind)
        with self._lock:
            window = self._hits.setdefault(key, deque())
            while window and now - window[0] >= 60.0:
                window.popleft()
            if len(window) >= limit:
                retry_after = max(1.0, 60.0 - (now - window[0]))
                raise RateLimitedError(retry_after=retry_after)
            window.append(now)


@dataclass
class AuditLog:
    """Append-only JSONL audit: one record per HTTP request.

    Records ts/agent/token/action/space/status/latency only — never the
    token plaintext and never memory content.  Pruned to 30 days every
    200 writes.
    """

    path: str | None
    _writes: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def record(
        self,
        *,
        agent_id: str | None,
        token_id: str | None,
        action: str,
        space: str | None,
        status: int,
        latency_ms: float,
    ) -> None:
        if not self.path:
            return
        entry = {
            "ts": _now_iso(),
            "agent_id": agent_id,
            "token_id": token_id,
            "action": action,
            "space": space,
            "status": status,
            "latency_ms": round(latency_ms, 3),
        }
        try:
            with self._lock:
                with Path(self.path).open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._writes += 1
                if self._writes % 200 == 0:
                    self._prune_locked()
        except OSError:
            pass  # auditing must not break the request path

    def _prune_locked(self) -> None:
        assert self.path is not None
        cutoff = (_now() - timedelta(days=30)).isoformat()
        path = Path(self.path)
        kept = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("ts", "") >= cutoff
        ]
        path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")


Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class AuthMiddleware:
    """ASGI middleware: Bearer auth + namespace grant + rate limit + audit."""

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        *,
        store: AuthStore,
        rate_limiter: RateLimiter | None = None,
        audit_log: AuditLog | None = None,
        default_namespace: str = "default",
    ) -> None:
        self.app = app
        self.store = store
        self.rate_limiter = rate_limiter or RateLimiter()
        self.audit_log = audit_log or AuditLog(None)
        self.default_namespace = default_namespace

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        action = f"{scope.get('method', '')} {scope.get('path', '')}".strip()
        space: str | None = None
        info: dict[str, str | None] = {}
        identity: AgentIdentity | None = None
        status = 500
        try:
            identity = self._authenticate(scope)
            if scope.get("path") == "/health":
                action = "health"
                status = 200
                await self._send_json(
                    send,
                    status,
                    {"ok": True, "agent_id": identity.agent_id},
                )
                return
            body, action, space = await self._prepare(scope, receive, identity, info)
            status = await self._dispatch(scope, body, identity, send)
        except AuthenticationError:
            status = 401
            await self._send_error(
                send,
                status,
                "unauthenticated",
                "missing or invalid bearer token",
                extra_headers=[(b"www-authenticate", b"Bearer")],
            )
        except PermissionDeniedError as exc:
            status = 403
            await self._send_error(send, status, "permission_denied", str(exc))
        except RateLimitedError as exc:
            status = 429
            await self._send_error(
                send,
                status,
                "rate_limited",
                "rate limit exceeded",
                extra_headers=[
                    (b"retry-after", str(int(exc.retry_after) + 1).encode())
                ],
            )
        finally:
            action = info.get("action") or action
            space = info.get("space") or space
            self.audit_log.record(
                agent_id=identity.agent_id if identity else None,
                token_id=identity.token_id if identity else None,
                action=action,
                space=space,
                status=status,
                latency_ms=(time.monotonic() - started) * 1000,
            )

    def _authenticate(self, scope: Scope) -> AgentIdentity:
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        # X-Agent-Id and friends are deliberately ignored: identity comes
        # from the token and nowhere else.
        auth = headers.get("authorization", "")
        scheme, _, credential = auth.partition(" ")
        if scheme.lower() != "bearer" or not credential.strip():
            raise AuthenticationError("missing credential")
        return self.store.resolve_sync(credential.strip())

    async def _prepare(
        self,
        scope: Scope,
        receive: Receive,
        identity: AgentIdentity,
        info: dict[str, str | None],
    ) -> tuple[bytes, str, str | None]:
        """Read the body, enforce grant + rate limit for tools/call.

        Returns the (possibly sanitized) body to replay downstream.
        """
        body = b""
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                break
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if scope.get("method") != "POST" or not body:
            return body, f"{scope.get('method', '')} {scope.get('path', '')}", None
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return body, "POST (unparsed)", None  # SDK will 400 it
        calls = payload if isinstance(payload, list) else [payload]
        action = "mcp"
        space: str | None = None
        sanitized = False
        for call in calls:
            if not isinstance(call, dict):
                continue
            method = call.get("method", "")
            if method != "tools/call":
                action = str(method or "mcp")
                continue
            params = call.get("params") or {}
            tool = str(params.get("name", ""))
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                arguments = {}
                params["arguments"] = arguments
            for forged in _FORGED_ARGUMENTS:
                if forged in arguments:
                    del arguments[forged]
                    sanitized = True
            namespace = (
                arguments.get("namespace")
                or identity.default_space_id
                or self.default_namespace
            )
            write = tool in WRITE_TOOLS
            info["action"] = f"tools/call:{tool}"
            info["space"] = str(namespace)
            self.store.authorize(
                identity, space_id=str(namespace), need="write" if write else "read"
            )
            self.rate_limiter.check(identity, write=write)
            action = f"tools/call:{tool}"
            space = str(namespace)
        if sanitized:
            body = json.dumps(payload).encode("utf-8")
            headers = [
                (k, v)
                for k, v in scope.get("headers", [])
                if k.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(body)).encode()))
            scope["headers"] = headers
        return body, action, space

    async def _dispatch(
        self, scope: Scope, body: bytes, identity: AgentIdentity, send: Send
    ) -> int:
        status = 500
        sent = False

        async def replay() -> MutableMapping[str, Any]:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def capture(message: MutableMapping[str, Any]) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 500))
            await send(message)

        token = _current_identity.set(identity)
        try:
            await self.app(scope, replay, capture)
        finally:
            _current_identity.reset(token)
        return status

    @staticmethod
    async def _send_json(send: Send, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @classmethod
    async def _send_error(
        cls,
        send: Send,
        status: int,
        code: str,
        message: str,
        *,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        body = json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            *(extra_headers or []),
        ]
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": body})
