"""Evidence-first presentation compression (P1, presentation layer only).

Long memories are trimmed at sentence level before they reach the caller:
sentences carrying query terms, numbers/dates, negations or correction
markers are evidence and survive; filler is dropped.  The stored memory
is never modified, k is never increased, and ranking is untouched - this
only changes how much material each returned hit presents, so the
answering model spends its context on evidence instead of redundancy.

Every compressed hit is annotated (``metadata["lm_evidence"]``) with
before/after character and estimated-token counts, and the search
diagnostics aggregate the token impact.
"""

from __future__ import annotations

import math
import re
from typing import Any

# Only long material is trimmed; short hits pass through byte-identical.
COMPRESS_MIN_CHARS = 360
MAX_SENTENCES = 6
MAX_CHARS = 720

_SENTENCE_RE = re.compile(r"[^。！？!?\n;；]+[。！？!?;；]?")
_LATIN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{1,}")
_CJK_RE = re.compile(r"[一-鿿]+")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_EVIDENCE_CUE_RE = re.compile(
    r"不是|没有|不再|改成|换成|其实|因为|所以|但是|不过|已经|取消|"
    r"约定|答应|记得|截止|到期|not\b|never|instead|because|actually",
    re.IGNORECASE,
)
_STOP_BIGRAMS = {
    "什么",
    "怎么",
    "为什么",
    "是不是",
    "有没有",
    "可以",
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
}


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_RE.findall(text or "") if s.strip()]


def query_terms(query: str) -> set[str]:
    terms: set[str] = set()
    for word in _LATIN_RE.findall((query or "").lower()):
        terms.add(word)
    for run in _CJK_RE.findall(query or ""):
        for i in range(len(run) - 1):
            bigram = run[i : i + 2]
            if bigram not in _STOP_BIGRAMS:
                terms.add(bigram)
        if len(run) == 1:
            terms.add(run)
    return terms


def _sentence_score(sentence: str, terms: set[str]) -> float:
    score = 0.0
    lowered = sentence.lower()
    for term in terms:
        if term in lowered:
            score += 2.0
    if _NUMBER_RE.search(sentence):
        score += 1.0
    if _EVIDENCE_CUE_RE.search(sentence):
        score += 1.0
    if re.search(r"\d{4}[-/年]\d{1,2}|\d{1,2}月\d{1,2}[日号]", sentence):
        score += 1.0
    return score


def compress_text(
    text: str,
    query: str,
    *,
    seen_sentences: set[str] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Trim one hit's presented text; returns (text, annotation|None).

    ``seen_sentences`` carries verbatim sentences already presented by
    earlier (higher-ranked) hits; repeats are dropped here so the same
    evidence is not paid for twice.  The first sentence is always kept
    as the context anchor; the single best evidence sentence is moved
    to the front, the rest keep their original order.
    """
    if not text or len(text) <= COMPRESS_MIN_CHARS:
        return text, None
    sentences = split_sentences(text)
    if len(sentences) <= 2:
        return text, None
    terms = query_terms(query)
    seen = seen_sentences if seen_sentences is not None else set()
    scored = [
        (index, sentence, _sentence_score(sentence, terms))
        for index, sentence in enumerate(sentences)
    ]
    # Rank: score desc, earlier position wins ties.  Anchor (index 0) and
    # the top evidence sentence are mandatory keeps.
    ranked = sorted(scored, key=lambda item: (-item[2], item[0]))
    keep: dict[int, str] = {0: sentences[0]}
    if ranked and ranked[0][2] > 0:
        keep[ranked[0][0]] = ranked[0][1]
    for index, sentence, score in ranked:
        if len(keep) >= MAX_SENTENCES:
            break
        if score <= 0 and len(keep) >= 3:
            break
        normalized = re.sub(r"\s+", "", sentence)
        if index != 0 and normalized in seen:
            continue
        keep[index] = sentence

    # Char budget: drop lowest-scored non-anchor sentences until it fits.
    def _total() -> int:
        return sum(len(s) for s in keep.values())

    if _total() > MAX_CHARS:
        droppable = sorted(
            (item for item in scored if item[0] in keep and item[0] != 0),
            key=lambda item: (item[2], -item[0]),
        )
        for index, _sentence, _score in droppable:
            if _total() <= MAX_CHARS or len(keep) <= 2:
                break
            del keep[index]
    if len(keep) >= len(sentences):
        return text, None
    best_index = ranked[0][0] if ranked and ranked[0][2] > 0 else None
    ordered = sorted(keep)
    if best_index is not None and best_index in keep and best_index != 0:
        ordered = [best_index] + [i for i in ordered if i != best_index]
    presented = " … ".join(keep[i] for i in ordered)
    for sentence in keep.values():
        seen.add(re.sub(r"\s+", "", sentence))
    annotation = {
        "compressed": True,
        "original_chars": len(text),
        "presented_chars": len(presented),
        "est_tokens_before": estimate_tokens(text),
        "est_tokens_after": estimate_tokens(presented),
        "sentences_kept": len(keep),
        "sentences_total": len(sentences),
    }
    return presented, annotation
