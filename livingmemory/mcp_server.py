"""Standalone MCP memory server (stdio + streamable HTTP).

Tools: remember / recall / search / forget / list / stats, each scoped by
``namespace`` (the standalone space_id).  A namespace only ever sees its
own memories; the legacy alias ``legacy:<umo>`` addresses graph entries
migrated from AstrBot (ADR-030, Issue #4).

Transports:

* ``stdio`` (default) — local trusted single-operator channel: each call
  is granted exactly the requested namespace, nothing else.  No token.
* ``http`` — MCP streamable HTTP (SDK ``streamable_http_app`` under
  uvicorn, stateless + JSON responses) behind
  :class:`livingmemory.auth.AuthMiddleware`: every request needs a
  Bearer token, the namespace must be inside the token's grants
  (read/write checked separately), per-token rate limits and a JSONL
  audit log apply.  ``GET /health`` (also authenticated) returns
  ``{"ok": true, "agent_id": ...}``.

Run::

    python -m livingmemory.mcp_server --db /path/to/memory.db
    python -m livingmemory.mcp_server --db /path/to/memory.db \
        --transport http --host 127.0.0.1 --port 8000

Admin CLI (token plaintext is printed once, only its hash is stored)::

    python -m livingmemory.mcp_server --db DB admin create-agent --agent-id A
    python -m livingmemory.mcp_server --db DB admin grant \
        --agent-id A --space shared --read --write
    python -m livingmemory.mcp_server --db DB admin create-token --agent-id A
    python -m livingmemory.mcp_server --db DB admin revoke --token-id ID
    python -m livingmemory.mcp_server --db DB admin list

``--db`` may also be given after the admin subcommand
(``admin create-token --db DB --agent-id A``).

Environment: ``LM_DB_PATH``, ``LM_TRANSPORT`` (stdio|http), ``LM_HOST``,
``LM_PORT``, ``LM_AUDIT_LOG`` (default ``<db>.audit.jsonl``),
``LM_EMBEDDING_*`` (optional OpenAI-compatible embedding provider;
unset = BM25-only, ADR-016).  CLI flags override the environment.

License: AGPL-3.0.  Source code (AGPL section 13):
https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from dataclasses import asdict
from typing import Any

from livingmemory.auth import (
    AuditLog,
    AuthMiddleware,
    AuthStore,
    RateLimiter,
    get_current_identity,
)
from livingmemory.engine.service import MemoryService
from livingmemory.multi_agent import (
    CrossDomainAudit,
    apply_template,
    full_hit,
    memory_labels,
    policy_summary,
    project_hit,
    stamp_metadata,
    visibility,
)
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.errors import AuthenticationError
from livingmemory.ports.types import MemoryWrite, SearchSpec

SOURCE_URL = "https://github.com/Su-Qingmu/livingmemory-mcp"
DEFAULT_NAMESPACE = "default"
DEFAULT_DB_PATH = "livingmemory.db"


def _resolve_db_path(
    cli_db: str | None = None,
    *,
    env: dict[str, str] | None = None,
    use_config: bool = True,
) -> str:
    """数据库路径优先级：显式 ``--db`` > ``LM_DB_PATH`` > 配置文件 > 默认。

    ``cli_db=None`` 表示命令行未给 ``--db``（parser 不再把环境变量烘进
    默认值，否则显式参数与环境来源无法区分，环境变量会反过来覆盖
    显式参数）。服务端与 admin 共用本函数，保证同一来源解析出同一库。
    配置文件仅在 CLI 与环境都未指定时参与（``LM_CONFIG`` 指定，或
    默认库同目录的 ``lm-config.json``）。
    """
    environ = os.environ if env is None else env
    if cli_db:
        return cli_db
    if environ.get("LM_DB_PATH"):
        return environ["LM_DB_PATH"]
    if use_config:
        from livingmemory.config import config_path, load_config

        cfg = load_config(config_path(DEFAULT_DB_PATH, environ))
        if cfg.get("db_path"):
            return str(cfg["db_path"])
    return DEFAULT_DB_PATH


def _cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    """显式 CLI 参数（未给为 None，不参与覆盖），供 config.resolve 标来源。"""
    cli = {
        "db_path": args.db,
        "transport": args.transport,
        "host": args.host,
        "port": args.port,
    }
    return {k: v for k, v in cli.items() if v is not None}


def _local_ctx(namespace: str) -> RequestContext:
    """Local stdio is a trusted single-operator channel: grant the one
    requested namespace read+write, nothing else (isolation by grant)."""
    identity = AgentIdentity(
        agent_id="mcp-local",
        token_id="mcp-local",
        grants=(SpaceGrant(namespace, can_read=True, can_write=True),),
        default_space_id=namespace,
    )
    return RequestContext(identity=identity, request_id=uuid.uuid4().hex)


def _hit(hit: Any) -> dict[str, Any]:
    return {
        "id": hit.memory_id,
        "text": hit.text,
        "score": hit.score,
        "namespace": hit.space_id,
        "route": hit.route,
        "created_at": hit.created_at,
        "importance": hit.importance,
        "metadata": hit.metadata,
    }


class MemoryTools:
    """Tool implementations, transport-free so tests can call them.

    Every method takes an optional ``ctx``: the HTTP path passes the
    token-resolved context (grants enforced here and again in the
    engine); ``ctx=None`` is the stdio/local-trusted path, which grants
    exactly the requested namespace.  ``namespace=None`` resolves to the
    identity's default space (HTTP) or ``"default"`` (stdio).
    """

    def __init__(
        self,
        service: MemoryService,
        db_path: str | None = None,
        auth_store: AuthStore | None = None,
    ) -> None:
        self.service = service
        self.db_path = _resolve_db_path(db_path, use_config=False)
        self._write_lock = asyncio.Lock()
        self._ingestion: Any = None
        self._auth_store = auth_store
        self._role_cache: dict[str, str] = {}
        self._cross_audit = CrossDomainAudit(self.db_path)

    @property
    def multi_agent(self) -> bool:
        return os.environ.get("LM_MULTI_AGENT", "") == "1"

    def _role(self, ctx: RequestContext) -> str:
        agent_id = ctx.identity.agent_id
        if agent_id == "mcp-local":
            return "admin"
        if agent_id not in self._role_cache:
            store = self._auth_store or AuthStore(self.db_path)
            self._role_cache[agent_id] = store.agent_role(agent_id)
        return self._role_cache[agent_id]

    def _present(
        self, ctx: RequestContext, hits: list[Any], tool: str, k: int
    ) -> list[dict[str, Any]]:
        """按域/敏感级过滤与投影；跨域调取写审计。"""
        role = self._role(ctx) if self.multi_agent else "admin"
        out: list[dict[str, Any]] = []
        for hit in hits:
            mode = visibility(role, ctx.identity.agent_id, hit)
            if mode == "hidden":
                continue
            labels = memory_labels(hit)
            cross = labels["domain"] not in (role, "shared")
            if cross and os.environ.get("LM_CROSS_DOMAIN_AUDIT", "1") != "0":
                self._cross_audit.record(
                    agent_id=ctx.identity.agent_id,
                    role=role,
                    tool=tool,
                    memory_id=hit.memory_id,
                    domain=labels["domain"],
                    sensitivity=labels["sensitivity"],
                    mode="projection" if mode == "projection" else "full",
                )
            out.append(project_hit(hit) if mode == "projection" else full_hit(hit))
            if len(out) >= k:
                break
        return out

    def _read_spaces(
        self, ctx: RequestContext, namespace: str | None
    ) -> tuple[RequestContext, tuple[str, ...]]:
        if namespace is not None or not self.multi_agent:
            ctx2, space = self._resolve(ctx, namespace, write=False)
            return ctx2, (space,)
        spaces = tuple(sorted(ctx.identity.readable_space_ids))
        if not spaces:
            ctx2, space = self._resolve(ctx, namespace, write=False)
            return ctx2, (space,)
        return ctx, spaces

    @staticmethod
    def _resolve(
        ctx: RequestContext | None, namespace: str | None, *, write: bool
    ) -> tuple[RequestContext, str]:
        if ctx is None:
            space = namespace or DEFAULT_NAMESPACE
            return _local_ctx(space), space
        space = namespace or ctx.identity.default_space_id or DEFAULT_NAMESPACE
        if write:
            ctx.check_write(space)
        else:
            ctx.check_read(space)
        return ctx, space

    async def remember(
        self,
        text: str,
        namespace: str | None = None,
        importance: float | None = None,
        topics: list[str] | None = None,
        domain: str | None = None,
        sensitivity: str | None = None,
        kind: str | None = None,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, space = self._resolve(ctx, namespace, write=True)
        role = self._role(ctx)
        metadata: dict[str, Any] = {}
        if self.multi_agent or domain or sensitivity:
            metadata = stamp_metadata(
                role=role,
                agent_id=ctx.identity.agent_id,
                text=text,
                domain=domain,
                sensitivity=sensitivity,
                kind=kind,
                title=title,
                summary=summary,
                status=status,
            )
            if metadata["lm_domain"] == "shared" and role != "admin":
                # 写 shared 域需 shared space 写权限（模板默认已发）
                ctx.check_write("shared")
        async with self._write_lock:
            result = await self.service.writer.write(
                ctx,
                MemoryWrite(
                    text=text,
                    space_id=space,
                    importance=importance,
                    topics=tuple(topics or ()),
                    metadata=metadata,
                ),
            )
        return {
            "id": result.memory_id,
            "action": result.action,
            "namespace": space,
            "agent_id": ctx.identity.agent_id,
            "graph_entries": result.graph_entries,
            "graph_degraded": result.graph_degraded,
            "vector_indexed": result.vector_indexed,
            "domain": metadata.get("lm_domain"),
            "sensitivity": metadata.get("lm_sensitivity"),
        }

    async def recall(
        self,
        query: str,
        namespace: str | None = None,
        k: int = 5,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, spaces = self._read_spaces(ctx, namespace)
        result = await self.service.recall.recall(
            ctx, query, k=min(k * 4, 20), space_ids=spaces
        )
        return {
            "hits": self._present(ctx, list(result.hits), "recall", k),
            "degraded": result.degraded,
            "vector_status": result.vector_status,
        }

    async def search(
        self,
        query: str,
        namespace: str | None = None,
        k: int = 5,
        routes: list[str] | None = None,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, spaces = self._read_spaces(ctx, namespace)
        spec = SearchSpec(
            query=query,
            k=min(k * 4, 20),
            space_ids=spaces,
            routes=tuple(routes or ("hybrid",)),  # type: ignore[arg-type]
        )
        result = await self.service.search.search(ctx, spec)
        return {
            "hits": self._present(ctx, list(result.hits), "search", k),
            "route_stats": result.route_stats,
            "degraded": result.degraded,
            "vector_status": result.vector_status,
        }

    async def forget(
        self,
        memory_id: int,
        namespace: str | None = None,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        # The engine additionally checks write grant on the memory's own
        # space, so a forged namespace cannot delete across spaces.
        ctx, _space = self._resolve(ctx, namespace, write=True)
        async with self._write_lock:
            changed = await self.service.writer.forget(ctx, [memory_id])
        return {"forgotten": changed}

    async def list(
        self,
        namespace: str | None = None,
        limit: int = 20,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, spaces = self._read_spaces(ctx, namespace)
        page = await self.service.search.list(
            ctx, space_ids=spaces, limit=min(limit * 5, 200)
        )
        return {
            "items": self._present(ctx, list(page.items), "list", limit),
            "next_cursor": page.next_cursor,
        }

    async def _worker(self) -> Any:
        if self._ingestion is None:
            from livingmemory.ingestion import IngestionWorker

            self._ingestion = IngestionWorker(self.db_path, self.service.writer)
            await self._ingestion.initialize()
        return self._ingestion

    async def ingest_conversation(
        self,
        messages: list[dict[str, Any]],
        idempotency_key: str,
        namespace: str | None = None,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, space = self._resolve(ctx, namespace, write=True)
        worker = await self._worker()
        receipt = await worker.ingest_conversation(space, messages, idempotency_key)
        return asdict(receipt)

    async def process_ingestion(
        self,
        namespace: str | None = None,
        limit: int = 10,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, space = self._resolve(ctx, namespace, write=True)
        worker = await self._worker()
        async with self._write_lock:
            report = await worker.process_pending(limit=limit)
        return asdict(report)

    async def stats(
        self,
        namespace: str | None = None,
        *,
        ctx: RequestContext | None = None,
    ) -> dict[str, Any]:
        ctx, space = self._resolve(ctx, namespace, write=False)
        # Counts are scoped to the requested namespace (A9): a token
        # granted several spaces still only sees this namespace's totals.
        stats = await self.service.search.stats(ctx, space_ids=(space,))
        health = await self.service.health()
        out = {
            "namespace": space,
            "scope": "namespace",
            **asdict(stats),
            "health": health,
        }
        if self.multi_agent:
            out["multi_agent"] = {"enabled": True, **policy_summary()}
        return out


def build_server(tools: MemoryTools, *, require_identity: bool = False) -> Any:
    """Build the MCPServer with the six tools registered.

    With ``require_identity=True`` (HTTP) the wrappers take the identity
    resolved by :class:`AuthMiddleware` from the contextvar and refuse
    to run without one — serving this server over HTTP without the
    middleware must not fall back to the trusted local grant.  The
    default (stdio) keeps the local single-namespace behaviour.
    """
    from mcp.server import MCPServer

    def _ctx() -> RequestContext | None:
        identity = get_current_identity()
        if identity is None:
            if require_identity:
                raise AuthenticationError("missing credential")
            return None
        return RequestContext(identity=identity, request_id=uuid.uuid4().hex)

    async def remember(
        text: str,
        namespace: str | None = None,
        importance: float | None = None,
        topics: list[str] | None = None,
        domain: str | None = None,
        sensitivity: str | None = None,
        kind: str | None = None,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        return await tools.remember(
            text,
            namespace,
            importance,
            topics,
            domain,
            sensitivity,
            kind,
            title,
            summary,
            status,
            ctx=_ctx(),
        )

    async def recall(
        query: str, namespace: str | None = None, k: int = 5
    ) -> dict[str, Any]:
        return await tools.recall(query, namespace, k, ctx=_ctx())

    async def search(
        query: str,
        namespace: str | None = None,
        k: int = 5,
        routes: list[str] | None = None,
    ) -> dict[str, Any]:
        return await tools.search(query, namespace, k, routes, ctx=_ctx())

    async def forget(memory_id: int, namespace: str | None = None) -> dict[str, Any]:
        return await tools.forget(memory_id, namespace, ctx=_ctx())

    async def list_memories(
        namespace: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        return await tools.list(namespace, limit, ctx=_ctx())

    async def stats(namespace: str | None = None) -> dict[str, Any]:
        return await tools.stats(namespace, ctx=_ctx())

    server = MCPServer(
        name="livingmemory-mcp",
        title="LivingMemory MCP",
        description=(
            "Long-term memory service (BM25 + graph + optional vector). "
            f"AGPL-3.0, source: {SOURCE_URL}"
        ),
        website_url=SOURCE_URL,
        version="0.1.0",
    )
    server.tool(
        name="remember",
        description="Store a memory. Multi-agent beta: domain code|chat|shared, "
        "sensitivity public|internal|secret, kind e.g. person/progress/note.",
    )(remember)
    server.tool(name="recall", description="Recall memories relevant to a query.")(
        recall
    )
    server.tool(
        name="search", description="Search memories (routes: hybrid/bm25/vector/graph)."
    )(search)
    server.tool(name="forget", description="Forget a memory by id.")(forget)
    server.tool(name="list", description="List recent memories in a namespace.")(
        list_memories
    )
    server.tool(name="stats", description="Memory counts and health.")(stats)

    async def ingest_conversation(
        messages: list[dict[str, Any]],
        idempotency_key: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return await tools.ingest_conversation(
            messages, idempotency_key, namespace, ctx=_ctx()
        )

    async def process_ingestion(
        namespace: str | None = None, limit: int = 10
    ) -> dict[str, Any]:
        return await tools.process_ingestion(namespace, limit, ctx=_ctx())

    server.tool(
        name="ingest_conversation",
        description="Queue a conversation for summary extraction (M4).",
    )(ingest_conversation)
    server.tool(
        name="process_ingestion",
        description="Run pending ingestion tasks (summary model via LM_SUMMARY_*).",
    )(process_ingestion)
    return server


def build_http_app(
    tools: MemoryTools,
    *,
    auth_store: AuthStore,
    audit_log: AuditLog | None = None,
    rate_limiter: RateLimiter | None = None,
) -> Any:
    """Streamable-HTTP ASGI app (stateless, JSON) behind auth middleware."""
    server = build_server(tools, require_identity=True)
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )
    from livingmemory.dashboard import create_dashboard_app
    from livingmemory.setup_page import SetupApp

    setup_app = SetupApp(tools.db_path)

    # Dashboard (P2 editable): the AuthMiddleware-resolved identity is
    # the authorization truth — reads need can_read, writes can_write,
    # per namespace, checked in the dashboard and again in the engine.
    # Default simple/geek mode follows lm-config.json when present.
    default_mode = "simple"
    try:
        from livingmemory.config import config_path, load_config

        default_mode = load_config(config_path(tools.db_path)).get("mode", "simple")
    except Exception:
        default_mode = "simple"
    dashboard = create_dashboard_app(
        tools.service,
        mount_path="/dashboard",
        identity_provider=get_current_identity,
        db_path=tools.db_path,
        default_mode=default_mode if default_mode in ("simple", "geek") else "simple",
    )

    async def _router(scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope.get("type") == "http" else ""
        if path == "/dashboard" or path.startswith("/dashboard/"):
            await dashboard(scope, receive, send)
        elif path in ("/setup", "/settings"):
            await setup_app(scope, receive, send)
        else:
            await app(scope, receive, send)

    authed = AuthMiddleware(
        _router,
        store=auth_store,
        rate_limiter=rate_limiter,
        audit_log=audit_log,
        default_namespace=DEFAULT_NAMESPACE,
    )

    async def _outer(scope: Any, receive: Any, send: Any) -> None:
        # 首次无配置时放行 /setup 引导页；落盘后恢复鉴权。
        from livingmemory.config import config_path

        if (
            scope.get("type") == "http"
            and scope.get("path") == "/setup"
            and not config_path(tools.db_path).exists()
        ):
            await setup_app(scope, receive, send)
            return
        await authed(scope, receive, send)

    return _outer


async def _run_stdio(db_path: str) -> None:
    service = MemoryService.from_env(db_path)
    await service.initialize()
    try:
        server = build_server(MemoryTools(service, db_path))
        await server.run_stdio_async()
    finally:
        await service.close()


async def _run_http(db_path: str, host: str, port: int) -> None:
    import uvicorn

    service = MemoryService.from_env(db_path)
    await service.initialize()
    try:
        audit_path = os.environ.get("LM_AUDIT_LOG") or (
            None if db_path == ":memory:" else f"{db_path}.audit.jsonl"
        )
        app = build_http_app(
            MemoryTools(service, db_path, auth_store=AuthStore(db_path)),
            auth_store=AuthStore(db_path),
            audit_log=AuditLog(audit_path),
        )
        config = uvicorn.Config(app, host=host, port=port, log_level="info")
        await uvicorn.Server(config).serve()
    finally:
        await service.close()


def _admin_main(args: argparse.Namespace) -> int:
    store = AuthStore(args.db)
    if args.admin_command == "create-agent":
        result: Any = store.create_agent(
            args.agent_id, args.name or "", role=args.role or ""
        )
        if args.template:
            result = {
                **result,
                **apply_template(
                    store,
                    args.agent_id,
                    args.role or "admin",
                    args.template,
                ),
            }
    elif args.admin_command == "disable-agent":
        store.disable_agent(args.agent_id)
        result = {"agent_id": args.agent_id, "status": "disabled"}
    elif args.admin_command == "create-token":
        token_id, plaintext = store.create_token(
            args.agent_id,
            label=args.label or "",
            request_limit_per_min=args.request_limit,
            write_limit_per_min=args.write_limit,
        )
        result = {
            "agent_id": args.agent_id,
            "token_id": token_id,
            "token": plaintext,
            "note": "plaintext shown once; only its SHA-256 hash is stored",
        }
    elif args.admin_command == "grant":
        result = store.grant(
            args.agent_id,
            args.space,
            can_read=args.read,
            can_write=args.write,
            space_type=args.space_type,
        )
    elif args.admin_command == "revoke":
        store.revoke_token(args.token_id)
        result = {"token_id": args.token_id, "revoked": True}
    elif args.admin_command == "list":
        result = store.list_all()
    else:  # pragma: no cover - argparse restricts the choices
        raise AssertionError(args.admin_command)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="LivingMemory MCP server (stdio / streamable HTTP)"
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite database path (overrides env LM_DB_PATH and config)",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=None,
        help="transport (env LM_TRANSPORT, default stdio)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind host (env LM_HOST, default 127.0.0.1)",
    )
    parser.add_argument(
        "--mode",
        choices=("simple", "geek"),
        default=None,
        help="首次安装模式 simple=简易 geek=极客（env LM_MODE）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP bind port (env LM_PORT, default 8000)",
    )
    sub = parser.add_subparsers(dest="command")
    admin = sub.add_parser("admin", help="manage agents/tokens/grants")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    # SUPPRESS default: only override the top-level --db when actually given.
    db_parent = argparse.ArgumentParser(add_help=False)
    db_parent.add_argument(
        "--db", default=argparse.SUPPRESS, help="SQLite database path"
    )

    create_agent = admin_sub.add_parser("create-agent", parents=[db_parent])
    create_agent.add_argument("--agent-id", required=True)
    create_agent.add_argument("--name", default="")
    create_agent.add_argument(
        "--role",
        choices=("code", "chat", "admin"),
        default=None,
        help="多 Agent 角色 code=代码 chat=聊天 admin=管理员",
    )
    create_agent.add_argument(
        "--template",
        choices=("code-pair-chat-isolated", "strict-isolation", "open-shared"),
        default=None,
        help="按模板发 grants（需配合 --role）",
    )

    disable_agent = admin_sub.add_parser("disable-agent", parents=[db_parent])
    disable_agent.add_argument("--agent-id", required=True)

    create_token = admin_sub.add_parser("create-token", parents=[db_parent])
    create_token.add_argument("--agent-id", required=True)
    create_token.add_argument("--label", default="")
    create_token.add_argument("--request-limit", type=int, default=60)
    create_token.add_argument("--write-limit", type=int, default=20)

    grant = admin_sub.add_parser("grant", parents=[db_parent])
    grant.add_argument("--agent-id", required=True)
    grant.add_argument("--space", required=True)
    grant.add_argument("--read", action=argparse.BooleanOptionalAction, default=True)
    grant.add_argument("--write", action=argparse.BooleanOptionalAction, default=False)
    grant.add_argument(
        "--space-type", choices=("shared", "private", "session"), default="shared"
    )

    revoke = admin_sub.add_parser("revoke", parents=[db_parent])
    revoke.add_argument("--token-id", required=True)

    admin_sub.add_parser("list", parents=[db_parent])

    setup = sub.add_parser("setup", help="首次安装向导（简易/极客）")
    # SUPPRESS default: 不覆盖顶层 --mode（同 --db 的处理），
    # 否则 `--mode geek setup` 会被子命令默认值抹掉、环境变量反超。
    setup.add_argument(
        "--mode", choices=("simple", "geek"), default=argparse.SUPPRESS
    )
    setup.add_argument(
        "--non-interactive",
        action="store_true",
        help="非交互：用默认值/环境变量直接落配置",
    )

    config = sub.add_parser("config", help="查看/修改配置与模式")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_sub.add_parser("show", parents=[db_parent])
    set_cmd = config_sub.add_parser("set", parents=[db_parent])
    set_cmd.add_argument("key")
    set_cmd.add_argument("value")
    set_cmd.add_argument("--yes", action="store_true", help="确认危险参数改动")
    mode_cmd = config_sub.add_parser("mode", parents=[db_parent])
    mode_cmd.add_argument("mode", choices=("simple", "geek"))
    return parser


def _config_main(args: argparse.Namespace) -> int:
    from livingmemory.config import (
        FIELD_BY_KEY,
        MODE_LABELS,
        ConfigError,
        config_path,
        dangerous_changes,
        ensure_config,
        load_config,
        resolve,
        save_config,
    )

    # 配置文件位置按显式 --db > LM_DB_PATH > 默认定位；真正打开的库
    # 再按同一优先级（含配置文件 db_path）解析，与服务端/admin 一致。
    preliminary_db = _resolve_db_path(args.db, use_config=False)
    path = config_path(preliminary_db)
    try:
        if args.command == "setup":
            ensure_config(
                preliminary_db,
                mode=args.mode or os.environ.get("LM_MODE"),
                interactive=not args.non_interactive and sys.stdin.isatty(),
                cli=_cli_overrides(args),
            )
            # 已有配置时 setup 显式重跑向导
            if path.exists() and args.mode:
                current = load_config(path)
                current["mode"] = args.mode
                save_config(path, current)
            print(f"配置文件：{path}")
            cfg = load_config(path)
            if cfg.get("transport") == "http":
                store = AuthStore(_resolve_db_path(args.db))
                try:
                    store.create_agent("admin", "管理员")
                    store.grant("admin", "default", can_read=True, can_write=True)
                    token_id, plaintext = store.create_token("admin", label="setup")
                    print(f"管理员 token（只显示一次，请保存）：{plaintext}")
                    print(
                        f"token_id={token_id}，吊销：admin revoke --token-id {token_id}"
                    )
                except ValueError:
                    print(
                        "管理员 agent 已存在，未重复生成 token；"
                        "需要新 token 用 admin create-token。"
                    )
            return 0
        if args.config_command == "show":
            resolved = resolve(preliminary_db, cli=_cli_overrides(args))
            print(f"配置文件：{path}")
            print(
                f"模式：{MODE_LABELS[resolved['mode']['value']]}"
                f"（{resolved['mode']['source']}）"
            )
            for key, item in resolved.items():
                if key in ("mode", "_config_path"):
                    continue
                f = FIELD_BY_KEY[key]
                shown = "***" if f.kind == "secret" and item["value"] else item["value"]
                mark = " ⚠" if f.danger else ""
                print(
                    f"{f.group} {f.label}({key}) = {shown!r} [{item['source']}]{mark}"
                )
            return 0
        current = load_config(path)
        if args.config_command == "mode":
            current["mode"] = args.mode
            save_config(path, current)
            print(f"已切换为{MODE_LABELS[args.mode]}，已有配置值保留。")
            return 0
        # set
        if args.key not in FIELD_BY_KEY:
            print(
                f"未知配置项 {args.key}，用 config show 查看合法项。", file=sys.stderr
            )
            return 2
        new = dict(current)
        new.setdefault("mode", "simple")
        new[args.key] = args.value
        changes = dangerous_changes(current, new)
        if changes and not args.yes:
            for f, old, new_v in changes:
                print(
                    f"⚠ 重要参数「{f.label}」{old!r} -> {new_v!r}：{f.danger}",
                    file=sys.stderr,
                )
            print("确认改动请加 --yes。", file=sys.stderr)
            return 2
        save_config(path, new)
        print(f"已保存 {args.key}（旧配置备份 {path}.bak，重启生效）")
        return 0
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command in ("setup", "config"):
        return _config_main(args)
    if args.command == "admin":
        try:
            args.db = _resolve_db_path(args.db)
            return _admin_main(args)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    # 首次运行向导（已有部署不打扰）+ 配置文件注入环境。
    # 优先级统一为显式 CLI > 环境变量 > 配置文件 > 默认值：
    # 配置文件位置按显式 --db / LM_DB_PATH / 默认定位，打开的库
    # 用 _resolve_db_path 解析，环境变量不再回写覆盖显式 --db。
    from livingmemory.config import (
        ConfigError,
        apply_to_env,
        ensure_config,
        resolve,
    )

    preliminary_db = _resolve_db_path(args.db, use_config=False)
    try:
        ensure_config(
            preliminary_db,
            mode=args.mode or os.environ.get("LM_MODE"),
            cli=_cli_overrides(args),
        )
        db_path = _resolve_db_path(args.db)
        apply_to_env(resolve(preliminary_db, cli=_cli_overrides(args)))
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    args.db = db_path
    transport = args.transport or os.environ.get("LM_TRANSPORT", "stdio")
    if transport == "streamable-http":
        transport = "http"
    if transport not in ("stdio", "http"):
        parser.error(f"invalid transport {transport!r} (stdio|http)")
    if transport == "http":
        host = args.host or os.environ.get("LM_HOST", "127.0.0.1")
        port = args.port or int(os.environ.get("LM_PORT", "8000"))
        asyncio.run(_run_http(args.db, host, port))
    else:
        asyncio.run(_run_stdio(args.db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
