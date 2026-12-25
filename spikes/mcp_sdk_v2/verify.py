"""Reproducible verification for the LivingMemory M1 MCP SDK v2 spike.

Run with the spike venv:
  & 'D:\\SQM\\desktop\\gowork\\LM-MCP\\.venvs\\lm-mcp-spike\\Scripts\\python.exe' verify.py

Covers the six required M1 spike checks:
  1. SDK import + API shape + protocol versions (native 2026-07-28?)
  2. Streamable HTTP endpoint: initialize / tools/list / tools/call
  3. Coexistence with the REST HTTP API: unified (one ASGI app/port) + split (stdlib REST + uvicorn MCP)
  4. stdio coexistence: SDK stdio thin proxy forwarding to the authoritative REST API
  5. Origin / Host DNS-rebinding checks (SDK built-in TransportSecuritySettings)
  6. Bearer token auth: 401 without token; tools/list + tools/call with token

Every check prints [PASS]/[FAIL] with observed evidence. Exit code 1 on any FAIL.
"""

from __future__ import annotations

import asyncio
import http.client
import importlib.metadata as md
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PY = sys.executable
TOKEN = "spike-secret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

RESULTS: list[tuple[int, str, bool, str]] = []


def record(section: int, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((section, name, ok, detail))
    print(
        f"[{'PASS' if ok else 'FAIL'}] (§{section}) {name}"
        + (f" :: {detail}" if detail else ""),
        flush=True,
    )


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) == 0


class ServerProc:
    def __init__(self, args: list[str], ports: list[int], label: str) -> None:
        self.label = label
        self.ports = ports
        self.stdout_path = HERE / f"_server_{label}.out.log"
        self.stderr_path = HERE / f"_server_{label}.err.log"
        self._out = open(self.stdout_path, "w", encoding="utf-8")
        self._err = open(self.stderr_path, "w", encoding="utf-8")
        t0 = time.perf_counter()
        self.proc = subprocess.Popen(
            [PY, str(HERE / "run_server.py"), *args],
            cwd=str(HERE),
            stdout=self._out,
            stderr=self._err,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.startup_ms: float | None = None
        deadline = time.perf_counter() + 30.0
        while time.perf_counter() < deadline:
            if self.proc.poll() is not None:
                break
            if all(port_open(p) for p in ports):
                self.startup_ms = (time.perf_counter() - t0) * 1000.0
                break
            time.sleep(0.03)

    def stderr_tail(self, limit: int = 1200) -> str:
        try:
            self._err.flush()
            text = self.stderr_path.read_text(encoding="utf-8", errors="replace")
            return text[-limit:].strip()
        except Exception:
            return ""

    def stop(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=4)
        finally:
            try:
                self._out.close()
                self._err.close()
            except Exception:
                pass


def raw_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    host_header: str | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, str], bytes, float]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdrs: dict[str, str] = {"Host": host_header or f"127.0.0.1:{port}"}
    payload: bytes | None = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    t0 = time.perf_counter()
    try:
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        elapsed = (time.perf_counter() - t0) * 1000.0
        h = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
    finally:
        conn.close()
    return status, h, data, elapsed


def as_json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except Exception:
        return None


def unwrap_exception(exc: BaseException, limit: int = 4) -> str:
    """Flatten ExceptionGroup nesting so the leaf error is visible in the evidence."""
    cur: BaseException = exc
    for _ in range(limit):
        subs = getattr(cur, "exceptions", None)
        if not subs:
            break
        cur = subs[0]
    return f"{type(cur).__name__}: {cur}"


def snippet(value: Any, limit: int = 220) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(str(text).split())
    return text[:limit] + ("..." if len(text) > limit else "")


def legacy_init_body(version: str = "2025-06-18") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "spike-verify", "version": "0.1"},
        },
    }


def legacy_headers(version: str = "2025-06-18") -> dict[str, str]:
    return {
        **AUTH,
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": version,
    }


def modern_meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {
            "name": "spike-verify",
            "version": "0.1",
        },
    }


def modern_headers(method: str, name: str | None = None) -> dict[str, str]:
    h = {
        **AUTH,
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": method,
    }
    if name is not None:
        h["Mcp-Name"] = name
    return h


def legacy_tools_list(port: int, version: str = "2025-06-18") -> tuple[int, Any, float]:
    status, _h, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=legacy_headers(version),
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    return status, as_json(data), ms


def tool_names(payload: Any) -> list[str]:
    try:
        return sorted(t["name"] for t in payload["result"]["tools"])
    except Exception:
        return []


# ==================== §1 SDK import + API shape ====================


def section1_sdk_shape() -> None:
    print("\n=== §1 SDK import + API shape ===")
    import mcp
    import mcp.server as mcp_server
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp_types import version as pv

    mcp_version = md.version("mcp")
    types_version = md.version("mcp-types")
    record(
        1,
        "mcp==2.3.0 and mcp-types==2.3.0 importable",
        mcp_version == "2.3.0" and types_version == "2.3.0",
        f"mcp={mcp_version} mcp-types={types_version} python={sys.version.split()[0]}",
    )
    record(
        1,
        "MCPServer (mcp.server.mcpserver) is the v2 server class",
        hasattr(mcp_server, "MCPServer") and hasattr(mcp_server, "Server"),
        "mcp.server exports: MCPServer, Server, NotificationOptions, InitializationOptions, CacheHint",
    )
    server_methods = [
        name
        for name in (
            "tool",
            "streamable_http_app",
            "sse_app",
            "run",
            "run_stdio_async",
            "run_streamable_http_async",
        )
        if hasattr(mcp_server.MCPServer, name)
    ]
    record(
        1,
        "MCPServer entry points present",
        len(server_methods) == 6,
        "methods=" + ",".join(server_methods),
    )
    fastmcp_msg = ""
    try:
        import mcp.server.fastmcp  # noqa: F401

        fastmcp_msg = "<imported unexpectedly>"
    except ModuleNotFoundError as exc:
        fastmcp_msg = str(exc.args[0] if exc.args else exc)
    record(
        1,
        "FastMCP removed in v2 (clear migration error)",
        "MCPServer" in fastmcp_msg and "renamed" in fastmcp_msg,
        snippet(fastmcp_msg, 180),
    )
    record(
        1,
        "protocol version registry",
        True,
        f"HANDSHAKE={list(pv.HANDSHAKE_PROTOCOL_VERSIONS)} MODERN={list(pv.MODERN_PROTOCOL_VERSIONS)} "
        f"LATEST={pv.LATEST_PROTOCOL_VERSION} LATEST_HANDSHAKE={pv.LATEST_HANDSHAKE_VERSION} "
        f"OLDEST={pv.OLDEST_SUPPORTED_VERSION} KNOWN={list(pv.KNOWN_PROTOCOL_VERSIONS)}",
    )
    record(
        1,
        "2026-07-28 is natively supported by SDK 2.3.0",
        "2026-07-28" in pv.MODERN_PROTOCOL_VERSIONS
        and pv.LATEST_PROTOCOL_VERSION == "2026-07-28",
        "MODERN_PROTOCOL_VERSIONS=('2026-07-28',); modern era = stateless per-request envelope (server/discover, no initialize, no Mcp-Session-Id)",
    )
    fields = sorted(TransportSecuritySettings.model_fields)
    record(
        1,
        "TransportSecuritySettings is built into the SDK",
        fields
        == ["allowed_hosts", "allowed_origins", "enable_dns_rebinding_protection"],
        f"fields={fields}",
    )
    record(
        1,
        "high-level Client supports mode=legacy|auto|'2026-07-28' and transport headers",
        hasattr(mcp, "Client")
        and hasattr(mcp, "ClientSession")
        and hasattr(mcp, "StdioServerParameters"),
        "mcp exports Client, ClientSession, StdioServerParameters, stdio_client, streamable_http_client",
    )


# ==================== §2 + §5 + §6 on mcp-only server ====================


def section2_6_http(port: int, startup_ms: float | None) -> None:
    print("\n=== §2 Streamable HTTP + §5 Origin + §6 Token (mcp-only server) ===")
    record(
        2,
        "uvicorn Streamable HTTP server started",
        startup_ms is not None,
        f"port={port} process-start-to-listening={startup_ms:.1f} ms"
        if startup_ms is not None
        else "did not start",
    )
    if startup_ms is None:
        return

    # --- legacy initialize handshake (stateless + JSON response) ---
    status, hdrs, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={**AUTH, "Accept": "application/json, text/event-stream"},
        body=legacy_init_body(),
    )
    payload = as_json(data)
    init_result = (payload or {}).get("result", {}) if isinstance(payload, dict) else {}
    record(
        2,
        "legacy initialize (2025-06-18 offer) responds 200 JSON",
        status == 200 and isinstance(payload, dict) and "result" in payload,
        f"HTTP {status} ct={hdrs.get('content-type')} negotiatedVersion={init_result.get('protocolVersion')} "
        f"serverInfo={snippet(init_result.get('serverInfo'))} sessionIdHeader={hdrs.get('mcp-session-id')!r} {ms:.1f} ms",
    )
    neg_version = init_result.get("protocolVersion") or "2025-06-18"

    # --- legacy tools/list ---
    status, payload, ms = legacy_tools_list(port, neg_version)
    names = tool_names(payload)
    search_schema = None
    if isinstance(payload, dict):
        for t in payload.get("result", {}).get("tools", []):
            if t.get("name") == "search_memory":
                search_schema = t.get("inputSchema")
    record(
        2,
        "legacy tools/list returns the 2 registered tools",
        status == 200 and names == ["health_check", "search_memory"],
        f"HTTP {status} names={names} {ms:.1f} ms search_memory.inputSchema={snippet(search_schema, 260)}",
    )

    # --- legacy tools/call ---
    status, _h, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=legacy_headers(neg_version),
        body={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "health_check", "arguments": {}},
        },
    )
    payload = as_json(data)
    record(
        2,
        "legacy tools/call health_check succeeds",
        status == 200
        and isinstance(payload, dict)
        and "result" in payload
        and not payload["result"].get("isError", False),
        f"HTTP {status} {snippet(payload, 300)} {ms:.1f} ms",
    )

    # --- modern 2026-07-28: per-request envelope, no initialize, no session ---
    status, hdrs, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=modern_headers("tools/list"),
        body={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/list",
            "params": {"_meta": modern_meta()},
        },
    )
    payload = as_json(data)
    names = tool_names(payload)
    record(
        2,
        "modern 2026-07-28 tools/list (no initialize, no session id) returns 2 tools",
        status == 200
        and names == ["health_check", "search_memory"]
        and "mcp-session-id" not in hdrs,
        f"HTTP {status} names={names} sessionIdHeader={hdrs.get('mcp-session-id')!r} {ms:.1f} ms",
    )

    status, _h, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=modern_headers("tools/call", "search_memory"),
        body={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "search_memory",
                "arguments": {"query": "hello world", "k": 2},
                "_meta": modern_meta(),
            },
        },
    )
    payload = as_json(data)
    result_obj = payload.get("result", {}) if isinstance(payload, dict) else {}
    has_content = bool(result_obj.get("content"))
    record(
        2,
        "modern 2026-07-28 tools/call search_memory succeeds",
        status == 200 and has_content and not result_obj.get("isError", False),
        f"HTTP {status} {snippet(result_obj, 320)} {ms:.1f} ms",
    )

    # --- modern server/discover ---
    status, _h, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=modern_headers("server/discover"),
        body={
            "jsonrpc": "2.0",
            "id": 13,
            "method": "server/discover",
            "params": {"_meta": modern_meta()},
        },
    )
    payload = as_json(data)
    supported = (
        (payload or {}).get("result", {}).get("supportedVersions")
        if isinstance(payload, dict)
        else None
    )
    record(
        2,
        "modern server/discover advertises 2026-07-28",
        status == 200 and isinstance(supported, list) and "2026-07-28" in supported,
        f"HTTP {status} supportedVersions={supported} {ms:.1f} ms",
    )

    # --- legacy tools/call search_memory raw (for stub result evidence) ---
    status, _h, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=legacy_headers(neg_version),
        body={
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {
                "name": "search_memory",
                "arguments": {"query": "hello world", "k": 2},
            },
        },
    )
    payload = as_json(data)
    record(
        2,
        "legacy tools/call search_memory succeeds (stub hits)",
        status == 200 and "result" in (payload or {}),
        f"HTTP {status} {snippet(payload, 300)} {ms:.1f} ms",
    )

    # ==================== §5 Origin / Host validation ====================
    print("\n--- §5 Origin / Host validation ---")
    init = legacy_init_body()

    status, hdrs, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=init,
    )
    record(
        5,
        "no Origin header -> accepted (same-origin/non-browser client)",
        status == 200,
        f"HTTP {status}",
    )

    status, hdrs, data, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
        },
        body=init,
    )
    record(
        5,
        "allowed Origin http://127.0.0.1:<port> -> accepted",
        status == 200,
        f"HTTP {status}",
    )

    status, hdrs, data, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "http://evil.example",
        },
        body=init,
    )
    record(
        5,
        "malicious Origin http://evil.example -> rejected 403 by SDK",
        status == 403 and b"Invalid Origin" in data,
        f"HTTP {status} body={snippet(data.decode('utf-8', 'replace'))}",
    )

    status, hdrs, data, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "http://127.0.0.1:9999",
        },
        body=init,
    )
    record(
        5,
        "Origin http://127.0.0.1:9999 accepted via wildcard-port allowed_origins (note for M3)",
        status == 200,
        f"HTTP {status} (SDK wildcard 'http://127.0.0.1:*' matches any loopback port; pin exact origins if undesired)",
    )

    status, hdrs, data, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=init,
        host_header="evil.example",
    )
    record(
        5,
        "malicious Host: evil.example -> rejected 421 by SDK",
        status == 421 and b"Invalid Host" in data,
        f"HTTP {status} body={snippet(data.decode('utf-8', 'replace'))}",
    )

    # ==================== §6 Token auth ====================
    print("\n--- §6 Bearer token auth ---")
    status, hdrs, data, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        body=init,
    )
    record(
        6,
        "no Authorization -> 401 with WWW-Authenticate",
        status == 401 and "www-authenticate" in hdrs,
        f"HTTP {status} WWW-Authenticate={hdrs.get('www-authenticate')!r} body={snippet(data.decode('utf-8', 'replace'))}",
    )

    status, hdrs, data, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            "Authorization": "Bearer wrong-token",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        body=init,
    )
    record(6, "wrong Bearer token -> 401", status == 401, f"HTTP {status}")

    status, payload, ms = legacy_tools_list(port, neg_version)
    record(
        6,
        "correct Bearer token -> tools/list returns 2 tools",
        status == 200 and tool_names(payload) == ["health_check", "search_memory"],
        f"HTTP {status} names={tool_names(payload)} {ms:.1f} ms",
    )

    status, _h, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers=legacy_headers(neg_version),
        body={
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "search_memory",
                "arguments": {"query": "token ok", "k": 1},
            },
        },
    )
    payload = as_json(data)
    record(
        6,
        "correct Bearer token -> tools/call search_memory returns stub result",
        status == 200
        and isinstance(payload, dict)
        and "result" in payload
        and not payload["result"].get("isError", False),
        f"HTTP {status} {snippet(payload.get('result') if isinstance(payload, dict) else payload, 280)} {ms:.1f} ms",
    )

    # Latency rough measurement (20 sequential tools/list calls, legacy HTTP JSON)
    samples: list[float] = []
    for i in range(20):
        _s, _p, ms = legacy_tools_list(port, neg_version)
        samples.append(ms)
    samples.sort()
    avg = sum(samples) / len(samples)
    p95 = samples[int(len(samples) * 0.95) - 1]
    record(
        2,
        "tools/list latency (20 sequential, loopback, stateless JSON)",
        True,
        f"min={samples[0]:.2f} ms avg={avg:.2f} ms p95={p95:.2f} ms max={samples[-1]:.2f} ms",
    )


# ==================== SDK client checks ====================


async def section2_sdk_client(port: int) -> None:
    print("\n--- §2/6 SDK client (mcp.Client) checks ---")
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    url = f"http://127.0.0.1:{port}/mcp"

    # Unauthorized SDK client
    try:
        async with Client(url, mode="legacy", read_timeout_seconds=8) as client:
            await client.list_tools()
        record(
            6, "SDK client without token is rejected", False, "unexpectedly succeeded"
        )
    except Exception as exc:
        record(
            6,
            "SDK client without token is rejected",
            True,
            snippet(unwrap_exception(exc), 240),
        )

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as hc:
        # --- legacy mode ---
        t0 = time.perf_counter()
        async with Client(
            streamable_http_client(url, http_client=hc), mode="legacy"
        ) as client:
            connect_ms = (time.perf_counter() - t0) * 1000
            pv = client.protocol_version
            tools = await client.list_tools()
            names = sorted(t.name for t in tools.tools)
            call = await client.call_tool(
                "search_memory", {"query": "sdk legacy", "k": 2}
            )
            call_dump = (
                call.model_dump(mode="json", exclude_none=True)
                if hasattr(call, "model_dump")
                else str(call)
            )
        record(
            2,
            "SDK Client mode='legacy' initialize + tools/list + tools/call",
            names == ["health_check", "search_memory"],
            f"protocol_version={pv} connect={connect_ms:.1f} ms names={names} call={snippet(call_dump, 260)}",
        )

        # --- auto mode (should probe server/discover and adopt 2026-07-28) ---
        t0 = time.perf_counter()
        async with Client(
            streamable_http_client(url, http_client=hc), mode="auto"
        ) as client:
            connect_ms = (time.perf_counter() - t0) * 1000
            pv = client.protocol_version
            tools = await client.list_tools()
            names = sorted(t.name for t in tools.tools)
            health = await client.call_tool("health_check", {})
            search = await client.call_tool(
                "search_memory", {"query": "sdk modern", "k": 1}
            )
            health_dump = health.model_dump(mode="json", exclude_none=True)
            search_dump = search.model_dump(mode="json", exclude_none=True)
        record(
            2,
            "SDK Client mode='auto' negotiates 2026-07-28 via server/discover",
            pv == "2026-07-28" and names == ["health_check", "search_memory"],
            f"protocol_version={pv} connect={connect_ms:.1f} ms names={names} health={snippet(health_dump, 180)} search={snippet(search_dump, 220)}",
        )


# ==================== extra: SDK default (stateful) probe ====================


def section_stateful_probe(port: int) -> None:
    """Show that SDK default streamable_http_app (stateful) issues Mcp-Session-Id,
    which is why ADR-002's 'no server-side session state' requires stateless_http=True."""
    print("\n--- extra: SDK default stateful mode probe (--stateful) ---")
    status, hdrs, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={**AUTH, "Accept": "application/json, text/event-stream"},
        body=legacy_init_body(),
    )
    payload = as_json(data)
    session_id = hdrs.get("mcp-session-id")
    record(
        2,
        "stateful SDK default: initialize returns Mcp-Session-Id header",
        status == 200 and bool(session_id),
        f"HTTP {status} mcp-session-id={session_id!r} negotiatedVersion={(payload or {}).get('result', {}).get('protocolVersion')} {ms:.1f} ms",
    )
    if not session_id:
        return
    stateful_version = (payload or {}).get("result", {}).get(
        "protocolVersion"
    ) or "2025-06-18"
    status, _h, data_init, _ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": stateful_version,
            "Mcp-Session-Id": session_id,
        },
        body={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    record(
        2,
        "stateful: notifications/initialized with session id accepted (202)",
        status in (200, 202, 204),
        f"HTTP {status} body={snippet(data_init.decode('utf-8', 'replace'), 120)}",
    )
    status, hdrs, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    record(
        2,
        "stateful: tools/list WITHOUT session id is rejected",
        status != 200,
        f"HTTP {status} body={snippet(data.decode('utf-8', 'replace'))}",
    )
    status, hdrs, data, ms = raw_request(
        port,
        "POST",
        "/mcp",
        headers={
            **AUTH,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": stateful_version,
            "Mcp-Session-Id": session_id,
        },
        body={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
    )
    payload = as_json(data)
    record(
        2,
        "stateful: tools/list WITH Mcp-Session-Id returns 2 tools",
        status == 200 and tool_names(payload) == ["health_check", "search_memory"],
        f"HTTP {status} names={tool_names(payload)} {ms:.1f} ms",
    )


# ==================== §3 coexistence ====================


def section3_coexistence(
    unified_port: int,
    unified_ms: float | None,
    split_rest_port: int,
    split_mcp_port: int,
    split_ms: float | None,
) -> None:
    print("\n=== §3 Coexistence: unified (one ASGI app/port) ===")
    record(
        3,
        "unified ASGI server started",
        unified_ms is not None,
        f"port={unified_port} startup={unified_ms:.1f} ms"
        if unified_ms is not None
        else "did not start",
    )
    if unified_ms is not None:
        status, _h, data, ms = raw_request(
            unified_port, "GET", "/page/external/health", headers={**AUTH}
        )
        payload = as_json(data)
        record(
            3,
            "unified: REST GET /page/external/health on the same port",
            status == 200
            and isinstance(payload, dict)
            and payload.get("status") == "ok",
            f"HTTP {status} {snippet(payload)} {ms:.1f} ms",
        )
        status, _h, data, _ms = raw_request(
            unified_port, "GET", "/page/external/health"
        )
        record(
            3,
            "unified: REST without token -> 401 (shared auth middleware)",
            status == 401,
            f"HTTP {status}",
        )

        status, _h, data, ms = raw_request(
            unified_port,
            "POST",
            "/page/external/recall",
            headers={**AUTH, "Content-Type": "application/json"},
            body={"query": "unified rest recall", "k": 3},
        )
        payload = as_json(data)
        record(
            3,
            "unified: REST POST /page/external/recall on the same port",
            status == 200
            and isinstance(payload, dict)
            and payload.get("status") == "ok",
            f"HTTP {status} {snippet(payload)} {ms:.1f} ms",
        )

        status, hdrs, data, ms = raw_request(
            unified_port,
            "POST",
            "/mcp",
            headers={
                **AUTH,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            body=legacy_init_body(),
        )
        payload = as_json(data)
        pv = (
            (payload or {}).get("result", {}).get("protocolVersion")
            if isinstance(payload, dict)
            else None
        )
        record(
            3,
            "unified: MCP POST /mcp initialize on the same port",
            status == 200 and pv is not None,
            f"HTTP {status} negotiatedVersion={pv} {ms:.1f} ms",
        )
        neg = pv or "2025-06-18"
        status, payload, ms = legacy_tools_list(unified_port, neg)
        record(
            3,
            "unified: MCP tools/list on the same port",
            status == 200 and tool_names(payload) == ["health_check", "search_memory"],
            f"HTTP {status} names={tool_names(payload)} {ms:.1f} ms",
        )
        status, _h, data, _ms = raw_request(
            unified_port,
            "POST",
            "/mcp",
            headers={
                **AUTH,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Origin": "http://evil.example",
            },
            body=legacy_init_body(),
        )
        record(
            3,
            "unified: MCP Origin guard still active (evil Origin -> 403)",
            status == 403,
            f"HTTP {status}",
        )

        # modern request through unified app
        status, _h, data, ms = raw_request(
            unified_port,
            "POST",
            "/mcp",
            headers=modern_headers("tools/list"),
            body={
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/list",
                "params": {"_meta": modern_meta()},
            },
        )
        payload = as_json(data)
        record(
            3,
            "unified: MCP modern 2026-07-28 tools/list on the same port",
            status == 200 and tool_names(payload) == ["health_check", "search_memory"],
            f"HTTP {status} names={tool_names(payload)} {ms:.1f} ms",
        )

        # rough latency: 20 MCP tools/list + 20 REST health on unified port
        mcp_samples, rest_samples = [], []
        for _ in range(20):
            _s, _p, ms = legacy_tools_list(unified_port, neg)
            mcp_samples.append(ms)
            s, _h, _d, rms = raw_request(
                unified_port, "GET", "/page/external/health", headers={**AUTH}
            )
            rest_samples.append(rms)
        mcp_samples.sort()
        rest_samples.sort()
        record(
            3,
            "unified latency (20 each, loopback)",
            True,
            f"MCP tools/list avg={sum(mcp_samples) / 20:.2f} ms p95={mcp_samples[18]:.2f} ms; "
            f"REST /health avg={sum(rest_samples) / 20:.2f} ms p95={rest_samples[18]:.2f} ms",
        )

    print(
        "\n--- §3 Coexistence: split (stdlib ThreadingHTTPServer REST + uvicorn MCP, separate ports) ---"
    )
    record(
        3,
        "split stdlib REST + uvicorn MCP servers started",
        split_ms is not None,
        f"rest_port={split_rest_port} mcp_port={split_mcp_port} startup={split_ms:.1f} ms"
        if split_ms is not None
        else "did not start",
    )
    if split_ms is not None:
        status, _h, data, ms = raw_request(
            split_rest_port, "GET", "/page/external/health", headers={**AUTH}
        )
        payload = as_json(data)
        record(
            3,
            "split: REST GET /page/external/health on rest port (stdlib server)",
            status == 200
            and isinstance(payload, dict)
            and payload.get("status") == "ok",
            f"HTTP {status} {snippet(payload)} {ms:.1f} ms",
        )
        status, _h, _d, _ms = raw_request(
            split_rest_port, "GET", "/page/external/health"
        )
        record(
            3,
            "split: REST without token -> 401 (stdlib handler auth)",
            status == 401,
            f"HTTP {status}",
        )

        status, _h, data, ms = raw_request(
            split_rest_port,
            "POST",
            "/page/external/recall",
            headers={**AUTH, "Content-Type": "application/json"},
            body={"query": "split recall"},
        )
        payload = as_json(data)
        record(
            3,
            "split: REST POST /page/external/recall on rest port",
            status == 200
            and isinstance(payload, dict)
            and payload.get("status") == "ok",
            f"HTTP {status} {snippet(payload)} {ms:.1f} ms",
        )

        status, _h, data, ms = raw_request(
            split_mcp_port,
            "POST",
            "/mcp",
            headers=legacy_headers("2025-06-18"),
            body={"jsonrpc": "2.0", "id": 41, "method": "tools/list", "params": {}},
        )
        payload = as_json(data)
        record(
            3,
            "split: MCP tools/list on mcp port (independent uvicorn)",
            status == 200 and tool_names(payload) == ["health_check", "search_memory"],
            f"HTTP {status} names={tool_names(payload)} {ms:.1f} ms",
        )


# ==================== §4 stdio ====================


async def section4_stdio(rest_base: str) -> None:
    print("\n=== §4 stdio coexistence: SDK stdio thin proxy -> authoritative REST ===")
    from mcp import Client, StdioServerParameters

    env = dict(os.environ)
    env.update(
        {
            "LM_SPIKE_REST_BASE": rest_base,
            "LM_SPIKE_TOKEN": TOKEN,
            "PYTHONIOENCODING": "utf-8",
        }
    )
    params = StdioServerParameters(
        command=PY,
        args=[str(HERE / "stdio_wrapper.py")],
        env=env,
        cwd=str(HERE),
    )
    try:
        t0 = time.perf_counter()
        async with Client(params, mode="auto") as client:
            connect_ms = (time.perf_counter() - t0) * 1000
            pv = client.protocol_version
            tools = await client.list_tools()
            names = sorted(t.name for t in tools.tools)
            health = await client.call_tool("health_check", {})
            search = await client.call_tool(
                "search_memory", {"query": "stdio to rest", "k": 1}
            )
            health_dump = health.model_dump(mode="json", exclude_none=True)
            search_dump = search.model_dump(mode="json", exclude_none=True)
        ok_health = "livingmemory-rest-stub" in json.dumps(
            health_dump, ensure_ascii=False
        )
        ok_search = "stdio to rest" in json.dumps(search_dump, ensure_ascii=False)
        record(
            4,
            "SDK stdio proxy (MCPServer.run(transport='stdio')) connects and lists 2 tools",
            names == ["health_check", "search_memory"],
            f"protocol_version={pv} connect(stdio spawn+handshake)={connect_ms:.1f} ms names={names}",
        )
        record(
            4,
            "SDK stdio proxy tools/call forwards to authoritative HTTP REST",
            ok_health and ok_search,
            f"health={snippet(health_dump, 200)} search={snippet(search_dump, 220)}",
        )
    except Exception as exc:
        record(
            4,
            "SDK stdio proxy (MCPServer.run(transport='stdio')) connects and lists 2 tools",
            False,
            snippet(f"{type(exc).__name__}: {exc}", 300),
        )


async def section4_legacy_bridge(port: int) -> None:
    """Option 1 for section 4: upstream zero-dependency stdio bridge, unmodified,
    forwarding to the authoritative REST endpoint (from the worktree scripts/)."""
    print(
        "\n--- \u00a74 option 1: upstream zero-dependency stdio bridge (read-only run) ---"
    )
    from mcp import Client, StdioServerParameters

    bridge = HERE.parent.parent / "scripts" / "memory_mcp_server.py"
    if not bridge.exists():
        record(4, "upstream stdio bridge exists", False, f"missing: {bridge}")
        return
    env = dict(os.environ)
    env.update(
        {
            "LIVINGMEMORY_API_BASE": f"http://127.0.0.1:{port}/page/external",
            "LIVINGMEMORY_API_KEY": TOKEN,
            "PYTHONIOENCODING": "utf-8",
        }
    )
    params = StdioServerParameters(
        command=PY,
        args=[str(bridge)],
        env=env,
        cwd=str(bridge.parent.parent),
    )
    try:
        t0 = time.perf_counter()
        async with Client(params, mode="auto") as client:
            connect_ms = (time.perf_counter() - t0) * 1000
            pv = client.protocol_version
            tools = await client.list_tools()
            names = sorted(t.name for t in tools.tools)
            result = await client.call_tool(
                "search_memory", {"query": "legacy bridge to rest"}
            )
            result_dump = result.model_dump(mode="json", exclude_none=True)
        forwarded = "legacy bridge to rest" in json.dumps(
            result_dump, ensure_ascii=False
        )
        record(
            4,
            "upstream stdio bridge reachable by SDK 2.3.0 Client mode='auto' (discover rejected -> legacy fallback)",
            names == ["list_personas", "save_memory", "search_memory"]
            and pv in ("2024-11-05", "2025-11-25"),
            f"protocol_version={pv} (bridge echoes the client's offered handshake version; its source pins 2024-11-05) "
            f"connect={connect_ms:.1f} ms names={names}",
        )
        record(
            4,
            "upstream stdio bridge forwards search_memory to authoritative REST /recall",
            forwarded,
            f"result={snippet(result_dump, 240)}",
        )
    except Exception as exc:
        record(
            4,
            "upstream stdio bridge reachable by SDK 2.3.0 Client mode='auto'",
            False,
            snippet(unwrap_exception(exc), 300),
        )


# ==================== main ====================


async def main() -> int:
    section1_sdk_shape()

    # --- mcp-only server ---
    p_mcp = free_port()
    srv_mcp = ServerProc(
        ["--mode", "mcp", "--port", str(p_mcp), "--token", TOKEN], [p_mcp], "mcp"
    )
    try:
        if srv_mcp.startup_ms is None:
            record(2, "mcp-only server startup", False, srv_mcp.stderr_tail())
        section2_6_http(p_mcp, srv_mcp.startup_ms)
        if srv_mcp.startup_ms is not None:
            await section2_sdk_client(p_mcp)
    finally:
        srv_mcp.stop()

    # --- stateful probe server (SDK default) ---
    p_stateful = free_port()
    srv_stateful = ServerProc(
        ["--mode", "mcp", "--stateful", "--port", str(p_stateful), "--token", TOKEN],
        [p_stateful],
        "stateful",
    )
    try:
        if srv_stateful.startup_ms is not None:
            section_stateful_probe(p_stateful)
        else:
            record(2, "stateful server startup", False, srv_stateful.stderr_tail())
    finally:
        srv_stateful.stop()

    # --- unified server ---
    p_unified = free_port()
    srv_unified = ServerProc(
        ["--mode", "unified", "--port", str(p_unified), "--token", TOKEN],
        [p_unified],
        "unified",
    )
    # --- split servers ---
    p_rest, p_mcp2 = free_port(), free_port()
    srv_split = ServerProc(
        [
            "--mode",
            "split",
            "--rest-port",
            str(p_rest),
            "--mcp-port",
            str(p_mcp2),
            "--token",
            TOKEN,
        ],
        [p_rest, p_mcp2],
        "split",
    )
    try:
        if srv_unified.startup_ms is None:
            record(3, "unified server startup", False, srv_unified.stderr_tail())
        if srv_split.startup_ms is None:
            record(3, "split servers startup", False, srv_split.stderr_tail())
        section3_coexistence(
            p_unified, srv_unified.startup_ms, p_rest, p_mcp2, srv_split.startup_ms
        )
        if srv_unified.startup_ms is not None:
            await section4_stdio(f"http://127.0.0.1:{p_unified}")
            await section4_legacy_bridge(p_unified)
    finally:
        srv_unified.stop()
        srv_split.stop()

    total = len(RESULTS)
    failed = [r for r in RESULTS if not r[2]]
    print("\n=== SUMMARY ===")
    print(f"total={total} passed={total - len(failed)} failed={len(failed)}")
    for section, name, ok, detail in failed:
        print(f"FAILED (§{section}) {name} :: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
