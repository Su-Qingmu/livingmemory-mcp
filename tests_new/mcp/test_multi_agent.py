"""多 Agent 记忆互联 beta：跨域可见性矩阵 / secret 不出域 / 投影 / 审计。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
from livingmemory.auth import AuthStore
from livingmemory.engine.service import MemoryService
from livingmemory.mcp_server import MemoryTools
from livingmemory.multi_agent import (
    CrossDomainAudit,
    apply_template,
    project_hit,
    stamp_metadata,
    visibility,
)
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant


def _hit(domain, sensitivity="internal", kind="note", source="other", text="原文内容"):
    return SimpleNamespace(
        memory_id=1,
        text=text,
        score=1.0,
        space_id=domain,
        route="bm25",
        created_at=0.0,
        importance=0.5,
        metadata={
            "lm_domain": domain,
            "lm_sensitivity": sensitivity,
            "lm_kind": kind,
            "lm_source_agent": source,
            "lm_title": "标题",
            "lm_summary": "一句话摘要",
        },
    )


@pytest.mark.parametrize(
    ("role", "domain", "sensitivity", "kind", "expected"),
    [
        ("code", "code", "secret", "note", "full"),
        ("code", "chat", "internal", "person", "projection"),
        ("code", "chat", "internal", "note", "hidden"),
        ("code", "chat", "secret", "person", "hidden"),
        ("chat", "code", "internal", "progress", "projection"),
        ("chat", "code", "internal", "note", "hidden"),
        ("chat", "code", "secret", "progress", "hidden"),
        ("chat", "chat", "internal", "note", "full"),
        ("chat", "shared", "internal", "note", "full"),
        ("chat", "shared", "secret", "note", "hidden"),
        ("admin", "code", "secret", "note", "full"),
    ],
)
def test_visibility_matrix(role, domain, sensitivity, kind, expected):
    assert visibility(role, "reader", _hit(domain, sensitivity, kind)) == expected


def test_projection_has_no_original_text():
    hit = _hit("code", kind="progress", text="机密实现细节 SECRET-TAIL 不应出现")
    projected = project_hit(hit)
    assert projected["projected"] is True
    assert "SECRET-TAIL" not in str(projected)
    assert projected["summary"] == "一句话摘要"


def test_stamp_defaults_by_role():
    meta = stamp_metadata(role="chat", agent_id="a", text="小明是画师。喜欢猫")
    assert meta["lm_domain"] == "chat"
    assert meta["lm_sensitivity"] == "internal"
    assert meta["lm_summary"] == "小明是画师。"


def test_template_grants(tmp_path):
    store = AuthStore(str(tmp_path / "m.db"))
    store.create_agent("claw1", role="code")
    result = apply_template(store, "claw1", "code", "code-pair-chat-isolated")
    spaces = {g["space_id"] for g in result["grants"]}
    assert spaces == {"code", "chat", "shared"}
    assert store.agent_role("claw1") == "code"


@pytest_asyncio.fixture()
async def tools(tmp_path, monkeypatch):
    monkeypatch.setenv("LM_MULTI_AGENT", "1")
    db = str(tmp_path / "m.db")
    service = MemoryService.from_env(db)
    await service.initialize()
    store = AuthStore(db)
    for agent, role in (("claw1", "code"), ("claw2", "code"), ("astr", "chat")):
        store.create_agent(agent, role=role)
        apply_template(store, agent, role, "code-pair-chat-isolated")
    yield MemoryTools(service, db, auth_store=store), db
    await service.close()


def _ctx(agent, spaces):
    identity = AgentIdentity(
        agent_id=agent,
        token_id="t",
        grants=tuple(SpaceGrant(s, can_read=True, can_write=True) for s in spaces),
        default_space_id=spaces[0],
    )
    return RequestContext(identity=identity, request_id="r")


@pytest.mark.asyncio
async def test_cross_domain_end_to_end(tools):
    tools, db = tools
    code_ctx = _ctx("claw1", ("code", "chat", "shared"))
    chat_ctx = _ctx("astr", ("chat", "code", "shared"))
    await tools.remember(
        "livingmemory 项目进度：W2c 已完成。内部实现细节 CODE-SECRET-TAIL",
        namespace="code",
        kind="progress",
        title="livingmemory 进度",
        summary="W2c 已完成",
        status="done",
        ctx=code_ctx,
    )
    await tools.remember(
        "部署密钥轮换记录 KEY-TAIL",
        namespace="code",
        sensitivity="secret",
        kind="progress",
        title="密钥",
        summary="密钥轮换",
        ctx=code_ctx,
    )
    await tools.remember(
        "小明是群里的画师。闲聊原文 CHAT-TAIL",
        namespace="chat",
        kind="person",
        title="小明",
        summary="群里的画师",
        ctx=chat_ctx,
    )
    await tools.remember(
        "今天群里聊了天气 WEATHER-TAIL",
        namespace="chat",
        kind="note",
        ctx=chat_ctx,
    )

    # chat 侧问代码进度：只拿到投影，无原文、无 secret
    got = await tools.recall("livingmemory 进度", ctx=chat_ctx)
    blob = str(got)
    assert "W2c 已完成" in blob
    assert "CODE-SECRET-TAIL" not in blob
    assert "KEY-TAIL" not in blob
    assert any(h["projected"] for h in got["hits"])

    # code 侧问群友：人物投影可见，闲聊流水不可见
    got = await tools.recall("小明", ctx=code_ctx)
    blob = str(got)
    assert "群里的画师" in blob
    assert "CHAT-TAIL" not in blob
    got = await tools.recall("天气", ctx=code_ctx)
    assert "WEATHER-TAIL" not in str(got)

    # 同域原文互通：claw2 读 claw1 的 code 原文
    claw2 = _ctx("claw2", ("code", "chat", "shared"))
    got = await tools.recall("livingmemory 进度", namespace="code", ctx=claw2)
    assert "CODE-SECRET-TAIL" in str(got)

    # 审计有跨域记录
    audit = CrossDomainAudit(db).list_recent(50)
    assert audit
    assert all(a["mode"] in ("projection", "full") for a in audit)
    assert any(a["agent_id"] == "astr" and a["mode"] == "projection" for a in audit)


@pytest.mark.asyncio
async def test_shared_write_requires_grant(tools):
    tools, _db = tools
    no_shared = _ctx("claw1", ("code",))
    with pytest.raises(Exception):
        await tools.remember(
            "共享一条", namespace="code", domain="shared", ctx=no_shared
        )
