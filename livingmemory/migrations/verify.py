"""Post-migration reconciliation between the legacy DB and the new store (M1-W1).

All checks go through the same layers as the import: the legacy reader for the
source side and the DocumentStore port for the target side.

Checks
------
* row counts (source converted rows vs target rows);
* text checksum: sorted (doc_id, text) pairs aggregated into one sha256 hex;
* sampled field diff (text/created_at/importance/status/session_id/
  persona_id/access_count/last_access_time/tx_from/tx_to);
* supersede chain integrity on the target (superseded_by references resolve);
* unmapped metadata key counts carried over from the importer stats.
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field
from typing import Any, Iterable

from .documents_importer import convert_row
from .legacy_reader import LegacyDocumentRow, LegacyDatabaseReader


def aggregate_checksum(pairs: Iterable[tuple[str, str]]) -> str:
    """sha256 over sorted b"doc_id\x1ftext" lines (newline-joined)."""
    lines = sorted(doc_id + "\x1f" + text for doc_id, text in pairs)
    h = hashlib.sha256()
    h.update("\n".join(lines).encode("utf-8", "surrogatepass"))
    return h.hexdigest()


@dataclass(slots=True)
class VerificationResult:
    source_rows: int = 0
    target_rows: int = 0
    matched: int = 0
    missing_in_target: int = 0
    extra_in_target: int = 0
    checksum_source: str = ""
    checksum_target: str = ""
    checksum_match: bool = False
    sample_size: int = 0
    field_diffs: list[dict[str, Any]] = field(default_factory=list)
    chain_checked: int = 0
    chain_broken: int = 0
    unmapped_metadata_keys: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_rows": self.source_rows,
            "target_rows": self.target_rows,
            "matched": self.matched,
            "missing_in_target": self.missing_in_target,
            "extra_in_target": self.extra_in_target,
            "checksum_source": self.checksum_source,
            "checksum_target": self.checksum_target,
            "checksum_match": self.checksum_match,
            "sample_size": self.sample_size,
            "field_diffs": self.field_diffs,
            "chain_checked": self.chain_checked,
            "chain_broken": self.chain_broken,
            "unmapped_metadata_keys": self.unmapped_metadata_keys,
        }


# fields compared in the sampled diff: (source-side name on MemoryDoc)
_SAMPLE_FIELDS = (
    "text",
    "created_at",
    "updated_at",
    "importance",
    "status",
    "session_id",
    "persona_id",
    "access_count",
    "last_access_time",
    "superseded_at",
    "tx_from",
    "tx_to",
)


def _expected_docs(rows: Iterable[LegacyDocumentRow]) -> tuple[dict[str, Any], dict[str, int]]:
    """Convert every convertible source row once; returns {doc_id: doc} + failure ids."""
    docs: dict[str, Any] = {}
    failed: dict[str, int] = {}
    for row in rows:
        try:
            result = convert_row(row)
        except ValueError:
            failed["legacy-%d" % row.id if not row.doc_id else str(row.doc_id).strip()] = int(row.id)
            continue
        docs[result.doc.doc_id] = result.doc
    return docs, failed


async def _target_docs(store: Any) -> list[Any]:
    out: list[Any] = []
    async for doc in store.iterate(None):
        out.append(doc)
    return out


async def reconcile(
    reader: LegacyDatabaseReader,
    store: Any,
    *,
    sample_size: int = 25,
    seed: int | None = 42,
) -> VerificationResult:
    """Full reconciliation pass. Never mutates either side."""
    result = VerificationResult()

    rows = list(reader.iterate_documents(batch_size=1000))
    expected, _failed = _expected_docs(rows)
    result.source_rows = len(rows)

    target = await _target_docs(store)
    result.target_rows = len(target)
    result.unmapped_metadata_keys = {}  # filled by the caller from importer stats

    source_pairs = [(d.doc_id, d.text) for d in expected.values()]
    result.checksum_source = aggregate_checksum(source_pairs)

    target_by_doc_id = {}
    for doc in target:
        target_by_doc_id[doc.doc_id] = doc
    matched_ids = [doc_id for doc_id in (d.doc_id for d in expected.values()) if doc_id in target_by_doc_id]
    checksum_pairs = [
        (doc_id, target_by_doc_id[doc_id].text)
        for doc_id in sorted(matched_ids)
    ]
    result.checksum_target = aggregate_checksum(checksum_pairs)
    result.matched = len(matched_ids)
    result.missing_in_target = len(expected) - len(matched_ids)
    result.extra_in_target = sum(1 for d in target if d.doc_id not in expected)

    # Checksum semantics: equal only when every matched pair has identical
    # (doc_id, text). Missing rows do not silently pass; they are reported
    # separately and keep checksum_match False when matched < source.
    result.checksum_match = (
        result.checksum_source == result.checksum_target
        and result.matched == len(expected)
        and len(matched_ids) == len(source_pairs)
    )

    # -- sampled field diff ---------------------------------------------------
    if matched_ids:
        rng = random.Random(seed)
        sample = rng.sample(matched_ids, min(max(1, sample_size), len(matched_ids)))
        for doc_id in sample:
            src = expected[doc_id]
            dst = target_by_doc_id[doc_id]
            for fname in _SAMPLE_FIELDS:
                sv = getattr(src, fname)
                dv = getattr(dst, fname)
                if sv != dv:
                    result.field_diffs.append({
                        "doc_id": doc_id,
                        "field": fname,
                        "source": sv,
                        "target": dv,
                    })
        result.sample_size = len(sample)

    # -- supersede chain integrity on the target ------------------------------
    memory_ids = {d.memory_id for d in target}
    for doc in target:
        if doc.superseded_by is not None:
            result.chain_checked += 1
            if doc.superseded_by not in memory_ids:
                result.chain_broken += 1

    return result
