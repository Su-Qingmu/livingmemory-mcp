"""多 Agent 记忆互联 beta：域 / 敏感级 / 跨域摘要投影 / 审计。

边界模型（默认保守，见 docs/standalone/multi-agent-beta.md）：

* 每条记忆在 metadata 里带 ``lm_domain``（code|chat|shared）、
  ``lm_sensitivity``（public|internal|secret）、``lm_source_agent``、
  ``lm_kind``、``lm_title``、``lm_summary``、``lm_status``。
* 同域可读原文；shared 域对有 grant 者可读原文（secret 除外）；
  跨域只给确定性摘要投影（标题+一句话摘要+标签+状态+时间），
  原文不出域；secret 跨域完全不可见。
* code 角色跨域只看 chat 的人物/背景类；chat 角色跨域只看 code 的
  进度/里程碑类。其余跨域条目直接隐藏，不给存在性提示。
* 投影是字段白名单+截断，不依赖 LLM。它是防泄露边界，
  不是语义脱敏：标题/摘要本身写了什么，跨域就能看到什么。

审计 SQL 在 ``livingmemory/storage/audit_store.py``（P0 归位），
本模块只保留域/敏感级策略与投影逻辑并再导出 CrossDomainAudit。

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import re
from typing import Any

from livingmemory.storage.audit_store import CrossDomainAudit

ROLES = ("code", "chat", "admin")
DOMAINS = ("code", "chat", "shared")
SENSITIVITIES = ("public", "internal", "secret")
# code 侧跨域可见的 chat 类别（人物背景，不读闲聊流水）
CHAT_KINDS_FOR_CODE = frozenset({"person", "background", "profile", "preference"})
# chat 侧跨域可见的 code 类别（进度，不读代码内容）
CODE_KINDS_FOR_CHAT = frozenset({"progress", "milestone", "status", "release"})
TITLE_MAX = 60
SUMMARY_MAX = 120

TEMPLATES: dict[str, dict[str, Any]] = {
    "code-pair-chat-isolated": {
        "label": "代码双机互通 + 聊天隔离（推荐）",
        "description": "两个 code agent 共享 code 域原文；chat 只看 code 进度投影；"
        "code 只看 chat 人物背景投影；shared 三方原文互通（secret 除外）。",
        "grants": {
            "code": [
                ("code", True, True),
                ("chat", True, False),
                ("shared", True, True),
            ],
            "chat": [
                ("chat", True, True),
                ("code", True, False),
                ("shared", True, True),
            ],
            "admin": [
                ("code", True, True),
                ("chat", True, True),
                ("shared", True, True),
            ],
        },
    },
    "strict-isolation": {
        "label": "严格隔离（只共享 shared）",
        "description": "code/chat 互不可见对方域，只通过 shared 域互通。",
        "grants": {
            "code": [("code", True, True), ("shared", True, True)],
            "chat": [("chat", True, True), ("shared", True, True)],
            "admin": [
                ("code", True, True),
                ("chat", True, True),
                ("shared", True, True),
            ],
        },
    },
    "open-shared": {
        "label": "全互通（仍守 secret 与投影）",
        "description": "三方 grant 全开，但跨域仍只给投影、secret 仍不出域。",
        "grants": {
            "code": [
                ("code", True, True),
                ("chat", True, True),
                ("shared", True, True),
            ],
            "chat": [
                ("chat", True, True),
                ("code", True, True),
                ("shared", True, True),
            ],
            "admin": [
                ("code", True, True),
                ("chat", True, True),
                ("shared", True, True),
            ],
        },
    },
}


def default_domain(role: str | None) -> str:
    return role if role in ("code", "chat") else "shared"


def derive_summary(text: str, explicit: str | None = None) -> str:
    if explicit:
        return explicit.strip()[:SUMMARY_MAX]
    first = re.split(r"(?<=[。！？])|(?<=[.!?])\s+|\n", text.strip(), maxsplit=1)[0]
    return first.strip()[:SUMMARY_MAX]


def derive_title(text: str, explicit: str | None = None) -> str:
    if explicit:
        return explicit.strip()[:TITLE_MAX]
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    return first_line.strip()[:TITLE_MAX]


def stamp_metadata(
    *,
    role: str | None,
    agent_id: str,
    text: str,
    domain: str | None = None,
    sensitivity: str | None = None,
    kind: str | None = None,
    title: str | None = None,
    summary: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    domain = domain or default_domain(role)
    if domain not in DOMAINS:
        raise ValueError(f"domain 必须是 {DOMAINS} 之一，收到 {domain!r}")
    sensitivity = sensitivity or "internal"
    if sensitivity not in SENSITIVITIES:
        raise ValueError(
            f"sensitivity 必须是 {SENSITIVITIES} 之一，收到 {sensitivity!r}"
        )
    meta: dict[str, Any] = {
        "lm_domain": domain,
        "lm_sensitivity": sensitivity,
        "lm_source_agent": agent_id,
        "lm_kind": (kind or "note").strip().lower(),
        "lm_title": derive_title(text, title),
        "lm_summary": derive_summary(text, summary),
    }
    if status:
        meta["lm_status"] = status.strip()[:60]
    return meta


def memory_labels(hit: Any) -> dict[str, str]:
    meta = hit.metadata or {}
    domain = str(meta.get("lm_domain") or "")
    if domain not in DOMAINS:
        # 旧记忆无标签：按所在 space 猜域，敏感级按 internal 保守处理
        domain = hit.space_id if hit.space_id in DOMAINS else "shared"
    sensitivity = str(meta.get("lm_sensitivity") or "internal")
    if sensitivity not in SENSITIVITIES:
        sensitivity = "internal"
    return {
        "domain": domain,
        "sensitivity": sensitivity,
        "kind": str(meta.get("lm_kind") or "note").lower(),
        "source_agent": str(meta.get("lm_source_agent") or ""),
    }


def visibility(role: str | None, agent_id: str, hit: Any) -> str:
    """Return 'full' | 'projection' | 'hidden' for this reader."""
    if role in (None, "", "admin") or agent_id == "mcp-local":
        return "full"
    labels = memory_labels(hit)
    domain, sensitivity, kind = labels["domain"], labels["sensitivity"], labels["kind"]
    if labels["source_agent"] and labels["source_agent"] == agent_id:
        return "full"
    if domain == "shared":
        return "hidden" if sensitivity == "secret" else "full"
    if domain == role:
        return "full"
    # 跨域
    if sensitivity == "secret":
        return "hidden"
    if role == "code" and domain == "chat":
        return "projection" if kind in CHAT_KINDS_FOR_CODE else "hidden"
    if role == "chat" and domain == "code":
        return "projection" if kind in CODE_KINDS_FOR_CHAT else "hidden"
    return "hidden"


def project_hit(hit: Any) -> dict[str, Any]:
    """确定性摘要投影：字段白名单，原文不进入返回值。"""
    meta = hit.metadata or {}
    labels = memory_labels(hit)
    title = str(meta.get("lm_title") or "")[:TITLE_MAX] or "未命名记忆"
    summary = str(meta.get("lm_summary") or "")[:SUMMARY_MAX]
    tags = meta.get("topics") or meta.get("lm_topics") or []
    if not isinstance(tags, list):
        tags = []
    return {
        "id": hit.memory_id,
        "text": summary,
        "title": title,
        "summary": summary,
        "tags": [str(t)[:40] for t in tags[:8]],
        "status": str(meta.get("lm_status") or "")[:60] or None,
        "score": hit.score,
        "namespace": hit.space_id,
        "route": hit.route,
        "created_at": hit.created_at,
        "importance": hit.importance,
        "domain": labels["domain"],
        "sensitivity": labels["sensitivity"],
        "kind": labels["kind"],
        "source_agent": labels["source_agent"] or None,
        "projected": True,
        "metadata": {
            "lm_domain": labels["domain"],
            "lm_sensitivity": labels["sensitivity"],
            "lm_kind": labels["kind"],
        },
    }


def hit_annotations(hit: Any) -> list[dict[str, Any]]:
    """P1 annotations (due surfacing / premise flags) for presentation."""
    meta = hit.metadata or {}
    annotations: list[dict[str, Any]] = []
    due = meta.get("lm_due_surface")
    if isinstance(due, dict):
        annotations.append({"kind": "due_surface", **due})
    premise = meta.get("lm_premise")
    if isinstance(premise, list):
        annotations.extend(item for item in premise if isinstance(item, dict))
    return annotations


def full_hit(hit: Any) -> dict[str, Any]:
    labels = memory_labels(hit)
    return {
        "id": hit.memory_id,
        "text": hit.text,
        "score": hit.score,
        "namespace": hit.space_id,
        "route": hit.route,
        "created_at": hit.created_at,
        "importance": hit.importance,
        "domain": labels["domain"],
        "sensitivity": labels["sensitivity"],
        "kind": labels["kind"],
        "source_agent": labels["source_agent"] or None,
        "projected": False,
        "annotations": hit_annotations(hit),
        "metadata": hit.metadata,
    }


def apply_template(
    store: Any, agent_id: str, role: str, template: str
) -> dict[str, Any]:
    """按模板给 agent 发 grants（角色决定拿哪一行）。"""
    if template not in TEMPLATES:
        raise ValueError(f"未知模板 {template!r}，可选 {sorted(TEMPLATES)}")
    if role not in ROLES:
        raise ValueError(f"role 必须是 {ROLES} 之一，收到 {role!r}")
    applied = []
    for space, can_read, can_write in TEMPLATES[template]["grants"][role]:
        applied.append(
            store.grant(agent_id, space, can_read=can_read, can_write=can_write)
        )
    return {"agent_id": agent_id, "role": role, "template": template, "grants": applied}


def policy_summary() -> dict[str, Any]:
    return {
        "roles": list(ROLES),
        "domains": list(DOMAINS),
        "sensitivities": list(SENSITIVITIES),
        "chat_kinds_for_code": sorted(CHAT_KINDS_FOR_CODE),
        "code_kinds_for_chat": sorted(CODE_KINDS_FOR_CHAT),
        "templates": {
            k: {"label": v["label"], "description": v["description"]}
            for k, v in TEMPLATES.items()
        },
    }


__all__ = [
    "ROLES",
    "DOMAINS",
    "SENSITIVITIES",
    "TEMPLATES",
    "CrossDomainAudit",
    "apply_template",
    "default_domain",
    "full_hit",
    "memory_labels",
    "policy_summary",
    "project_hit",
    "stamp_metadata",
    "visibility",
]
