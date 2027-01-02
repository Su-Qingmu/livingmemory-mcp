"""Legacy documents rows -> MemoryDoc conversion + port-based import (M1-W1).

Responsibilities
----------------
1. Convert a LegacyDocumentRow (legacy_reader) into a frozen
   livingmemory.ports.types.MemoryDoc:
   * metadata JSON keys whose semantics became physical columns are PROMOTED
     (importance/status/session_id/persona_id/access_count/last_access_time/
     superseded_by/superseded_at/confidence/origin/source_agent/valid_from/
     valid_to/observed_at) and REMOVED from the leftover metadata;
   * keys that cannot be promoted (unknown or unconvertible values) stay in
     metadata verbatim and are counted in "unmapped_metadata_keys";
   * dual-temporal inference (ADR-019, database-migration.md section 9):
       tx_from = legacy created_at (parsed; row error when neither
                 created_at nor updated_at parses),
       tx_to   = superseded_at (or NULL),
       valid_from/valid_to/observed_at = only filled when present in the
                 legacy metadata, else NULL (counted separately).
2. Import through the frozen DocumentStore port ONLY (upsert_many /
   update_fields). This module must never embed its own SQL against the
   target database.
3. Keep the supersede chain resolvable: legacy metadata "superseded_by" points
   at a LEGACY row id (memory_engine_crud.py stores by_memory_id), so after
   the bulk import these values are remapped to the new memory ids via
   update_fields; unresolvable references are nulled with the original value
   preserved in metadata and counted as dangling.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from livingmemory.ports.errors import InvalidRequestError, PortError
from livingmemory.ports.types import DocumentQuery, MemoryDoc

from .legacy_reader import LegacyDocumentRow

#: Every document status the migration paths have to see.  The default read
#: query (DocumentQuery.statuses) is ("active",) - that default is the
#: memory read semantics and is NOT changed; but the migration paths
#: (resume snapshot, post-migration reconciliation) must look at every row
#: they migrated, otherwise the non-active rows look like missing rows.
ALL_STATUSES: tuple[str, ...] = ("active", "archived", "superseded", "deleted")

#: Metadata keys promoted to physical columns. A converter failure leaves the
#: value in metadata untouched (counted as unmapped) instead of losing it.
PROMOTED_KEYS: tuple[str, ...] = (
    "importance",
    "status",
    "session_id",
    "persona_id",
    "access_count",
    "last_access_time",
    "superseded_by",
    "superseded_at",
    "confidence",
    "origin",
    "source_agent",
    "valid_from",
    "valid_to",
    "observed_at",
)

_VALID_STATUSES = frozenset(("active", "archived", "superseded", "deleted"))
_VALID_ORIGINS = frozenset(("owner", "agent", "untrusted", "system"))


def parse_timestamp(value: Any) -> float | None:
    """Parse legacy timestamp representations into UTC epoch seconds.

    Accepted: float/int, numeric strings, ISO-8601 ("T" or space separator,
    optional trailing Z / numeric offset). Returns None when unparseable.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().strip("'").strip('"')
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    txt = s
    if " " in txt and "T" not in txt:
        txt = txt.replace(" ", "T", 1)
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class RowConversionError(ValueError):
    """A legacy row cannot be converted; reported per row, never lost silently."""

    def __init__(self, legacy_id: int | None, reason: str) -> None:
        super().__init__(reason)
        self.legacy_id = legacy_id
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ConversionResult:
    doc: MemoryDoc
    unmapped_keys: tuple[str, ...] = ()
    synthesized_doc_id: bool = False


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value)
    return s if s.strip() else None


def convert_row(row: LegacyDocumentRow) -> ConversionResult:
    """Pure conversion of one legacy row; raises RowConversionError on bad rows."""
    if row.text is None:
        raise RowConversionError(row.id, "text column is NULL")

    metadata: dict[str, Any] = {}
    metadata_unparsable = False
    raw_meta = (row.metadata or "").strip()
    if raw_meta:
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                metadata = dict(parsed)
            else:
                metadata_unparsable = True
        except json.JSONDecodeError:
            metadata_unparsable = True

    leftover: dict[str, Any] = {
        k: v for k, v in metadata.items() if k not in PROMOTED_KEYS
    }
    if metadata_unparsable:
        leftover["metadata_unparsable"] = raw_meta

    # -- promoted value extraction (missing -> default; unconvertible -> unmapped)
    def _take(key: str, conv: Callable[[Any], Any]) -> tuple[Any, bool]:
        """Return (converted, True) or (None, False); side-effect: bookkeeping."""
        if key not in metadata:
            return None, False
        v = metadata[key]
        converted = conv(v)
        if converted is None:
            leftover[key] = v
            return None, False
        return converted, True

    importance, _ok = _take("importance", _as_float)
    status_raw, _ok2 = _take("status", _as_str)
    session_id, _ok3 = _take("session_id", _as_str)
    persona_id, _ok4 = _take("persona_id", _as_str)
    access_count, _ok5 = _take("access_count", _as_int)
    last_access, _ok6 = _take("last_access_time", parse_timestamp)
    superseded_by, _ok7 = _take("superseded_by", _as_int)
    superseded_at, _ok8 = _take("superseded_at", parse_timestamp)
    confidence, _ok9 = _take("confidence", _as_float)
    valid_from, _ok10 = _take("valid_from", parse_timestamp)
    valid_to, _ok11 = _take("valid_to", parse_timestamp)
    observed_at, _ok12 = _take("observed_at", parse_timestamp)
    origin_raw, _ok13 = _take("origin", _as_str)
    if "origin" in metadata and (
        origin_raw is None or origin_raw not in _VALID_ORIGINS
    ):
        leftover["origin"] = metadata["origin"]
    source_agent, _ok14 = _take("source_agent", _as_str)

    # -- timestamps -----------------------------------------------------------
    created = parse_timestamp(row.created_at)
    if created is None:
        created = parse_timestamp(row.updated_at)
    if created is None:
        raise RowConversionError(
            row.id,
            f"unparsable created_at/updated_at: {row.created_at!r} / {row.updated_at!r}",
        )
    updated = parse_timestamp(row.updated_at)
    if updated is None or updated < created:
        updated = created

    # -- identity -------------------------------------------------------------
    doc_id = _as_str(row.doc_id)
    synthesized = doc_id is None
    if synthesized:
        doc_id = f"legacy-{row.id:d}"

    # -- status / dual-temporal semantics -------------------------------------
    # Upstream visibility is COALESCE(json_extract(metadata,'$.status'),
    # 'active') = 'active' (independent-review C4):
    # * a valid status promotes to the physical column as-is;
    # * an unknown/illegal status was EXCLUDED upstream, so it must not
    #   be inferred active -- it maps to "archived" (retained, not
    #   recalled) and the original value is preserved as legacy_status;
    # * a missing/null status was 'active' upstream EVEN with supersede
    #   markers (superseded_by/at stay as columns/tx_to, but the row
    #   remains recallable exactly like upstream).
    if "status" in metadata and metadata["status"] is None:
        leftover.pop("status", None)
        status = "active"
    elif status_raw in _VALID_STATUSES:
        status = status_raw
    elif "status" in metadata:
        status = "archived"
        leftover.pop("status", None)
        leftover["legacy_status"] = metadata["status"]
    else:
        status = "active"

    doc = MemoryDoc(
        doc_id=doc_id,
        text=row.text,
        created_at=created,
        updated_at=updated,
        space_id=None,  # legacy rows carry no space concept
        persona_id=persona_id,
        session_id=session_id,
        importance=importance if importance is not None else 0.5,
        status=status,  # type: ignore[arg-type]
        access_count=access_count if access_count is not None else 0,
        last_access_time=last_access,
        superseded_by=superseded_by,  # remapped into the new id space post-import
        superseded_at=superseded_at,
        valid_from=valid_from,  # not inferable from legacy -> usually None
        valid_to=valid_to,
        tx_from=created,  # ADR-019: tx_from := legacy created_at
        tx_to=superseded_at,  # ADR-019: tx_to := superseded_at (or NULL)
        observed_at=observed_at,
        origin=origin_raw if origin_raw in _VALID_ORIGINS else None,
        source_agent=source_agent,
        confidence=confidence,
        # legacy_memory_id: stable reference into the old id space (audit/chain)
        metadata={**leftover, "legacy_memory_id": row.id},
    )
    # Every key left in metadata is by definition a key that could not be
    # promoted to a physical column (unknown semantics or unconvertible value).
    unmapped_keys = tuple(leftover.keys())
    return ConversionResult(
        doc=doc, unmapped_keys=unmapped_keys, synthesized_doc_id=synthesized
    )


@dataclass(slots=True)
class RowError:
    legacy_id: int
    doc_id: str | None
    reason: str


@dataclass(slots=True)
class ImportStats:
    """Full accounting of one import run (feeds the JSON migration report)."""

    source_rows: int = 0
    migrated: int = 0
    skipped: int = 0
    failed: int = 0
    synthesized_doc_ids: int = 0
    tx_from_inferred: int = 0
    tx_to_inferred: int = 0
    valid_inferred: int = 0
    unmapped_metadata_keys: Counter = field(default_factory=Counter)
    promoted_keys: Counter = field(default_factory=Counter)
    superseded_by_present: int = 0
    superseded_by_remapped: int = 0
    superseded_by_dangling: int = 0
    remap_failed: int = 0
    #: legacy documents.id -> new memory id (used by the M1.5 runtime
    #: tables, whose document references have to be remapped as well)
    id_map: dict[int, int] = field(default_factory=dict)
    errors: list[RowError] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_rows": self.source_rows,
            "migrated": self.migrated,
            "skipped": self.skipped,
            "failed": self.failed,
            "synthesized_doc_ids": self.synthesized_doc_ids,
            "tx_from_inferred": self.tx_from_inferred,
            "tx_to_inferred": self.tx_to_inferred,
            "valid_inferred": self.valid_inferred,
            "unmapped_metadata_keys": dict(self.unmapped_metadata_keys),
            "promoted_keys": dict(self.promoted_keys),
            "supersede_chain": {
                "present": self.superseded_by_present,
                "remapped": self.superseded_by_remapped,
                "dangling": self.superseded_by_dangling,
                "remap_failed": self.remap_failed,
            },
        }


class DocumentsImporter:
    """Import legacy document rows through a DocumentStore port instance."""

    def __init__(
        self,
        store: Any,
        *,
        batch_size: int = 500,
        on_error: Callable[[RowError], None] | None = None,
    ) -> None:
        self._store = store
        self._batch_size = max(1, int(batch_size))
        self._on_error = on_error

    # -- helpers --------------------------------------------------------------
    @staticmethod
    def _iter_batches(
        rows: Iterable[LegacyDocumentRow], size: int
    ) -> Iterator[list[LegacyDocumentRow]]:
        batch: list[LegacyDocumentRow] = []
        for row in rows:
            batch.append(row)
            if len(batch) >= size:
                yield batch
                batch = []
        if batch:
            yield batch

    async def _preload_existing(self) -> tuple[dict[str, int], dict[int, int]]:
        """doc_id -> memory_id and legacy id -> memory_id snapshots (resume).

        The legacy id is recovered from the metadata marker written during
        the first import, so a resumed run can still remap the supersede
        chain and the M1.5 runtime tables into the new id space.

        The snapshot must cover EVERY migrated document, whatever its
        status: the default read query only returns the active rows, which
        would hide the superseded/archived/deleted ones - they would then
        be re-imported instead of skipped, and their chain reference would
        not be remapped.
        """
        existing: dict[str, int] = {}
        legacy_ids: dict[int, int] = {}
        async for doc in self._store.iterate(DocumentQuery(statuses=ALL_STATUSES)):
            existing[doc.doc_id] = int(doc.memory_id)
            legacy_id = doc.metadata.get("legacy_memory_id")
            if isinstance(legacy_id, int) and not isinstance(legacy_id, bool):
                legacy_ids[int(legacy_id)] = int(doc.memory_id)
        return existing, legacy_ids

    def _record(self, stats: ImportStats, err: RowError) -> None:
        stats.errors.append(err)
        if self._on_error is not None:
            self._on_error(err)

    async def _upsert_batch(
        self, docs: list[MemoryDoc], stats: ImportStats
    ) -> list[int]:
        """upsert_many; on a batch-level port failure retry per row for exact errors."""
        try:
            ids = await self._store.upsert_many(docs)
            stats.migrated += len(ids)
            return [int(i) for i in ids]
        except PortError:
            ids: list[int] = []
            for d in docs:
                try:
                    mid = int(await self._store.upsert(d))
                    ids.append(mid)
                    stats.migrated += 1
                except PortError as exc:
                    ids.append(-1)
                    stats.failed += 1
                    legacy_id = int(d.metadata.get("legacy_memory_id", -1))
                    self._record(
                        stats,
                        RowError(
                            legacy_id=legacy_id,
                            doc_id=d.doc_id,
                            reason=f"store upsert failed: {type(exc).__name__}",
                        ),
                    )
            return ids

    async def _remap_supersede_chain(
        self,
        pending: list[tuple[int, int, int | None, MemoryDoc]],
        id_map: dict[int, int],
        stats: ImportStats,
    ) -> None:
        """Second phase: rewrite legacy superseded_by ids into the new id space.

        pending: (legacy_id, new_memory_id, raw_superseded_by, doc_snapshot)
        """
        for legacy_id, memory_id, raw, snapshot in pending:
            stats.superseded_by_present += 1
            target_new = id_map.get(int(raw)) if raw is not None else None
            if target_new is None:
                # dangling: replacement row missing (or failed to import).
                # Null the column and keep the original value in metadata.
                stats.superseded_by_dangling += 1
                try:
                    await self._store.update_fields(
                        memory_id,
                        {
                            "superseded_by": None,
                            "metadata": {"legacy_superseded_by": raw},
                        },
                    )
                except PortError as exc:
                    stats.remap_failed += 1
                    self._record(
                        stats,
                        RowError(
                            legacy_id=legacy_id,
                            doc_id=snapshot.doc_id,
                            reason=f"chain null-out failed: {type(exc).__name__}",
                        ),
                    )
                continue
            try:
                await self._store.update_fields(
                    memory_id, {"superseded_by": target_new}
                )
                stats.superseded_by_remapped += 1
            except InvalidRequestError:
                # store whitelist rejects superseded_by: keep the legacy value.
                stats.remap_failed += 1
            except PortError as exc:
                stats.remap_failed += 1
                self._record(
                    stats,
                    RowError(
                        legacy_id=legacy_id,
                        doc_id=snapshot.doc_id,
                        reason=f"chain remap failed: {type(exc).__name__}",
                    ),
                )

    # -- main entry -------------------------------------------------------------
    async def run(
        self,
        rows: Iterable[LegacyDocumentRow],
        *,
        resume: bool = False,
        source_count: int | None = None,
    ) -> ImportStats:
        """Import rows through the port.

        resume=True makes the run idempotent by doc_id: rows already present
        in the target store are skipped (counted, not re-imported).
        """
        stats = ImportStats()
        if source_count is not None:
            stats.source_rows = int(source_count)

        if resume:
            existing, id_map = await self._preload_existing()
        else:
            existing, id_map = {}, {}
        pending_remap: list[tuple[int, int, int | None, MemoryDoc]] = []

        for batch in self._iter_batches(rows, self._batch_size):
            docs: list[MemoryDoc] = []
            paired: list[tuple[LegacyDocumentRow, MemoryDoc]] = []
            for row in batch:
                if source_count is None:
                    stats.source_rows += 1
                try:
                    result = convert_row(row)
                except RowConversionError as exc:
                    stats.failed += 1
                    self._record(
                        stats,
                        RowError(legacy_id=row.id, doc_id=None, reason=exc.reason),
                    )
                    continue

                stats.unmapped_metadata_keys.update(result.unmapped_keys)
                if result.synthesized_doc_id:
                    stats.synthesized_doc_ids += 1

                doc = result.doc
                if resume and doc.doc_id in existing:
                    stats.skipped += 1
                    continue

                docs.append(doc)
                paired.append((row, doc))

            # column-value promotion accounting
            for _, doc in paired:
                if doc.importance != 0.5:
                    stats.promoted_keys["importance"] += 1
                if doc.status != "active" or doc.tx_to is not None:
                    stats.promoted_keys["status"] += 1
                if doc.session_id is not None:
                    stats.promoted_keys["session_id"] += 1
                if doc.persona_id is not None:
                    stats.promoted_keys["persona_id"] += 1
                if doc.access_count != 0:
                    stats.promoted_keys["access_count"] += 1
                if doc.last_access_time is not None:
                    stats.promoted_keys["last_access_time"] += 1
                if doc.superseded_by is not None:
                    stats.promoted_keys["superseded_by"] += 1
                if doc.superseded_at is not None:
                    stats.promoted_keys["superseded_at"] += 1
                if doc.confidence is not None:
                    stats.promoted_keys["confidence"] += 1
                # dual-temporal inference counters (migrated rows only)
                if doc.tx_from is not None:
                    stats.tx_from_inferred += 1
                if doc.tx_to is not None:
                    stats.tx_to_inferred += 1
                if (
                    doc.valid_from is not None
                    or doc.valid_to is not None
                    or doc.observed_at is not None
                ):
                    stats.valid_inferred += 1

            if not docs:
                continue
            ids = await self._upsert_batch(docs, stats)
            for (row, doc), mid in zip(paired, ids):
                if mid == -1:
                    continue
                id_map[int(row.id)] = mid
                if doc.superseded_by is not None:
                    pending_remap.append(
                        (int(row.id), mid, int(doc.superseded_by), doc)
                    )

        await self._remap_supersede_chain(pending_remap, id_map, stats)
        stats.id_map = dict(id_map)
        return stats
