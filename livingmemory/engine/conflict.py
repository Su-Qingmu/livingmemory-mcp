"""Ingestion-time conflict supersession detection (M4 completion).

When a new memory explicitly states a change ("改成叫叮当了", "不再住
宿舍，搬到校外了", "更正：尾插是五十元") and an older active memory in
the same space carries the superseded value for the same entity, the
old memory is marked superseded by the new one instead of both staying
active and contradicting each other at recall time.

Conservative by design - every gate must pass:

* explicit change marker in the new text;
* shared salient entity (topic, quoted span, latin id, or CJK trigram);
* an actual value conflict (same unit, different number), a negation
  flip, or a rename pattern;
* same space, persona-compatible, old memory still active.

Anything weaker is left alone; premise annotation at recall time is
the safety net for conflicts this misses.
"""

from __future__ import annotations

import re
from typing import Any

from livingmemory.engine.premise import extract_values

MAX_SUPERSEDE_PER_WRITE = 3

# Strong markers only: weak ones (换了/现在是/搬到) fire constantly in
# narrative text and mass-supersede unrelated memories.
_CHANGE_RE = re.compile(
    r"改成|换成|改名|更正|纠正|作废|不再是|changed to|renamed|correction",
    re.IGNORECASE,
)
MAX_NEW_TEXT_CHARS = 400
_RENAME_RE = re.compile(r"(?:改成|换成|改名(?:叫|为)?|现在叫)\s*([^\s，。！？]{1,12})")
_QUOTED_RE = re.compile(r"[《「『\"“]([^《》「」『』\"”]{2,20})[》」』\"”]")
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,}")
_CJK_RUN_RE = re.compile(r"[一-鿿]{3,}")
_NEGATION_RE = re.compile(r"不再|取消|不用了|no longer|cancelled", re.IGNORECASE)
_STOP_TRIGRAMS = {"现在是", "已经换", "改成叫", "换成叫", "更新一", "新一下"}


def has_change_marker(text: str) -> bool:
    return bool(_CHANGE_RE.search(text or ""))


def _entities(text: str, metadata: dict[str, Any] | None) -> set[str]:
    entities: set[str] = set()
    meta = metadata or {}
    for key in ("topics", "key_facts"):
        values = meta.get(key)
        if isinstance(values, list):
            entities.update(v for v in values if isinstance(v, str) and len(v) >= 2)
    entities.update(m.strip() for m in _QUOTED_RE.findall(text or ""))
    entities.update(_LATIN_RE.findall(text or ""))
    for run in _CJK_RUN_RE.findall(text or ""):
        for i in range(len(run) - 2):
            gram = run[i : i + 3]
            if gram not in _STOP_TRIGRAMS:
                entities.add(gram)
    return entities


def _value_conflict(new_text: str, old_text: str) -> bool:
    new_values = extract_values(new_text)
    old_values = extract_values(old_text)
    return any(
        nv["unit"] == ov["unit"] and nv["value"] != ov["value"]
        for nv in new_values
        for ov in old_values
    )


def find_superseded(
    new_text: str,
    new_metadata: dict[str, Any] | None,
    candidates: list[Any],
    *,
    new_memory_id: int,
    persona_id: str | None = None,
) -> list[tuple[int, str]]:
    """Return [(old_memory_id, reason)] the new memory supersedes."""
    if not has_change_marker(new_text):
        return []
    if len(new_text or "") > MAX_NEW_TEXT_CHARS:
        # Long narrative turns mention changes in passing; only short,
        # focused memories (extracted facts) may supersede others.
        return []
    new_entities = _entities(new_text, new_metadata)
    rename = _RENAME_RE.search(new_text)
    negation = bool(_NEGATION_RE.search(new_text))
    out: list[tuple[int, str]] = []
    for doc in candidates:
        if doc.memory_id is None or int(doc.memory_id) == new_memory_id:
            continue
        if doc.status != "active":
            continue
        if (
            persona_id is not None
            and doc.persona_id is not None
            and doc.persona_id != persona_id
        ):
            continue
        shared = new_entities & _entities(doc.text, doc.metadata)
        strong_shared = {
            e for e in shared if len(e) >= 4 or not e.isascii() and len(e) >= 3
        }
        if len(shared) < 3 and not strong_shared:
            continue
        reason = None
        if _value_conflict(new_text, doc.text):
            reason = "value_conflict"
        elif rename and "叫" in doc.text and rename.group(1) not in doc.text:
            reason = "rename"
        elif negation and not _NEGATION_RE.search(doc.text):
            reason = "negation_flip"
        if reason is None:
            continue
        out.append((int(doc.memory_id), reason))
        if len(out) >= MAX_SUPERSEDE_PER_WRITE:
            break
    return out
