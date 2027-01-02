"""Aggregate multi-hop recall expansion (P1, orchestration layer).

Aggregate questions ("起过哪几个名字", "一共有几样", "how many ... in
total") need several evidence memories, but a single retrieval pass
ranks near-duplicates of the strongest match first and starves the
rest.  When aggregate intent is detected, entities from the first-hop
hits seed a bounded second hop: at most 3 entity queries, second-hop
hits must literally contain the entity (noise gate), and the merged
list still truncates to the caller's k - expansion widens the pool,
it does not inflate the material budget.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

MAX_ENTITY_QUERIES = 3
MAX_ENTITIES = 4

_AGGREGATE_RE = re.compile(
    r"哪几个|哪几样|几样|几个|一共|总共|全部|所有|历次|前后|分别|列出|"
    r"都有哪些|有哪些|几次|几回|how many|list all|in total|all of the",
    re.IGNORECASE,
)
_QUOTED_RE = re.compile(r"[《「『\"“]([^《》「」『』\"”]{2,20})[》」』\"”]")
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,}")
_CJK_RUN_RE = re.compile(r"[一-鿿]{2,}")
_STOP = {
    "什么",
    "怎么",
    "为什么",
    "这个",
    "那个",
    "一下",
    "时候",
    "现在",
    "今天",
    "昨天",
    "明天",
    "我们",
    "你们",
    "他们",
    "可以",
    "没有",
    "就是",
    "还是",
    "已经",
    "觉得",
    "知道",
    "真的",
    "有点",
    "比较",
}


def has_aggregate_intent(query: str) -> bool:
    return bool(_AGGREGATE_RE.search(query or ""))


def extract_entities(hits: list[Any], query: str) -> list[str]:
    """Salient entities from first-hop hits, most-supported first.

    Sources, in trust order: caller metadata (topics / key_facts),
    quoted spans, latin identifiers, then CJK trigrams/bigrams that
    recur across at least two hits.  Query terms themselves are
    excluded - re-querying them would just repeat the first hop.
    """
    query_text = query or ""
    candidates: Counter[str] = Counter()
    for hit in hits:
        metadata = hit.metadata or {}
        for key in ("topics", "key_facts"):
            values = metadata.get(key)
            if isinstance(values, list):
                for value in values:
                    if isinstance(value, str) and 2 <= len(value) <= 20:
                        candidates[value] += 3
        text = hit.text or ""
        for quoted in _QUOTED_RE.findall(text):
            candidates[quoted.strip()] += 2
        for latin in _LATIN_RE.findall(text):
            candidates[latin] += 1
    # Recurring CJK n-grams across hits (document frequency >= 2).
    doc_freq: Counter[str] = Counter()
    for hit in hits:
        seen: set[str] = set()
        for run in _CJK_RUN_RE.findall(hit.text or ""):
            for size in (3, 2):
                for i in range(len(run) - size + 1):
                    gram = run[i : i + size]
                    if gram not in _STOP:
                        seen.add(gram)
        doc_freq.update(seen)
    for gram, freq in doc_freq.items():
        if freq >= 2:
            candidates[gram] += freq
    ranked = sorted(
        (
            (entity, score)
            for entity, score in candidates.items()
            if entity and entity not in query_text and entity not in _STOP
        ),
        key=lambda item: (-item[1], -len(item[0]), item[0]),
    )
    # Drop entities that are substrings of a stronger kept entity.
    kept: list[str] = []
    for entity, _score in ranked:
        if any(entity in other for other in kept):
            continue
        kept.append(entity)
        if len(kept) >= MAX_ENTITIES:
            break
    return kept
