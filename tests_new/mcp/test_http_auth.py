"""M2 HTTP transport + identity/permission acceptance tests.

Covers docs/standalone/identity-and-permission.md section 6 over a real
uvicorn server speaking MCP streamable HTTP: 401 (missing / wrong /
revoked), 403 read and write, shared space A-write/B-read, B without a
write grant, forged agent/space values, rate limiting (429), audit log
without plaintext or content, plus the admin CLI and the stdio-local
compatibility path.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import socket
import sqlite3
from types import SimpleNamespace

import pytest
import pytest_asyncio
import uvicorn

from livingmemory.auth import AuditLog, AuthStore, RateLimiter, hash_token
from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.mcp_server import MemoryTools, build_http_app, main
from livingmemory.ports.context import AgentIdentity, RequestContext
from livingmemory.ports.errors import (
    AuthenticationError,
    PermissionDeniedError,
    RateLimitedError,
)


def _request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    merged = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    merged.update(headers or {})
    conn.request(
        method,
        path,
        body=json.dumps(body) if body is not None else None,
        headers=merged,
    )
    response = conn.getresponse()
    data = response.read().decode("utf-8")
    result = (response.status, dict(response.getheaders()), data)
    conn.close()
    return result


async def _call(env, token, tool, arguments, extra_headers=None):
    headers = {"Authorization": f"Bearer {token}"}
    headers.update(extra_headers or {})
    status, resp_headers, data = await asyncio.to_thread(
        _request,
        env.port,
        "POST",
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers,
    )
    payload = json.loads(data) if data else {}
    structured = None
    if status == 200:
        structured = payload["result"].get("structuredContent")
    return status, resp_headers, payload, structured


@pytest_asyncio.fixture()
async def env(tmp_path):
    db_path = str(tmp_path / "mcp.db")
    audit_path = str(tmp_path / "audit.jsonl")
    service = MemoryService(db_path, text_processor=TextProcessor(tokenizer="builtin"))
    await service.initialize()
    store = AuthStore(db_path)
    # shared: A read+write, B read-only.  private-*: owner only.
    store.create_agent("agent-a", "A")
    store.create_agent("agent-b", "B")
    store.grant("agent-a", "shared", can_read=True, can_write=True)
    store.grant(
        "agent-a",
        "private-a",
        can_read=True,
        can_write=True,
        space_type="private",
    )
    store.grant("agent-b", "shared", can_read=True, can_write=False)
    store.grant(
        "agent-b",
        "private-b",
        can_read=True,
        can_write=True,
        space_type="private",
    )
    _id_a, token_a = store.create_token("agent-a")
    _id_b, token_b = store.create_token("agent-b")
    tools = MemoryTools(service)
    app = build_http_app(tools, auth_store=store, audit_log=AuditLog(audit_path))
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        yield SimpleNamespace(
            db_path=db_path,
            audit_path=audit_path,
            service=service,
            store=store,
            tools=tools,
            token_a=token_a,
            token_b=token_b,
            port=port,
        )
    finally:
        server.should_exit = True
        await task
        await service.close()


@pytest.mark.asyncio
async def test_http_end_to_end_health_initialize_and_tools(env):
    status, _h, data = await asyncio.to_thread(
        _request,
        env.port,
        "GET",
        "/health",
        None,
        {"Authorization": f"Bearer {env.token_a}"},
    )
    assert status == 200
    assert json.loads(data) == {"ok": True, "agent_id": "agent-a"}

    status, _h, data = await asyncio.to_thread(
        _request,
        env.port,
        "POST",
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"Authorization": f"Bearer {env.token_a}"},
    )
    assert status == 200
    assert json.loads(data)["result"]["serverInfo"]["name"] == "livingmemory-mcp"

    status, _h, payload, structured = await _call(
        env,
        env.token_a,
        "remember",
        {"text": "共享空间里的故宫配色", "namespace": "shared"},
    )
    assert status == 200, payload
    assert structured["agent_id"] == "agent-a"
    assert structured["namespace"] == "shared"


@pytest.mark.asyncio
async def test_401_missing_wrong_and_revoked_token(env):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    for headers in (
        {},
        {"Authorization": "Bearer lm_not-a-real-token"},
        {"Authorization": "Token abc"},
    ):
        status, resp_headers, data = await asyncio.to_thread(
            _request, env.port, "POST", "/mcp", body, headers
        )
        assert status == 401, data
        assert json.loads(data)["error"]["code"] == "unauthenticated"
        assert resp_headers.get("www-authenticate") == "Bearer"

    token_id, token = env.store.create_token("agent-a", label="to-revoke")
    status, _h, _d = await asyncio.to_thread(
        _request,
        env.port,
        "GET",
        "/health",
        None,
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 200
    env.store.revoke_token(token_id)
    env.store.revoke_token(token_id)  # idempotent
    status, _h, data = await asyncio.to_thread(
        _request,
        env.port,
        "GET",
        "/health",
        None,
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 401, data
    with pytest.raises(AuthenticationError):
        env.store.resolve_sync(token)


@pytest.mark.asyncio
async def test_403_read_and_write_other_agents_private_space(env):
    # B reading A's private space, and A reading B's: both 403.
    for token, namespace in ((env.token_b, "private-a"), (env.token_a, "private-b")):
        status, _h, payload, _s = await _call(
            env, token, "recall", {"query": "秘密", "namespace": namespace}
        )
        assert status == 403, payload
        assert payload["error"]["code"] == "permission_denied"
    # B writing into A's private space: 403 (write checked separately).
    status, _h, payload, _s = await _call(
        env,
        env.token_b,
        "remember",
        {"text": "越权写入", "namespace": "private-a"},
    )
    assert status == 403, payload
    # list/stats/forget are grant-checked too.
    for tool, args in (
        ("list", {"namespace": "private-a"}),
        ("stats", {"namespace": "private-a"}),
        ("forget", {"memory_id": 1, "namespace": "private-a"}),
    ):
        status, _h, payload, _s = await _call(env, env.token_b, tool, args)
        assert status == 403, (tool, payload)


@pytest.mark.asyncio
async def test_shared_space_a_writes_b_reads_b_cannot_write(env):
    status, _h, payload, structured = await _call(
        env,
        env.token_a,
        "remember",
        {"text": "共享记忆:周五下午开会", "namespace": "shared"},
    )
    assert status == 200, payload

    status, _h, payload, structured = await _call(
        env,
        env.token_b,
        "recall",
        {"query": "周五开会", "namespace": "shared"},
    )
    assert status == 200, payload
    assert any("周五" in hit["text"] for hit in structured["hits"])

    # B has read-only grant on shared: write is 403.
    status, _h, payload, _s = await _call(
        env,
        env.token_b,
        "remember",
        {"text": "B 想写共享空间", "namespace": "shared"},
    )
    assert status == 403, payload


@pytest.mark.asyncio
async def test_forged_agent_and_space_do_not_take_effect(env):
    # B forging A's identity still cannot read A's private space.
    status, _h, payload, _s = await _call(
        env,
        env.token_b,
        "recall",
        {"query": "秘密", "namespace": "private-a", "agent_id": "agent-a"},
        extra_headers={"X-Agent-Id": "agent-a"},
    )
    assert status == 403, payload

    # A forging agent-b / private-b: the write lands in shared as agent-a.
    status, _h, payload, structured = await _call(
        env,
        env.token_a,
        "remember",
        {
            "text": "伪造测试记忆",
            "namespace": "shared",
            "agent_id": "agent-b",
            "space_id": "private-b",
        },
        extra_headers={"X-Agent-Id": "agent-b"},
    )
    assert status == 200, payload
    assert structured["agent_id"] == "agent-a"
    assert structured["namespace"] == "shared"

    status, _h, payload, structured = await _call(
        env, env.token_b, "list", {"namespace": "private-b"}
    )
    assert status == 200, payload
    assert all("伪造" not in item["text"] for item in structured["items"])

    # Audit attributes the forged call to the real agent.
    entries = [
        json.loads(line)
        for line in open(env.audit_path, encoding="utf-8").read().splitlines()
    ]
    remember_entries = [e for e in entries if e["action"] == "tools/call:remember"]
    assert remember_entries[-1]["agent_id"] == "agent-a"
    assert remember_entries[-1]["space"] == "shared"


@pytest.mark.asyncio
async def test_rate_limit_429_with_retry_after(env):
    env.store.create_agent("agent-c")
    env.store.grant("agent-c", "shared", can_read=True, can_write=True)
    _tid, token_c = env.store.create_token(
        "agent-c", request_limit_per_min=60, write_limit_per_min=2
    )
    for i in range(2):
        status, _h, payload, _s = await _call(
            env,
            token_c,
            "remember",
            {"text": f"限流测试 {i}", "namespace": "shared"},
        )
        assert status == 200, payload
    status, headers, payload, _s = await _call(
        env,
        token_c,
        "remember",
        {"text": "限流测试 超限", "namespace": "shared"},
    )
    assert status == 429, payload
    assert payload["error"]["code"] == "rate_limited"
    assert int(headers["retry-after"]) >= 1
    # Reads have their own bucket and still work.
    status, _h, payload, _s = await _call(
        env, token_c, "recall", {"query": "限流", "namespace": "shared"}
    )
    assert status == 200, payload


def test_rate_limiter_defaults_60_read_20_write():
    now = [1000.0]
    limiter = RateLimiter(clock=lambda: now[0])
    identity = AgentIdentity(agent_id="a", token_id="t")
    for _ in range(60):
        limiter.check(identity, write=False)
    with pytest.raises(RateLimitedError):
        limiter.check(identity, write=False)
    for _ in range(20):
        limiter.check(identity, write=True)
    with pytest.raises(RateLimitedError):
        limiter.check(identity, write=True)
    now[0] += 61.0
    limiter.check(identity, write=False)
    limiter.check(identity, write=True)


@pytest.mark.asyncio
async def test_audit_log_has_no_plaintext_or_content(env):
    secret_text = "审计不应记录这段内容xyz"
    status, _h, payload, _s = await _call(
        env,
        env.token_a,
        "remember",
        {"text": secret_text, "namespace": "shared"},
    )
    assert status == 200, payload
    raw = open(env.audit_path, encoding="utf-8").read()
    assert env.token_a not in raw
    assert secret_text not in raw
    entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert entries
    for entry in entries:
        assert set(entry) == {
            "ts",
            "agent_id",
            "token_id",
            "action",
            "space",
            "status",
            "latency_ms",
        }


@pytest.mark.asyncio
async def test_token_stored_as_sha256_hash_only(env):
    conn = sqlite3.connect(env.db_path)
    rows = conn.execute("SELECT key_hash FROM lm_tokens").fetchall()
    conn.close()
    hashes = {row[0] for row in rows}
    assert env.token_a not in hashes
    assert hash_token(env.token_a) in hashes
    assert hashlib.sha256(env.token_a.encode()).hexdigest() in hashes
    listed = json.dumps(env.store.list_all())
    assert env.token_a not in listed
    assert hash_token(env.token_a) not in listed


@pytest.mark.asyncio
async def test_tool_layer_ctx_enforcement_and_stdio_compat(env):
    identity_b = env.store.resolve_sync(env.token_b)
    ctx_b = RequestContext(identity=identity_b, request_id="test")
    with pytest.raises(PermissionDeniedError):
        await env.tools.recall("秘密", namespace="private-a", ctx=ctx_b)
    with pytest.raises(PermissionDeniedError):
        await env.tools.remember("越权", namespace="shared", ctx=ctx_b)

    # Cross-space forget: B names its own writable space but the memory
    # lives in A's private space; the engine check must refuse.
    identity_a = env.store.resolve_sync(env.token_a)
    ctx_a = RequestContext(identity=identity_a, request_id="test")
    stored = await env.tools.remember("A 的私有记忆", namespace="private-a", ctx=ctx_a)
    with pytest.raises(PermissionDeniedError):
        await env.tools.forget(stored["id"], namespace="private-b", ctx=ctx_b)

    # stdio/local path (ctx=None) keeps the single-namespace behaviour.
    local = await env.tools.remember("本地记忆", namespace="local-ns")
    assert local["agent_id"] == "mcp-local"
    recalled = await env.tools.recall("本地记忆", namespace="local-ns")
    assert any("本地" in hit["text"] for hit in recalled["hits"])


def test_admin_cli_create_grant_token_list_revoke(tmp_path, capsys):
    db = str(tmp_path / "admin.db")
    assert main(["--db", db, "admin", "create-agent", "--agent-id", "agent-x"]) == 0
    capsys.readouterr()
    assert (
        main(
            [
                "--db",
                db,
                "admin",
                "grant",
                "--agent-id",
                "agent-x",
                "--space",
                "shared",
                "--read",
                "--write",
            ]
        )
        == 0
    )
    capsys.readouterr()
    # --db after the admin subcommand also works.
    assert main(["admin", "create-token", "--db", db, "--agent-id", "agent-x"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["token"].startswith("lm_")

    assert main(["--db", db, "admin", "list"]) == 0
    listed_raw = capsys.readouterr().out
    assert created["token"] not in listed_raw
    assert hash_token(created["token"]) not in listed_raw
    listed = json.loads(listed_raw)
    assert listed["agents"][0]["agent_id"] == "agent-x"
    assert listed["grants"][0]["can_write"] is True

    store = AuthStore(db)
    assert store.resolve_sync(created["token"]).agent_id == "agent-x"
    assert main(["--db", db, "admin", "revoke", "--token-id", created["token_id"]]) == 0
    capsys.readouterr()
    with pytest.raises(AuthenticationError):
        store.resolve_sync(created["token"])
    # Unknown agent is a clean CLI error, not a traceback.
    assert main(["--db", db, "admin", "create-token", "--agent-id", "nobody"]) == 2
