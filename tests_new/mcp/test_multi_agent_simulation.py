"""三机 ZeroTier 边界本地模拟（P2）：脚本场景 + 真实 HTTP 三 token。

未真机：ZeroTier 网络本身不在本地验证范围，见
docs/standalone/multi-agent-beta.md「真机验证清单」。
示例数据全部虚构。

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import asyncio
import http.client
import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import uvicorn
from livingmemory.auth import AuthStore
from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.mcp_server import MemoryTools, build_http_app
from livingmemory.multi_agent import apply_template

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify_multi_agent_boundary.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_boundary", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_boundary_scenario_all_checks_pass(tmp_path):
    module = _load_script()
    result = await module.run_scenario(str(tmp_path / "sim.db"))
    failed = [item for item in result["checks"] if not item["passed"]]
    assert result["ok"], failed
    assert result["total"] >= 20
    names = " ".join(item["name"] for item in result["checks"])
    for keyword in ("双机互通", "chat隔离", "secret跨域", "投影脱敏", "跨域审计"):
        assert keyword in names


def test_boundary_script_cli_is_repeatable():
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--json"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=ROOT,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        payload = json.loads(proc.stdout[proc.stdout.index("{") :])
        assert payload["ok"] is True
        assert payload["passed"] == payload["total"]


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
    result = (response.status, data)
    conn.close()
    return result


async def _call(port, token, tool, arguments):
    status, data = await asyncio.to_thread(
        _request,
        port,
        "POST",
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        {"Authorization": f"Bearer {token}"},
    )
    payload = json.loads(data) if data else {}
    structured = payload.get("result", {}).get("structuredContent")
    return status, structured, data


@pytest_asyncio.fixture()
async def http_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LM_MULTI_AGENT", "1")
    db_path = str(tmp_path / "sim-http.db")
    service = MemoryService(db_path, text_processor=TextProcessor(tokenizer="builtin"))
    await service.initialize()
    store = AuthStore(db_path)
    tokens = {}
    for agent_id, role in (
        ("code-alpha", "code"),
        ("code-beta", "code"),
        ("chat-gamma", "chat"),
    ):
        store.create_agent(agent_id, role=role)
        apply_template(store, agent_id, role, "code-pair-chat-isolated")
        _token_id, tokens[agent_id] = store.create_token(agent_id)
    tools = MemoryTools(service, db_path, auth_store=store)
    app = build_http_app(tools, auth_store=store)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        yield SimpleNamespace(port=port, tokens=tokens, service=service)
    finally:
        server.should_exit = True
        await task
        await service.close()


@pytest.mark.asyncio
async def test_three_tokens_over_real_http(http_env):
    port, tokens = http_env.port, http_env.tokens
    status, _structured, _data = await _call(
        port,
        tokens["code-alpha"],
        "remember",
        {
            "text": "月亮邮局分拣系统进度：夜班批次已上线。细节 HTTP-CODE-TAIL",
            "namespace": "code",
            "kind": "progress",
            "title": "分拣系统进度",
            "summary": "夜班批次已上线",
        },
    )
    assert status == 200
    # 另一台 code 机经 HTTP 读原文。
    status, structured, _data = await _call(
        port, tokens["code-beta"], "recall", {"query": "分拣系统进度"}
    )
    assert status == 200
    assert "HTTP-CODE-TAIL" in json.dumps(structured, ensure_ascii=False)
    # chat 机经 HTTP 只得投影。
    status, structured, _data = await _call(
        port, tokens["chat-gamma"], "recall", {"query": "分拣系统进度"}
    )
    assert status == 200
    blob = json.dumps(structured, ensure_ascii=False)
    assert "夜班批次已上线" in blob
    assert "HTTP-CODE-TAIL" not in blob
    # Dashboard 同 token：chat 可读 code 列表页（grant 只读），
    # 但 POST 写 code 被拒、写 chat 放行。
    status, _data = await asyncio.to_thread(
        _request,
        port,
        "POST",
        "/dashboard/api/memories",
        {"namespace": "code", "text": "越权写入"},
        {"Authorization": f"Bearer {tokens['chat-gamma']}"},
    )
    assert status == 403
    status, data = await asyncio.to_thread(
        _request,
        port,
        "POST",
        "/dashboard/api/memories",
        {"namespace": "chat", "text": "阿青说月亮邮局夜班很安静"},
        {"Authorization": f"Bearer {tokens['chat-gamma']}"},
    )
    assert status == 201, data
    # 无 token 一律 401。
    status, _data = await asyncio.to_thread(
        _request, port, "GET", "/dashboard?namespace=code"
    )
    assert status == 401
