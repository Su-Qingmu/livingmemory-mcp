"""Standalone MCP memory server (stdio).

Tools: remember / recall / search / forget / list / stats, each scoped by
``namespace`` (the standalone space_id).  A namespace only ever sees its
own memories; the legacy alias ``legacy:<umo>`` addresses graph entries
migrated from AstrBot (ADR-030, Issue #4).

Run: ``python -m livingmemory.mcp_server --db /path/to/memory.db``
Environment: ``LM_DB_PATH`` (database), ``LM_EMBEDDING_*`` (optional
OpenAI-compatible embedding provider; unset = BM25-only, ADR-016).

License: AGPL-3.0.  Source code (AGPL section 13):
https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import argparse
import asyncio
import os
import uuid
from dataclasses import asdict
from typing import Any

from livingmemory.engine.service import MemoryService
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.types import MemoryWrite, SearchSpec

SOURCE_URL = "https://github.com/Su-Qingmu/livingmemory-mcp"
DEFAULT_NAMESPACE = "default"


def _ctx(namespace: str) -> RequestContext:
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
    """Tool implementations, transport-free so tests can call them."""

    def __init__(self, service: MemoryService) -> None:
        self.service = service

    async def remember(
        self,
        text: str,
        namespace: str = DEFAULT_NAMESPACE,
        importance: float | None = None,
        topics: list[str] | None = None,
    ) -> dict[str, Any]:
        result = await self.service.writer.write(
            _ctx(namespace),
            MemoryWrite(
                text=text,
                space_id=namespace,
                importance=importance,
                topics=tuple(topics or ()),
            ),
        )
        return {
            "id": result.memory_id,
            "action": result.action,
            "graph_entries": result.graph_entries,
            "graph_degraded": result.graph_degraded,
            "vector_indexed": result.vector_indexed,
        }

    async def recall(
        self, query: str, namespace: str = DEFAULT_NAMESPACE, k: int = 5
    ) -> dict[str, Any]:
        result = await self.service.recall.recall(
            _ctx(namespace), query, k=k, space_ids=(namespace,)
        )
        return {
            "hits": [_hit(h) for h in result.hits],
            "degraded": result.degraded,
            "vector_status": result.vector_status,
        }

    async def search(
        self,
        query: str,
        namespace: str = DEFAULT_NAMESPACE,
        k: int = 5,
        routes: list[str] | None = None,
    ) -> dict[str, Any]:
        spec = SearchSpec(
            query=query,
            k=k,
            space_ids=(namespace,),
            routes=tuple(routes or ("hybrid",)),  # type: ignore[arg-type]
        )
        result = await self.service.search.search(_ctx(namespace), spec)
        return {
            "hits": [_hit(h) for h in result.hits],
            "route_stats": result.route_stats,
            "degraded": result.degraded,
            "vector_status": result.vector_status,
        }

    async def forget(
        self, memory_id: int, namespace: str = DEFAULT_NAMESPACE
    ) -> dict[str, Any]:
        changed = await self.service.writer.forget(_ctx(namespace), [memory_id])
        return {"forgotten": changed}

    async def list(
        self, namespace: str = DEFAULT_NAMESPACE, limit: int = 20
    ) -> dict[str, Any]:
        page = await self.service.search.list(
            _ctx(namespace), space_ids=(namespace,), limit=limit
        )
        return {
            "items": [_hit(h) for h in page.items],
            "next_cursor": page.next_cursor,
        }

    async def stats(self, namespace: str = DEFAULT_NAMESPACE) -> dict[str, Any]:
        stats = await self.service.search.stats(_ctx(namespace))
        health = await self.service.health()
        return {"namespace": namespace, **asdict(stats), "health": health}


def build_server(tools: MemoryTools) -> Any:
    """Build the MCPServer with the six tools registered."""
    from mcp.server import MCPServer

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
    server.tool(name="remember", description="Store a memory in a namespace.")(
        tools.remember
    )
    server.tool(name="recall", description="Recall memories relevant to a query.")(
        tools.recall
    )
    server.tool(
        name="search", description="Search memories (routes: hybrid/bm25/vector/graph)."
    )(tools.search)
    server.tool(name="forget", description="Forget a memory by id.")(tools.forget)
    server.tool(name="list", description="List recent memories in a namespace.")(
        tools.list
    )
    server.tool(name="stats", description="Memory counts and health.")(tools.stats)
    return server


async def _run(db_path: str) -> None:
    service = MemoryService.from_env(db_path)
    await service.initialize()
    try:
        server = build_server(MemoryTools(service))
        await server.run_stdio_async()
    finally:
        await service.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="LivingMemory MCP server (stdio)")
    parser.add_argument(
        "--db",
        default=os.environ.get("LM_DB_PATH", "livingmemory.db"),
        help="SQLite database path (env LM_DB_PATH)",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.db))


if __name__ == "__main__":
    main()
