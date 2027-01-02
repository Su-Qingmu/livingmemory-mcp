"""Deterministic parity query fixture generator (ADR-015 / database-migration §10).

Produces >= 200 unique queries covering the frozen categories: Chinese text,
Chinese-English mixed, in-session anaphora, keyword style and long-tail
phrasing.  Each query carries the expected legacy document ids from the
synthetic dataset so the harness can self-check before the real engines are
wired; the recall parity driver replaces these expectations with the actual
legacy-engine output once that side is available.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass

from tests_new.fixtures.legacy_db import DEFAULT_DATASET

CATEGORIES = ("chinese", "mixed", "anaphora", "keyword", "long_tail")


@dataclass(frozen=True, slots=True)
class EvalQuery:
    query: str
    category: str
    expected_doc_ids: tuple


_CJK = re.compile("[\u4e00-\u9fff]")
_PREFIXES = (
    "",
    "帮我查一下",
    "我记得",
    "之前说过",
    "刚才提到",
    "用户曾经说",
    "请回忆",
    "记录里有没有",
)
_SUFFIXES = ("", "，谢谢", "吗", "是什么", "的相关记忆", "？")


def _is_mixed(text: str) -> bool:
    return bool(_CJK.search(text)) and bool(re.search("[A-Za-z]", text))


def _category_for(text: str, variant: int) -> str:
    if _is_mixed(text):
        return "mixed"
    if _CJK.search(text):
        if variant % 3 == 2:
            return "anaphora"
        if variant % 3 == 1:
            return "long_tail"
        return "chinese"
    return "keyword"


def generate_query_set(n: int = 200, *, seed: int = 20261218) -> tuple:
    """Deterministically build `n` unique queries from the synthetic corpus."""
    if n < 1:
        raise ValueError("n must be >= 1")
    rows = list(DEFAULT_DATASET.rows)
    queries: dict = {}
    variant = 0
    guard = 0
    while len(queries) < n and guard < n * 50 + 1000:
        guard += 1
        row = rows[variant % len(rows)]
        prefix = _PREFIXES[(variant // len(rows)) % len(_PREFIXES)]
        suffix = _SUFFIXES[(variant // len(rows) // len(_PREFIXES)) % len(_SUFFIXES)]
        text = f"{prefix}{row.text}{suffix}" if (prefix or suffix) else row.text
        if text not in queries:
            queries[text] = EvalQuery(
                query=text,
                category=_category_for(row.text, variant),
                expected_doc_ids=(row.doc_id,),
            )
        variant += 1
    if len(queries) < n:
        raise RuntimeError(
            f"corpus too small for n={n}: only {len(queries)} unique queries"
        )
    items = list(queries.values())
    rng = random.Random(seed)
    rng.shuffle(items)
    return tuple(items[:n])
