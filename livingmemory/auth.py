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

Storage single-point rule (handoff hard constraint 3): all auth SQL
lives in ``livingmemory/storage/auth_store.py`` (P0 move); this module
keeps only the ASGI middleware, rate limiting and audit log, and
re-exports :class:`AuthStore` / :func:`hash_token` for existing callers.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import contextvars
import json
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from livingmemory.ports.context import AgentIdentity
from livingmemory.ports.errors import (
    AuthenticationError,
    PermissionDeniedError,
    RateLimitedError,
)
from livingmemory.storage.auth_store import (
    DEFAULT_REQUEST_LIMIT_PER_MIN,
    DEFAULT_WRITE_LIMIT_PER_MIN,
    TOKEN_PREFIX,
    AuthStore,
    hash_token,
)

__all__ = [
    "DEFAULT_REQUEST_LIMIT_PER_MIN",
    "DEFAULT_WRITE_LIMIT_PER_MIN",
    "READ_TOOLS",
    "TOKEN_PREFIX",
    "WRITE_TOOLS",
    "AuditLog",
    "AuthMiddleware",
    "AuthStore",
    "RateLimiter",
    "get_current_identity",
    "hash_token",
]

READ_TOOLS = frozenset({"recall", "search", "list", "stats"})
WRITE_TOOLS = frozenset(
    {"remember", "forget", "ingest_conversation", "process_ingestion"}
)
# Client-supplied identity fields are intent at best, forgery at worst:
# they are removed before the MCP layer sees the call.
_FORGED_ARGUMENTS = ("agent_id", "agentId", "space_id", "spaceId", "token_id")

_current_identity: contextvars.ContextVar[AgentIdentity | None] = (
    contextvars.ContextVar("lm_current_identity", default=None)
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def get_current_identity() -> AgentIdentity | None:
    """Identity resolved by :class:`AuthMiddleware` for this request."""
    return _current_identity.get()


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
        path = str(scope.get("path", ""))
        if (
            path == "/dashboard"
            or path.startswith("/dashboard/")
            or path
            in (
                "/setup",
                "/settings",
            )
        ):
            # Dashboard/settings are not MCP tools/call, so the grant
            # check below never sees them; the dashboard enforces
            # per-namespace grants itself, and rate limits apply here
            # (writes for POST, reads otherwise).
            self.rate_limiter.check(identity, write=scope.get("method") == "POST")
            info["action"] = f"{scope.get('method', '')} {path}"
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
