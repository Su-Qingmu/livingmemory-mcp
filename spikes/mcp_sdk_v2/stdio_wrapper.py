"""SDK-backed stdio thin-proxy spike (option 2 for section 4).

Uses mcp==2.3.0 MCPServer over stdio and forwards each tool call over HTTP to
the authoritative LivingMemory REST service (here: the spike unified/split
REST stub at /page/external/*). Compared with the upstream zero-dependency
scripts/memory_mcp_server.py, this variant delegates protocol handling to the
SDK but adds the mcp dependency to the client machine.

Env:
  LM_SPIKE_REST_BASE  e.g. http://127.0.0.1:7801   (no /page/external suffix)
  LM_SPIKE_TOKEN      shared-secret Bearer token

stdout is reserved for MCP JSON-RPC (the SDK handles that); diagnostics -> stderr.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

from mcp.server.mcpserver import MCPServer

REST_PREFIX = "/page/external"
HTTP_TIMEOUT_SECONDS = 15.0


def _log(message: str) -> None:
    print(f"[livingmemory-stdio-spike] {message}", file=sys.stderr, flush=True)


def _api_request(
    method: str, path: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    base = os.environ.get("LM_SPIKE_REST_BASE", "").strip().rstrip("/")
    if not base:
        raise RuntimeError("LM_SPIKE_REST_BASE is not set")
    token = os.environ.get("LM_SPIKE_TOKEN", "").strip()
    if not token:
        raise RuntimeError("LM_SPIKE_TOKEN is not set")
    url = base + REST_PREFIX + path
    data = None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"REST {method} {path} failed: HTTP {exc.code} {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Cannot reach authoritative REST API at {url}: {exc.reason}"
        ) from exc
    parsed = json.loads(body or "{}")
    if not isinstance(parsed, dict):
        raise RuntimeError("REST API returned a non-object payload")
    if parsed.get("status") == "error":
        raise RuntimeError(str(parsed.get("message") or "REST API error"))
    return parsed


server = MCPServer(
    name="livingmemory-stdio-spike",
    instructions="Spike stdio thin proxy forwarding to the authoritative HTTP API.",
    version="0.0.1",
)


@server.tool()
async def search_memory(query: str, k: int = 5) -> str:
    """Search long-term memories via the authoritative HTTP API (stdio proxy stub)."""
    payload = await asyncio.to_thread(
        _api_request, "POST", "/recall", {"query": str(query), "k": int(k)}
    )
    return json.dumps(payload, ensure_ascii=False)


@server.tool()
async def health_check() -> str:
    """Report health via the authoritative HTTP API (stdio proxy stub)."""
    payload = await asyncio.to_thread(_api_request, "GET", "/health")
    return json.dumps(payload, ensure_ascii=False)


if __name__ == "__main__":
    _log("starting stdio thin proxy (SDK MCPServer.run(transport='stdio'))")
    server.run()
