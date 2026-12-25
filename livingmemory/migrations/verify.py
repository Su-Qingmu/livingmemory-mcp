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
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from livingmemory.ports.types import DocumentQuery

from .documents_importer import ALL_STATUSES, convert_row
from .legacy_reader import LegacyDatabaseReader, LegacyDocumentRow

#: The reconciliation compares the WHOLE migrated row set (see
#: documents_importer.ALL_STATUSES): a legacy database legitimately contains
#: archived / superseded / deleted documents (they were migrated as well),
#: while the default read query returns only the active rows.  Reading only
#: those would report the migrated non-active rows as "missing in target"
#: and fail the --validate gate on a migration that was in fact complete.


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


def _expected_docs(
    rows: Iterable[LegacyDocumentRow],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Convert every convertible source row once; returns {doc_id: doc} + failure ids."""
    docs: dict[str, Any] = {}
    failed: dict[str, int] = {}
    for row in rows:
        try:
            result = convert_row(row)
        except ValueError:
            failed[
                f"legacy-{row.id:d}" if not row.doc_id else str(row.doc_id).strip()
            ] = int(row.id)
            continue
        docs[result.doc.doc_id] = result.doc
    return docs, failed


async def _target_docs(store: Any) -> list[Any]:
    """Every migrated document, whatever its status (see ALL_STATUSES)."""
    out: list[Any] = []
    async for doc in store.iterate(DocumentQuery(statuses=ALL_STATUSES)):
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
    matched_ids = [
        doc_id
        for doc_id in (d.doc_id for d in expected.values())
        if doc_id in target_by_doc_id
    ]
    checksum_pairs = [
        (doc_id, target_by_doc_id[doc_id].text) for doc_id in sorted(matched_ids)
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
                    result.field_diffs.append(
                        {
                            "doc_id": doc_id,
                            "field": fname,
                            "source": sv,
                            "target": dv,
                        }
                    )
        result.sample_size = len(sample)

    # -- supersede chain integrity on the target ------------------------------
    memory_ids = {d.memory_id for d in target}
    for doc in target:
        if doc.superseded_by is not None:
            result.chain_checked += 1
            if doc.superseded_by not in memory_ids:
                result.chain_broken += 1

    return result


# ---------------------------------------------------------------------------
# M1.5 relationship integrity (ADR-023)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RelationSpec:
    """One relation the M1.5 migration has to reconcile."""

    name: str
    child_table: str
    child_column: str
    parent_table: str
    parent_column: str


#: The relations required by ADR-023 (first seven) plus the additional
#: document references that the import remaps into the new id space.
RELATION_SPECS: tuple[RelationSpec, ...] = (
    RelationSpec(
        "memory_atoms.parent_memory_id -> documents.id",
        "memory_atoms",
        "parent_memory_id",
        "documents",
        "id",
    ),
    RelationSpec(
        "graph_edges.source_node_id -> graph_nodes.id",
        "graph_edges",
        "source_node_id",
        "graph_nodes",
        "id",
    ),
    RelationSpec(
        "graph_edges.target_node_id -> graph_nodes.id",
        "graph_edges",
        "target_node_id",
        "graph_nodes",
        "id",
    ),
    RelationSpec(
        "graph_entries.edge_id -> graph_edges.id",
        "graph_entries",
        "edge_id",
        "graph_edges",
        "id",
    ),
    RelationSpec(
        "graph_entry_nodes.entry_id -> graph_entries.id",
        "graph_entry_nodes",
        "entry_id",
        "graph_entries",
        "id",
    ),
    RelationSpec(
        "graph_entry_nodes.node_id -> graph_nodes.id",
        "graph_entry_nodes",
        "node_id",
        "graph_nodes",
        "id",
    ),
    RelationSpec(
        "messages.session_id -> sessions.session_id",
        "messages",
        "session_id",
        "sessions",
        "session_id",
    ),
    RelationSpec(
        "memory_profile_history.profile_id -> memory_profiles.id",
        "memory_profile_history",
        "profile_id",
        "memory_profiles",
        "id",
    ),
    RelationSpec(
        "memory_sources.memory_id -> documents.id",
        "memory_sources",
        "memory_id",
        "documents",
        "id",
    ),
    RelationSpec(
        "graph_edges.source_memory_id -> documents.id",
        "graph_edges",
        "source_memory_id",
        "documents",
        "id",
    ),
    RelationSpec(
        "graph_entries.source_memory_id -> documents.id",
        "graph_entries",
        "source_memory_id",
        "documents",
        "id",
    ),
    RelationSpec(
        "graph_entries.vector_doc_id -> documents.id",
        "graph_entries",
        "vector_doc_id",
        "documents",
        "id",
    ),
    RelationSpec(
        "external_api_idempotency.memory_id -> documents.id",
        "external_api_idempotency",
        "memory_id",
        "documents",
        "id",
    ),
)


@dataclass(slots=True)
class RelationResult:
    """Counted result of one relation check (never silently dropped)."""

    name: str
    child_table: str = ""
    child_column: str = ""
    parent_table: str = ""
    parent_column: str = ""
    checked: int = 0
    null_refs: int = 0
    dangling: int = 0
    #: rows of the child table that could not be imported at all
    failed_rows: int = 0
    #: references that could not be remapped into the new id space
    unresolved_remap: int = 0
    #: internal: the ids of every dangling child row (not serialized)
    dangling_ids: list[Any] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "child_table": self.child_table,
            "child_column": self.child_column,
            "parent_table": self.parent_table,
            "parent_column": self.parent_column,
            "checked": self.checked,
            "null_refs": self.null_refs,
            "dangling": self.dangling,
            "failed_rows": self.failed_rows,
            "unresolved_remap": self.unresolved_remap,
            "samples": self.samples,
        }


def evaluate_relation(
    spec: RelationSpec,
    child_rows: Iterable[tuple[Any, Any]],
    parent_ids: set[Any],
    *,
    extra_dangling: Iterable[tuple[Any, Any]] = (),
    sample_limit: int = 5,
) -> RelationResult:
    """Count the dangling references of one relation.

    child_rows: (child_id, referenced_value) pairs.
    parent_ids: the set of valid parent keys.
    extra_dangling: (child_id, referenced_value) pairs that stayed
    dangling although their value happens to exist in the checked id
    space (a remap that could not be resolved).
    NULL references are counted separately (they are not dangling).
    """
    result = RelationResult(
        name=spec.name,
        child_table=spec.child_table,
        child_column=spec.child_column,
        parent_table=spec.parent_table,
        parent_column=spec.parent_column,
    )
    # a composite primary key is a list, so membership uses a list here
    seen_dangling: list[Any] = []
    for child_id, value in child_rows:
        if value is None:
            result.null_refs += 1
            continue
        result.checked += 1
        if value in parent_ids:
            continue
        result.dangling += 1
        result.dangling_ids.append(child_id)
        seen_dangling.append(child_id)
        if len(result.samples) < sample_limit:
            result.samples.append(
                {
                    "child_id": child_id,
                    "missing_parent": value,
                }
            )
    result.unresolved_remap = len(list(extra_dangling))
    for child_id, value in extra_dangling:
        if child_id in seen_dangling:
            continue
        result.dangling += 1
        result.dangling_ids.append(child_id)
        if len(result.samples) < sample_limit:
            result.samples.append(
                {
                    "child_id": child_id,
                    "missing_parent": value,
                }
            )
    return result
