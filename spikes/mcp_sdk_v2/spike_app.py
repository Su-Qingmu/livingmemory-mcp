"""LivingMemory M1 MCP SDK v2 (mcp==2.3.0) spike application.

SPIKE ONLY -- this is not the production MCP server. It exists to prove, with
runnable code, the SDK v2 API shape, Streamable HTTP mounting, Bearer-token
authentication, DNS-rebinding (Origin/Host) validation, and coexistence with
the REST external API on one ASGI process/port.

Run through `run_server.py` (HTTP modes) or `verify.py` (full validation).
"""

from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

SPIKE_TOKEN_ENV = "LM_SPIKE_TOKEN"
DEFAULT_TOKEN = "spike-secret-token"
MCP_PATH = "/mcp"
REST_PREFIX = "/page/external"

# Loopback only. The SDK wildcard-port form (http://127.0.0.1:*) accepts any
# port on loopback; M3 should decide whether to pin exact origins instead.
DEFAULT_ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
DEFAULT_ALLOWED_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]


def configured_token() -> str:
    """Shared-secret token from the environment (spike parity with upstream api_key)."""
    return os.environ.get(SPIKE_TOKEN_ENV, DEFAULT_TOKEN)


# ==================== MCP tools (spike stubs) ====================


def build_mcp_server() -> MCPServer:
    """Build the minimal MCPServer with the two spike tools."""
    server = MCPServer(
        name="livingmemory-spike",
        instructions="Spike-only stub for LivingMemory M1 MCP SDK v2 validation.",
        version="0.0.1",
    )

    @server.tool()
    async def search_memory(query: str, k: int = 5) -> dict[str, Any]:
        """Search long-term memories (spike stub, returns canned degraded results)."""
        query = str(query).strip()
        if not query:
            raise ValueError("query must not be empty")
        k = max(1, min(int(k), 20))
        return {
            "query": query,
            "k": k,
            "degraded": True,
            "vector": "disabled",
            "hits": [
                {
                    "memory_id": f"mem-{i + 1}",
                    "score": round(1.0 - i * 0.1, 2),
                    "excerpt": f"[spike stub] {query}",
                }
                for i in range(min(k, 3))
            ],
        }

    @server.tool()
    async def health_check() -> dict[str, Any]:
        """Report spike server health (always degraded: no storage, vector disabled)."""
        return {
            "status": "ok",
            "service": "livingmemory-spike",
            "storage": "stub",
            "vector": "disabled",
            "sdk": "mcp",
        }

    return server


# ==================== Transport security ====================


def local_transport_security(
    allowed_origins: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
) -> TransportSecuritySettings:
    """Explicit DNS-rebinding protection settings (SDK 2.3.0 built-in check)."""
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_hosts or DEFAULT_ALLOWED_HOSTS),
        allowed_origins=list(allowed_origins or DEFAULT_ALLOWED_ORIGINS),
    )


# ==================== Bearer token middleware ====================


class BearerTokenMiddleware:
    """Pure-ASGI shared-secret Bearer gate (SDK 2.3.0 built-in auth is OAuth-shaped).

    Returns 401 JSON + WWW-Authenticate for protected paths when the
    Authorization header is missing or does not match the configured token.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str,
        protected_prefixes: tuple[str, ...] = (MCP_PATH,),
    ) -> None:
        self.app = app
        self.token = token
        self.protected_prefixes = tuple(
            p.rstrip("/") or "/" for p in protected_prefixes
        )

    def _is_protected(self, path: str) -> bool:
        normalized = path.rstrip("/") or "/"
        return any(
            normalized == prefix or normalized.startswith(prefix + "/")
            for prefix in self.protected_prefixes
        )

    def _authorized(self, authorization: str | None) -> bool:
        if not authorization:
            return False
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() != "bearer" or not value:
            return False
        return hmac.compare_digest(
            value.strip().encode("utf-8"), self.token.encode("utf-8")
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self._is_protected(scope.get("path", "")):
            headers = {k.lower(): v for k, v in scope["headers"]}
            raw = headers.get(b"authorization", b"").decode("latin-1")
            if not self._authorized(raw):
                response = JSONResponse(
                    {
                        "error": "unauthorized",
                        "message": "Missing or invalid Bearer token",
                    },
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="livingmemory-mcp"'},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ==================== ASGI app builders ====================


def build_mcp_only_app(
    *,
    token: str | None = None,
    stateless_http: bool = True,
    json_response: bool = True,
    transport_security: TransportSecuritySettings | None = None,
) -> Starlette:
    """MCP Streamable HTTP endpoint only (on its own port), guarded by Bearer auth."""
    token = token or configured_token()
    server = build_mcp_server()
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=json_response,
        stateless_http=stateless_http,
        transport_security=transport_security or local_transport_security(),
        host="127.0.0.1",
    )
    app.add_middleware(
        BearerTokenMiddleware, token=token, protected_prefixes=(MCP_PATH,)
    )
    return app


def build_unified_app(
    *,
    token: str | None = None,
    stateless_http: bool = True,
    json_response: bool = True,
    transport_security: TransportSecuritySettings | None = None,
) -> Starlette:
    """One ASGI app on one port: REST `/page/external/*` stub + MCP at `/mcp`.

    The MCP sub-app from `streamable_http_app()` is reused by copying its
    routes into this app (so the `/mcp` path matches without a Mount prefix
    strip) and entering its lifespan explicitly in the parent lifespan (mounting
    a Starlette sub-app does not run the sub-app lifespan).
    """
    token = token or configured_token()
    server = build_mcp_server()
    mcp_app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=json_response,
        stateless_http=stateless_http,
        transport_security=transport_security or local_transport_security(),
        host="127.0.0.1",
    )

    async def rest_health(request: Request) -> JSONResponse:
        # Mirrors GET /page/external/health from upstream core/external_api_server.py
        return JSONResponse(
            {"status": "ok", "service": "livingmemory-rest-stub", "vector": "disabled"}
        )

    async def rest_recall(request: Request) -> JSONResponse:
        # Mirrors POST /page/external/recall minimal shape
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {
                    "status": "error",
                    "code": "invalid_request",
                    "message": "Body must be JSON",
                },
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {
                    "status": "error",
                    "code": "invalid_request",
                    "message": "Body must be an object",
                },
                status_code=400,
            )
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse(
                {
                    "status": "error",
                    "code": "invalid_request",
                    "message": "query must not be empty",
                },
                status_code=400,
            )
        return JSONResponse(
            {"status": "ok", "query": query, "degraded": True, "results": []}
        )

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    routes = [
        Route(REST_PREFIX + "/health", rest_health, methods=["GET"]),
        Route(REST_PREFIX + "/recall", rest_recall, methods=["POST"]),
        *mcp_app.routes,
    ]
    middleware = [
        Middleware(
            BearerTokenMiddleware,
            token=token,
            protected_prefixes=(MCP_PATH, REST_PREFIX),
        )
    ]
    return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
