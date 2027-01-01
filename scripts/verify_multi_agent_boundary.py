"""三机 ZeroTier 边界本地模拟验证（P2，可重复运行）。

在单机上模拟三台主机共用一个记忆服务：两个 code Agent
（code-alpha / code-beta）+ 一个 chat Agent（chat-gamma），各自
独立 token、独立 MemoryTools 实例（模拟三个客户端进程），身份经
AuthStore.resolve_sync 从 token 解析（与 HTTP AuthMiddleware 同一
路径），模板 ``code-pair-chat-isolated``。全部示例虚构。

验证：代码双机原文互通、聊天隔离（闲聊流水 code 侧不可见）、
secret 跨域不可见、跨域只给摘要投影且字段白名单、直接指定对方
namespace 不能绕过、跨域写/删被 grant 拒绝、跨域审计有记录且
不含内容、token 吊销即失效。

**未真机**：本脚本不验证 ZeroTier 网络本身（成员授权、隧道、
防火墙、跨机延迟/断线重连）。真机步骤见
docs/standalone/multi-agent-beta.md「真机验证清单」。

Examples::

    python scripts/verify_multi_agent_boundary.py
    python scripts/verify_multi_agent_boundary.py --json
    python scripts/verify_multi_agent_boundary.py --db /tmp/sim.db

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("LM_MULTI_AGENT", "1")

from livingmemory.auth import AuthStore  # noqa: E402
from livingmemory.engine.service import MemoryService  # noqa: E402
from livingmemory.kernel.text_processor import TextProcessor  # noqa: E402
from livingmemory.mcp_server import MemoryTools  # noqa: E402
from livingmemory.multi_agent import CrossDomainAudit, apply_template  # noqa: E402
from livingmemory.ports.context import RequestContext  # noqa: E402
from livingmemory.ports.errors import (  # noqa: E402
    AuthenticationError,
    PermissionDeniedError,
)

AGENTS = (
    ("code-alpha", "code"),
    ("code-beta", "code"),
    ("chat-gamma", "chat"),
)


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def check(self, name: str, passed: bool, detail: str = "") -> bool:
        self.items.append({"name": name, "passed": bool(passed), "detail": detail})
        return bool(passed)

    @property
    def ok(self) -> bool:
        return all(item["passed"] for item in self.items)


def _blob(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False)


async def run_scenario(db_path: str) -> dict[str, Any]:
    """Run the three-agent boundary scenario; return check results."""
    os.environ["LM_MULTI_AGENT"] = "1"
    checks = Checks()
    service = MemoryService(db_path, text_processor=TextProcessor(tokenizer="builtin"))
    await service.initialize()
    try:
        store = AuthStore(db_path)
        clients: dict[str, tuple[MemoryTools, RequestContext, str, str]] = {}
        for agent_id, role in AGENTS:
            store.create_agent(agent_id, role=role)
            apply_template(store, agent_id, role, "code-pair-chat-isolated")
            token_id, token = store.create_token(agent_id)
            identity = store.resolve_sync(token)
            ctx = RequestContext(identity=identity, request_id=uuid.uuid4().hex)
            # 每台"主机"一个独立工具实例（独立 role 缓存/审计句柄）。
            tools = MemoryTools(service, db_path, auth_store=store)
            clients[agent_id] = (tools, ctx, token_id, token)

        alpha, alpha_ctx, _at, _atok = clients["code-alpha"]
        beta, beta_ctx, _bt, _btok = clients["code-beta"]
        gamma, gamma_ctx, gamma_token_id, gamma_token = clients["chat-gamma"]

        progress = await alpha.remember(
            "星野书店库存系统进度：纸飞机模块已上线。实现细节 CODE-DETAIL-TAIL",
            namespace="code",
            kind="progress",
            title="库存系统进度",
            summary="纸飞机模块已上线",
            status="进行中",
            ctx=alpha_ctx,
        )
        await alpha.remember(
            "部署凭据轮换记录 SECRET-TAIL",
            namespace="code",
            sensitivity="secret",
            kind="progress",
            title="凭据轮换",
            summary="凭据已轮换",
            ctx=alpha_ctx,
        )
        await beta.remember(
            "库存系统内部实现：缓存键拼接方式 IMPL-TAIL",
            namespace="code",
            kind="note",
            ctx=beta_ctx,
        )
        await gamma.remember(
            "阿青是星野书店的店员，喜欢窗边座位。闲聊原文 PERSON-TAIL",
            namespace="chat",
            kind="person",
            title="阿青",
            summary="星野书店店员",
            ctx=gamma_ctx,
        )
        await gamma.remember(
            "今天群里聊了天气和午饭 WEATHER-TAIL",
            namespace="chat",
            kind="note",
            ctx=gamma_ctx,
        )
        await gamma.remember(
            "阿青的私人联系方式 CHAT-SECRET-TAIL",
            namespace="chat",
            sensitivity="secret",
            kind="person",
            title="阿青联系方式",
            summary="私人联系方式",
            ctx=gamma_ctx,
        )
        await gamma.remember(
            "三方约定：周五在星野书店碰头 SHARED-TAIL",
            namespace="shared",
            domain="shared",
            kind="note",
            ctx=gamma_ctx,
        )
        await alpha.remember(
            "共享域机密 SHARED-SECRET-TAIL",
            namespace="shared",
            domain="shared",
            sensitivity="secret",
            kind="note",
            ctx=alpha_ctx,
        )

        # 1. 代码双机原文互通
        got = await beta.recall("库存系统进度", namespace="code", ctx=beta_ctx)
        checks.check(
            "code双机互通: beta 读 alpha 的 code 原文",
            "CODE-DETAIL-TAIL" in _blob(got),
        )
        # 2. chat 看 code 进度只得投影
        got = await gamma.recall("库存系统进度", ctx=gamma_ctx)
        blob = _blob(got)
        checks.check(
            "chat隔离: 进度投影可见、原文不出域",
            "纸飞机模块已上线" in blob
            and "CODE-DETAIL-TAIL" not in blob
            and any(hit.get("projected") for hit in got["hits"]),
        )
        # 3. chat 看不到 code 实现细节（kind=note）
        got = await gamma.recall("缓存键拼接", ctx=gamma_ctx)
        checks.check("chat隔离: code 实现细节不可见", "IMPL-TAIL" not in _blob(got))
        # 4. secret 跨域不可见（code secret 对 chat、shared secret 对他人）
        got = await gamma.recall("凭据轮换", ctx=gamma_ctx)
        checks.check(
            "secret跨域不可见: code secret 对 chat", "SECRET-TAIL" not in _blob(got)
        )
        got = await gamma.recall("共享域机密", ctx=gamma_ctx)
        checks.check(
            "secret跨域不可见: shared secret 对 chat",
            "SHARED-SECRET-TAIL" not in _blob(got),
        )
        got = await beta.recall("共享域机密", ctx=beta_ctx)
        checks.check(
            "secret跨域不可见: shared secret 对另一 code",
            "SHARED-SECRET-TAIL" not in _blob(got),
        )
        # 5. code 看 chat 人物投影、闲聊流水与 chat secret 不可见
        got = await alpha.recall("阿青 星野书店店员", ctx=alpha_ctx)
        blob = _blob(got)
        checks.check(
            "投影脱敏: code 看人物投影、无闲聊原文",
            "星野书店店员" in blob and "PERSON-TAIL" not in blob,
        )
        got = await alpha.recall("天气 午饭", ctx=alpha_ctx)
        checks.check(
            "chat隔离: 闲聊流水 code 侧不可见", "WEATHER-TAIL" not in _blob(got)
        )
        got = await alpha.recall("阿青 私人联系方式", ctx=alpha_ctx)
        checks.check(
            "secret跨域不可见: chat secret 对 code",
            "CHAT-SECRET-TAIL" not in _blob(got),
        )
        # 6. shared 原文三方互通
        for label, tools, ctx in (
            ("alpha", alpha, alpha_ctx),
            ("beta", beta, beta_ctx),
            ("gamma", gamma, gamma_ctx),
        ):
            got = await tools.recall("周五 碰头", namespace="shared", ctx=ctx)
            checks.check(
                f"shared互通: {label} 读 shared 原文", "SHARED-TAIL" in _blob(got)
            )
        # 7. 直接指定对方 namespace 不能绕过投影
        got = await gamma.recall("库存系统进度", namespace="code", ctx=gamma_ctx)
        checks.check(
            "namespace直探不绕过: chat 指定 code 仍只得投影",
            "CODE-DETAIL-TAIL" not in _blob(got),
        )
        got = await alpha.recall("阿青", namespace="chat", ctx=alpha_ctx)
        checks.check(
            "namespace直探不绕过: code 指定 chat 仍只得投影",
            "PERSON-TAIL" not in _blob(got),
        )
        # 8. 投影字段白名单
        got = await gamma.recall("库存系统进度", ctx=gamma_ctx)
        projected = [hit for hit in got["hits"] if hit.get("projected")]
        whitelist_ok = bool(projected) and all(
            set(hit["metadata"]) <= {"lm_domain", "lm_sensitivity", "lm_kind"}
            and len(hit.get("title") or "") <= 60
            and len(hit.get("summary") or "") <= 120
            for hit in projected
        )
        checks.check("投影脱敏: 字段白名单+标题/摘要截断", whitelist_ok)
        # 9. 跨域写/删被 grant 拒绝
        try:
            await gamma.remember("越权写 code", namespace="code", ctx=gamma_ctx)
            write_blocked = False
        except PermissionDeniedError:
            write_blocked = True
        checks.check("写隔离: chat 写 code 域被拒", write_blocked)
        try:
            await alpha.remember("越权写 chat", namespace="chat", ctx=alpha_ctx)
            write_blocked = False
        except PermissionDeniedError:
            write_blocked = True
        checks.check("写隔离: code 写 chat 域被拒", write_blocked)
        try:
            await gamma.forget(progress["id"], namespace="chat", ctx=gamma_ctx)
            delete_blocked = False
        except PermissionDeniedError:
            delete_blocked = True
        checks.check("写隔离: chat 删 code 记忆被拒", delete_blocked)
        got = await beta.recall("库存系统进度", namespace="code", ctx=beta_ctx)
        checks.check("写隔离: 被拒删除后原文仍在", "CODE-DETAIL-TAIL" in _blob(got))
        # 10. 跨域审计：有投影记录、不含内容
        audit = CrossDomainAudit(db_path).list_recent(100)
        audit_blob = json.dumps(audit, ensure_ascii=False)
        checks.check(
            "跨域审计: 有投影调取记录",
            any(
                row["agent_id"] == "chat-gamma" and row["mode"] == "projection"
                for row in audit
            )
            and any(
                row["agent_id"] == "code-alpha" and row["mode"] == "projection"
                for row in audit
            ),
        )
        checks.check(
            "跨域审计: 不记录记忆内容",
            all(
                tail not in audit_blob
                for tail in (
                    "CODE-DETAIL-TAIL",
                    "PERSON-TAIL",
                    "SECRET-TAIL",
                    "WEATHER-TAIL",
                )
            ),
        )
        # 11. token 吊销即失效、伪造 token 被拒
        store.revoke_token(gamma_token_id)
        try:
            store.resolve_sync(gamma_token)
            revoked = False
        except AuthenticationError:
            revoked = True
        checks.check("token吊销: 吊销后立即失效", revoked)
        try:
            store.resolve_sync("lm_forged-token-value")
            forged_blocked = False
        except AuthenticationError:
            forged_blocked = True
        checks.check("token校验: 伪造 token 被拒", forged_blocked)

        return {
            "ok": checks.ok,
            "passed": sum(1 for item in checks.items if item["passed"]),
            "total": len(checks.items),
            "checks": checks.items,
            "note": "本地模拟，未真机（ZeroTier 网络本身未验证）",
        }
    finally:
        await service.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="三机边界本地模拟验证")
    parser.add_argument("--db", default=None, help="数据库路径（默认临时文件）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.db:
        result = asyncio.run(run_scenario(args.db))
    else:
        with tempfile.TemporaryDirectory(prefix="lm-boundary-sim-") as tmp:
            result = asyncio.run(run_scenario(os.path.join(tmp, "sim.db")))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in result["checks"]:
            mark = "PASS" if item["passed"] else "FAIL"
            print(f"[{mark}] {item['name']}")
        print(f"{result['passed']}/{result['total']} passed · {result['note']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
