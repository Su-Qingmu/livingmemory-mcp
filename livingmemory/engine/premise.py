"""Premise / conflict annotation (P1, presentation layer only).

When the question itself carries a premise value ("来回六十，一人三十，
这样写行吗") or two returned memories disagree, the answering model
needs that flagged - otherwise it parrots the wrong premise.  This
module only *annotates* hits (``metadata["lm_premise"]``); it never
re-ranks, rewrites or drops material.

Anti-over-questioning gates (a false "your premise is wrong" is worse
than silence):

* values must share the same unit and a shared context term;
* cross-memory conflicts need a shared salient entity/topic;
* at most 3 flags per recall, top-5 hits only;
* turn markers / dates / clock times are not values.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

MAX_FLAGS = 3
_UNITS = (
    "元",
    "块钱",
    "块",
    "公里",
    "千米",
    "米",
    "天",
    "次",
    "岁",
    "斤",
    "公斤",
    "小时",
    "分钟",
    "秒",
    "个",
    "层",
    "楼",
    "%",
    "折",
    "倍",
)
_CN = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_VALUE_RE = re.compile(
    r"(\d+(?:\.\d+)?|[零一二两三四五六七八九十百]{1,6})\s*("
    + "|".join(re.escape(u) for u in _UNITS)
    + r")"
)
_CJK_RUN_RE = re.compile(r"[一-鿿]{2,}")
_STOP = {"什么", "怎么", "这个", "那个", "时候", "现在", "今天", "可以", "就是"}


def parse_cn_number(raw: str) -> float | None:
    raw = raw.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return float(raw)
    if not raw or any(ch not in _CN and ch not in "十百" for ch in raw):
        return None
    total, current = 0, 0
    for ch in raw:
        if ch in _CN:
            current = _CN[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
    return float(total + current)


def extract_values(text: str) -> list[dict[str, Any]]:
    """Number+unit mentions, excluding dates/times/turn markers."""
    cleaned = re.sub(r"\[turn\s*\d+\]", " ", text or "")
    cleaned = re.sub(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", " ", cleaned)
    cleaned = re.sub(r"\d{1,2}:\d{2}(?::\d{2})?", " ", cleaned)
    values: list[dict[str, Any]] = []
    for match in _VALUE_RE.finditer(cleaned):
        number = parse_cn_number(match.group(1))
        if number is None:
            continue
        unit = "元" if match.group(2) in ("块", "块钱") else match.group(2)
        values.append({"value": number, "unit": unit, "raw": match.group(0).strip()})
    return values


def _context_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for run in _CJK_RUN_RE.findall(text or ""):
        for size in (3, 2):
            for i in range(len(run) - size + 1):
                gram = run[i : i + size]
                if gram not in _STOP:
                    terms.add(gram)
    return terms


def annotate_premise(query: str, hits: list[Any]) -> tuple[list[Any], int]:
    """Attach lm_premise flags; returns (hits, flag_count)."""
    if not hits:
        return hits, 0
    query_values = extract_values(query)
    query_terms = _context_terms(query)
    hit_values = [extract_values(hit.text or "") for hit in hits]
    flags: dict[int, list[dict[str, Any]]] = {}
    total = 0

    def add(index: int, flag: dict[str, Any]) -> None:
        nonlocal total
        if total >= MAX_FLAGS:
            return
        flags.setdefault(index, []).append(flag)
        total += 1

    # (a) Query premise vs material: same unit, different value, and the
    # hit shares context terms with the question (same topic).
    for index, hit in enumerate(hits[:5]):
        if total >= MAX_FLAGS:
            break
        if not query_values:
            break
        shared = query_terms & _context_terms(hit.text or "")
        if len(shared) < 2:
            continue
        for qv in query_values:
            for hv in hit_values[index]:
                if hv["unit"] == qv["unit"] and hv["value"] != qv["value"]:
                    add(
                        index,
                        {
                            "kind": "premise_value_mismatch",
                            "unit": qv["unit"],
                            "query_value": qv["value"],
                            "material_value": hv["value"],
                            "note": (
                                f"提问中的数值（{qv['raw']}）与材料不一致"
                                f"（材料：{hv['raw']}），以材料为准核对"
                            ),
                        },
                    )
                    break
            if index in flags:
                break

    # (b) Cross-memory conflict: same unit, different values, shared
    # salient term between the two memories.
    for i in range(min(len(hits), 5)):
        if total >= MAX_FLAGS:
            break
        for j in range(i + 1, min(len(hits), 5)):
            if total >= MAX_FLAGS:
                break
            shared = _context_terms(hits[i].text or "") & _context_terms(
                hits[j].text or ""
            )
            # Require a 3-char shared term (entity-like), not just bigrams.
            if not any(len(term) == 3 for term in shared):
                continue
            conflict = None
            for va in hit_values[i]:
                for vb in hit_values[j]:
                    if va["unit"] == vb["unit"] and va["value"] != vb["value"]:
                        conflict = (va, vb)
                        break
                if conflict:
                    break
            if conflict is None:
                continue
            va, vb = conflict
            for index, mine, other, other_hit in (
                (i, va, vb, hits[j]),
                (j, vb, va, hits[i]),
            ):
                add(
                    index,
                    {
                        "kind": "material_conflict",
                        "unit": mine["unit"],
                        "material_value": mine["value"],
                        "other_memory_id": other_hit.memory_id,
                        "other_value": other["value"],
                        "note": (
                            f"材料间数值不一致（本条 {mine['raw']}，"
                            f"另一条 {other['raw']}），注意新旧/口径"
                        ),
                    },
                )
    if not flags:
        return hits, 0
    out = []
    for index, hit in enumerate(hits):
        if index in flags:
            metadata = dict(hit.metadata or {})
            metadata["lm_premise"] = flags[index]
            out.append(replace(hit, metadata=metadata))
        else:
            out.append(hit)
    return out, total
