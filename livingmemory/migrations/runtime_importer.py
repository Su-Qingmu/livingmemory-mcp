"""M1.5 runtime-table migration (ADR-023): ported upstream tables -> new store.

What this module does
---------------------
* imports the ported upstream runtime tables in parent -> child order
  (memory_atoms / graph_nodes -> graph_edges -> graph_entries ->
  graph_entry_nodes -> sessions -> messages -> sources / profiles /
  external API keys);
* reconciles every table: row count plus a sha256 over the rows sorted by
  primary key (same idea as the documents reconciliation);
* reconciles the relationships (dangling references are counted and sampled,
  never silently dropped);
* rebuilds the two ported FTS indexes and checks them against their base
  table.

Boundary
--------
This module never writes those tables itself: every write goes through the
frozen DocumentStore port methods `import_legacy_rows` /
`rebuild_fts_table`, whose SQL lives in livingmemory/storage/**.  The source
database is only read through LegacyDatabaseReader (mode=ro + query_only).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from livingmemory.ports.errors import (
    ConflictError,
    DataIntegrityError,
    PortError,
    TransientError,
)
from livingmemory.storage.legacy_import import (
    FTS_TABLE_SOURCES,
    PORTABLE_TABLE_COLUMNS,
    PORTABLE_TABLE_PRIMARY_KEYS,
    canonical_table_checksum,
    portable_row_count,
    portable_table_rows,
)

from .legacy_reader import LegacyDatabaseReader
from .verify import RELATION_SPECS, RelationResult, RelationSpec, evaluate_relation

__all__ = [
    "RUNTIME_TABLE_ORDER",
    "DOCUMENT_REFERENCE_COLUMNS",
    "RuntimeRowError",
    "RuntimeTableResult",
    "RuntimeImportResult",
    "RuntimeTableImporter",
    "Transformation",
    "supports_runtime_migration",
]


#: Parent -> child import order (ADR-023).  Documents are imported by the
#: documents importer before this list is processed.
RUNTIME_TABLE_ORDER: tuple[str, ...] = (
    "memory_atoms",
    "graph_nodes",
    "graph_edges",
    "graph_entries",
    "graph_entry_nodes",
    "sessions",
    "messages",
    "memory_sources",
    "memory_profiles",
    "memory_profile_history",
    "external_api_keys",
    "external_api_idempotency",
    "atom_store_fts_state",
)

#: Columns whose value is a legacy documents.id and therefore has to be
#: remapped into the new document id space.
DOCUMENT_REFERENCE_COLUMNS: dict[str, tuple[str, ...]] = {
    "memory_atoms": ("parent_memory_id",),
    "memory_sources": ("memory_id",),
    "graph_edges": ("source_memory_id",),
    "graph_entries": ("source_memory_id", "vector_doc_id"),
    "external_api_idempotency": ("memory_id",),
}

#: The standalone store always rebuilds the atom FTS with the kernel
#: tokenization, so the upstream FTS format marker is rewritten.
_FTS_STATE_TABLE = "atom_store_fts_state"
_FTS_FORMAT_KEY = "fts_format"
_FTS_FORMAT_TOKENIZED = "tokenized"

#: Tables the batch deliberately does NOT move (reported, never silently).
EXCLUDED_TABLES: dict[str, str] = {
    "db_version": (
        "not migrated: the standalone store keeps its own lm_schema_version ledger"
    ),
    "migration_status": (
        "not migrated: the standalone store keeps its own lm_schema_version ledger"
    ),
}


def supports_runtime_migration(store: Any) -> bool:
    """True when the target store implements the frozen M1.5 port methods."""
    return (
        hasattr(store, "import_legacy_rows")
        and hasattr(store, "rebuild_fts_table")
        and callable(getattr(store, "import_legacy_rows", None))
        and callable(getattr(store, "rebuild_fts_table", None))
    )


@dataclass(slots=True)
class Transformation:
    """One deliberate content change applied during the import.

    The migration is not a blind copy: a legacy document id is remapped into
    the new document id space, and the atom FTS format marker is rewritten
    because the standalone store always rebuilds that index with the kernel
    tokenization.  Every such change is registered here so the reconciliation
    can state exactly WHICH cells differ from the source instead of leaving a
    checksum mismatch to be interpreted.
    """

    table: str
    kind: str
    column: str
    rows: int = 0
    samples: list[Any] = field(default_factory=list)
    before: Any = None
    after: Any = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "kind": self.kind,
            "column": self.column,
            "rows": self.rows,
            "samples": list(self.samples),
            "before": self.before,
            "after": self.after,
            "reason": self.reason,
        }


@dataclass(slots=True)
class RuntimeRowError:
    """One row that could not be migrated (reported per row)."""

    table: str
    row_id: Any
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "row_id": self.row_id,
            "reason": self.reason,
        }


@dataclass(slots=True)
class RuntimeTableResult:
    """Reconciliation of one migrated table."""

    table: str
    status: str = "migrated"
    columns: list[str] = field(default_factory=list)
    source_rows: int = 0
    imported: int = 0
    skipped: int = 0
    failed: int = 0
    target_rows: int = 0
    source_sha256: str = ""
    expected_sha256: str = ""
    target_sha256: str = ""
    target_matches_expected: bool = False
    target_matches_source: bool = False
    remapped_rows: int = 0
    notes: list[str] = field(default_factory=list)
    errors: list[RuntimeRowError] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "status": self.status,
            "columns": list(self.columns),
            "source_rows": self.source_rows,
            "imported": self.imported,
            "skipped": self.skipped,
            "failed": self.failed,
            "target_rows": self.target_rows,
            "source_sha256": self.source_sha256,
            "expected_sha256": self.expected_sha256,
            "target_sha256": self.target_sha256,
            "target_matches_expected": self.target_matches_expected,
            "target_matches_source": self.target_matches_source,
            "remapped_rows": self.remapped_rows,
            "notes": list(self.notes),
            "errors": [error.as_dict() for error in self.errors],
        }


@dataclass(slots=True)
class RuntimeImportResult:
    """Everything the M1.5 batch produced (feeds the JSON report)."""

    tables: list[RuntimeTableResult] = field(default_factory=list)
    relations_precheck: list[dict[str, Any]] = field(default_factory=list)
    relations_postcheck: list[dict[str, Any]] = field(default_factory=list)
    fts: dict[str, Any] = field(default_factory=dict)
    excluded: dict[str, str] = field(default_factory=dict)
    duration_ms: float = 0.0
    #: every deliberate content change, so "target != source" is always
    #: explained by a registered transformation (never by a silent edit)
    transformations: list[Transformation] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return sum(item.failed for item in self.tables)

    @property
    def imported(self) -> int:
        return sum(item.imported for item in self.tables)

    @property
    def skipped(self) -> int:
        return sum(item.skipped for item in self.tables)

    @property
    def source_rows(self) -> int:
        return sum(item.source_rows for item in self.tables)

    @property
    def dangling_total(self) -> int:
        total = 0
        for group in (self.relations_precheck, self.relations_postcheck):
            for item in group:
                total += int(item.get("dangling", 0))
        return total

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "migrated",
            "order": list(RUNTIME_TABLE_ORDER),
            "tables": [item.as_dict() for item in self.tables],
            "row_counts": {
                item.table: {
                    "source": item.source_rows,
                    "imported": item.imported,
                    "skipped": item.skipped,
                    "failed": item.failed,
                    "target": item.target_rows,
                }
                for item in self.tables
            },
            "table_checksums": {
                item.table: {
                    "source": item.source_sha256,
                    "expected": item.expected_sha256,
                    "target": item.target_sha256,
                    "target_matches_expected": item.target_matches_expected,
                    "target_matches_source": item.target_matches_source,
                }
                for item in self.tables
            },
            "imported": self.imported,
            "skipped": self.skipped,
            "failed": self.failed,
            "source_rows": self.source_rows,
            "dangling_references": self.dangling_total,
            "excluded": dict(self.excluded),
            "transformations": [item.as_dict() for item in self.transformations],
            "duration_ms": self.duration_ms,
        }


class _ImportState:
    """Mutable bookkeeping of one import run."""

    def __init__(self) -> None:
        self.imported = 0
        self.skipped = 0
        self.failed = 0
        self.errors: list[RuntimeRowError] = []
        self.seen: list[set[tuple[Any, ...]]] = []


class RuntimeTableImporter:
    """Migrate the ported runtime tables through the DocumentStore port."""

    def __init__(
        self,
        store: Any,
        reader: LegacyDatabaseReader,
        *,
        batch_size: int = 500,
        resume: bool = False,
        on_error: Callable[[RuntimeRowError], None] | None = None,
    ) -> None:
        self._store = store
        self._reader = reader
        self._batch_size = max(1, int(batch_size))
        self._resume = bool(resume)
        self._on_error = on_error
        self._document_id_map: dict[int, int] = {}
        #: table -> column -> [(child_id, legacy value)] of the document
        #: references that could not be remapped into the new id space
        self._unresolved: dict[str, dict[str, list[tuple[Any, Any]]]] = {}
        #: every deliberate content change applied by this run
        self._transformations: list[Transformation] = []

    # -- source helpers ------------------------------------------------------

    def _source_columns(self, table: str) -> tuple[str, ...]:
        return self._reader.table_columns(table)

    def _import_columns(self, table: str) -> list[str]:
        """Columns imported for one table: frozen whitelist intersected with
        the columns the source actually has (column-existence tolerance)."""
        available = set(self._source_columns(table))
        return [
            name for name in PORTABLE_TABLE_COLUMNS.get(table, ()) if name in available
        ]

    def _primary_key(self, table: str, columns: Sequence[str]) -> tuple[str, ...]:
        return tuple(
            name
            for name in PORTABLE_TABLE_PRIMARY_KEYS.get(table, ())
            if name in columns
        )

    def _unique_specs(
        self, table: str, columns: Sequence[str]
    ) -> list[tuple[int, ...]]:
        """Index tuples that may raise a unique-key conflict."""
        specs: list[tuple[int, ...]] = []
        primary = self._primary_key(table, columns)
        if primary:
            specs.append(tuple(columns.index(name) for name in primary))
        for unique_columns in self._reader.table_unique_columns(table):
            indexes = tuple(
                columns.index(name) for name in unique_columns if name in columns
            )
            if indexes and len(indexes) == len(unique_columns) and indexes not in specs:
                specs.append(indexes)
        return specs

    def _source_rows(self, table: str, columns: Sequence[str]) -> list[tuple[Any, ...]]:
        if not columns:
            return []
        return list(
            self._reader.iterate_table_rows(table, columns, batch_size=self._batch_size)
        )

    # -- value transformations ------------------------------------------------

    def _remap_row(
        self,
        table: str,
        columns: Sequence[str],
        row: Sequence[Any],
        document_id_map: dict[int, int],
    ) -> tuple[
        tuple[Any, ...],
        bool,
        list[tuple[str, Any]],
        list[tuple[str, Any, Any]],
        tuple[Any, Any] | None,
    ]:
        """Remap legacy document ids and the atom FTS format marker.

        A document reference that cannot be resolved keeps its legacy
        value: the import never rejects a dangling reference (the row is
        migrated and the caller counts the dangling relation).

        Returns (values, changed, unresolved, remapped, fts_marker):
        * unresolved: (column, legacy id) of references with no new id;
        * remapped: (column, legacy id, new id) of every rewritten reference;
        * fts_marker: (before, after) of the rewritten FTS format marker,
          or None when the row is not the marker.
        """
        values = list(row)
        changed = False
        unresolved: list[tuple[str, Any]] = []
        remapped: list[tuple[str, Any, Any]] = []
        fts_marker: tuple[Any, Any] | None = None

        for column in DOCUMENT_REFERENCE_COLUMNS.get(table, ()):
            if column not in columns:
                continue
            index = columns.index(column)
            raw = values[index]
            if raw is None:
                continue
            try:
                legacy_id = int(raw)
            except (TypeError, ValueError):
                continue
            new_id = document_id_map.get(legacy_id)
            if new_id is None:
                unresolved.append((column, legacy_id))
                continue
            if new_id != raw:
                values[index] = new_id
                changed = True
                remapped.append((column, legacy_id, new_id))

        if table == _FTS_STATE_TABLE and "key" in columns and "value" in columns:
            key_index = columns.index("key")
            value_index = columns.index("value")
            if values[key_index] == _FTS_FORMAT_KEY:
                fts_marker = (values[value_index], _FTS_FORMAT_TOKENIZED)
                values[value_index] = _FTS_FORMAT_TOKENIZED
                changed = True

        return tuple(values), changed, unresolved, remapped, fts_marker

    def _child_id(self, table: str, columns: Sequence[str], row: Sequence[Any]) -> Any:
        """Identity of one child row (its primary key)."""
        primary = self._primary_key(table, columns)
        if not primary:
            return list(row)
        if len(primary) == 1:
            return row[columns.index(primary[0])]
        return [row[columns.index(name)] for name in primary]

    # -- import ---------------------------------------------------------------

    async def _import_chunk(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        source_rows: Sequence[Sequence[Any]],
        specs: Sequence[tuple[int, ...]],
        state: _ImportState,
    ) -> None:
        """Insert one chunk; on a row-level failure the chunk is bisected so
        the offending row is isolated and reported instead of failing the
        whole table."""
        if not rows:
            return
        try:
            await self._store.import_legacy_rows(table, list(columns), list(rows))
        except (ConflictError, DataIntegrityError) as exc:
            if len(rows) == 1:
                self._handle_row_failure(
                    table, columns, source_rows[0], specs, state, exc
                )
                return
            middle = len(rows) // 2
            await self._import_chunk(
                table, columns, rows[:middle], source_rows[:middle], specs, state
            )
            await self._import_chunk(
                table, columns, rows[middle:], source_rows[middle:], specs, state
            )
            return
        except TransientError:
            raise
        except PortError as exc:
            state.failed += len(rows)
            for source_row in source_rows:
                self._record(
                    state,
                    RuntimeRowError(
                        table=table,
                        row_id=self._row_id(table, source_row),
                        reason=f"import failed: {type(exc).__name__}",
                    ),
                )
            return
        state.imported += len(rows)
        self._mark_seen(state, specs, source_rows)

    def _row_id(self, table: str, source_row: Sequence[Any]) -> Any:
        return list(source_row) if source_row else None

    def _mark_seen(
        self,
        state: _ImportState,
        specs: Sequence[tuple[int, ...]],
        source_rows: Sequence[Sequence[Any]],
    ) -> None:
        for spec in specs:
            seen = state.seen[specs.index(spec)]
            for row in source_rows:
                seen.add(tuple(row[index] for index in spec))

    def _handle_row_failure(
        self,
        table: str,
        columns: Sequence[str],
        source_row: Sequence[Any],
        specs: Sequence[tuple[int, ...]],
        state: _ImportState,
        exc: BaseException,
    ) -> None:
        duplicate_in_source = False
        for position, spec in enumerate(specs):
            key = tuple(source_row[index] for index in spec)
            if key in state.seen[position]:
                duplicate_in_source = True
                break
        if self._resume and isinstance(exc, ConflictError) and not duplicate_in_source:
            state.skipped += 1
            self._mark_seen(state, specs, [source_row])
            return
        state.failed += 1
        reason = f"import failed: {type(exc).__name__}"
        if duplicate_in_source:
            reason = f"duplicate key in source: {type(exc).__name__}"
        unresolved = self._unresolved_document_refs(table, columns, source_row)
        if unresolved and isinstance(exc, DataIntegrityError):
            reason = "unresolvable legacy document reference: {}".format(
                ", ".join(unresolved)
            )
        self._record(
            state,
            RuntimeRowError(
                table=table,
                row_id=self._row_id(table, source_row),
                reason=reason,
            ),
        )

    def _unresolved_document_refs(
        self,
        table: str,
        columns: Sequence[str],
        source_row: Sequence[Any],
    ) -> list[str]:
        """Document reference columns whose legacy id has no new id."""
        unresolved: list[str] = []
        for column in DOCUMENT_REFERENCE_COLUMNS.get(table, ()):
            if column not in columns:
                continue
            index = columns.index(column)
            raw = source_row[index] if index < len(source_row) else None
            if raw is None:
                continue
            try:
                legacy_id = int(raw)
            except (TypeError, ValueError):
                continue
            if legacy_id not in self._document_id_map:
                unresolved.append(column)
        return unresolved

    def _record(self, state: _ImportState, error: RuntimeRowError) -> None:
        state.errors.append(error)
        if self._on_error is not None:
            self._on_error(error)

    # -- relation checks ------------------------------------------------------

    async def _source_parent_ids(self, table: str, column: str) -> set[Any]:
        if not self._source_columns(table):
            return set()
        rows = self._source_rows(table, (column,))
        return {row[0] for row in rows if row}

    async def _source_child_pairs(self, spec: RelationSpec) -> list[tuple[Any, Any]]:
        columns = self._import_columns(spec.child_table)
        if spec.child_column not in columns:
            return []
        primary = list(self._primary_key(spec.child_table, columns))
        selected = list(primary)
        if spec.child_column in selected:
            value_index = selected.index(spec.child_column)
        else:
            selected.append(spec.child_column)
            value_index = len(selected) - 1
        rows = self._source_rows(spec.child_table, selected)
        pairs: list[tuple[Any, Any]] = []
        for row in rows:
            child_id: Any = (
                row[0]
                if len(primary) == 1
                else (list(row[: len(primary)]) if primary else list(row))
            )
            pairs.append((child_id, row[value_index]))
        return pairs

    async def _target_parent_ids(
        self, table: str, column: str, document_ids: set[Any]
    ) -> set[Any]:
        if table == "documents":
            return set(document_ids)
        rows = await portable_table_rows(self._store, table, (column,))
        return {row[0] for row in rows if row}

    async def _target_child_pairs(self, spec: RelationSpec) -> list[tuple[Any, Any]]:
        primary = list(PORTABLE_TABLE_PRIMARY_KEYS.get(spec.child_table, ()))
        selected = list(primary)
        if spec.child_column in selected:
            value_index = selected.index(spec.child_column)
        else:
            selected.append(spec.child_column)
            value_index = len(selected) - 1
        rows = await portable_table_rows(self._store, spec.child_table, selected)
        pairs: list[tuple[Any, Any]] = []
        for row in rows:
            child_id: Any = (
                row[0]
                if len(primary) == 1
                else (list(row[: len(primary)]) if primary else list(row))
            )
            pairs.append((child_id, row[value_index]))
        return pairs

    async def _check_relations(
        self,
        *,
        target: bool,
        document_ids: set[Any],
        failed_by_table: dict[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for spec in RELATION_SPECS:
            if target:
                parent_ids = await self._target_parent_ids(
                    spec.parent_table, spec.parent_column, document_ids
                )
                child_pairs = await self._target_child_pairs(spec)
            else:
                parent_ids = await self._source_parent_ids(
                    spec.parent_table, spec.parent_column
                )
                child_pairs = await self._source_child_pairs(spec)
            extra_dangling: list[tuple[Any, Any]] = []
            if target:
                extra_dangling = list(
                    self._unresolved.get(spec.child_table, {}).get(
                        spec.child_column, []
                    )
                )
            outcome: RelationResult = evaluate_relation(
                spec, child_pairs, parent_ids, extra_dangling=extra_dangling
            )
            if failed_by_table:
                outcome.failed_rows = int(failed_by_table.get(spec.child_table, 0))
            results.append(outcome.as_dict())
        return results

    # -- public API -----------------------------------------------------------

    async def plan(self) -> dict[str, Any]:
        """Read-only plan used by --dry-run (zero writes)."""
        tables: list[dict[str, Any]] = []
        for table in RUNTIME_TABLE_ORDER:
            available = self._source_columns(table)
            if not available:
                tables.append(
                    {
                        "table": table,
                        "status": "absent-in-source",
                        "source_rows": 0,
                        "columns": [],
                    }
                )
                continue
            columns = self._import_columns(table)
            tables.append(
                {
                    "table": table,
                    "status": "planned",
                    "source_rows": self._reader.row_count(table) or 0,
                    "columns": list(columns),
                }
            )
        relations = await self._check_relations(target=False, document_ids=set())
        return {
            "status": "planned",
            "order": list(RUNTIME_TABLE_ORDER),
            "tables": tables,
            "planned_rows": sum(int(item["source_rows"]) for item in tables),
            "relations": relations,
            "excluded": dict(EXCLUDED_TABLES),
        }

    async def run(self, *, document_id_map: dict[int, int]) -> RuntimeImportResult:
        """Import every runtime table and reconcile the result."""
        started = time.monotonic()
        result = RuntimeImportResult()
        result.excluded = dict(EXCLUDED_TABLES)

        document_ids = set(document_id_map.values())
        result.relations_precheck = await self._check_relations(
            target=False, document_ids=document_ids
        )

        for table in RUNTIME_TABLE_ORDER:
            result.tables.append(await self._migrate_table(table, document_id_map))

        result.relations_postcheck = await self._check_relations(
            target=True,
            document_ids=document_ids,
            failed_by_table={item.table: item.failed for item in result.tables},
        )
        result.fts = await self._rebuild_fts()
        result.transformations = list(self._transformations)
        result.duration_ms = round((time.monotonic() - started) * 1000.0, 1)
        return result

    async def _migrate_table(
        self, table: str, document_id_map: dict[int, int]
    ) -> RuntimeTableResult:
        outcome = RuntimeTableResult(table=table)
        available = self._source_columns(table)
        if not available:
            outcome.status = "absent-in-source"
            return outcome

        columns = self._import_columns(table)
        outcome.columns = list(columns)
        self._document_id_map = dict(document_id_map)
        source_rows = self._source_rows(table, columns)
        outcome.source_rows = len(source_rows)
        outcome.source_sha256 = canonical_table_checksum(table, columns, source_rows)

        remapped_rows: list[tuple[Any, ...]] = []
        remap_count = 0
        unresolved_by_column: dict[str, list[tuple[Any, Any]]] = {}
        remap_by_column: dict[str, list[tuple[Any, Any]]] = {}
        fts_marker_rewrite: tuple[Any, Any] | None = None
        for row in source_rows:
            values, changed, unresolved, remapped, fts_marker = self._remap_row(
                table, columns, row, document_id_map
            )
            remapped_rows.append(values)
            if changed:
                remap_count += 1
            for column, legacy_id, new_id in remapped:
                remap_by_column.setdefault(column, []).append((legacy_id, new_id))
            if fts_marker is not None:
                fts_marker_rewrite = fts_marker
            if unresolved:
                child_id = self._child_id(table, columns, row)
                for column, value in unresolved:
                    unresolved_by_column.setdefault(column, []).append(
                        (child_id, value)
                    )
        self._unresolved[table] = unresolved_by_column
        for column, pairs in remap_by_column.items():
            self._transformations.append(
                Transformation(
                    table=table,
                    kind="document_id_remap",
                    column=column,
                    rows=len(pairs),
                    samples=[list(pair) for pair in pairs[:5]],
                    reason=(
                        "legacy documents.id is remapped into the standalone "
                        "document id space"
                    ),
                )
            )
        if fts_marker_rewrite is not None:
            before, after = fts_marker_rewrite
            self._transformations.append(
                Transformation(
                    table=table,
                    kind="value_rewrite",
                    column="value",
                    rows=1,
                    samples=[[_FTS_FORMAT_KEY, before, after]],
                    before=before,
                    after=after,
                    reason=(
                        "the standalone store always rebuilds memory_atoms_fts with "
                        "the kernel tokenization, so the index-format marker is set "
                        f"to {_FTS_FORMAT_TOKENIZED!r} instead of the legacy value {before!r}"
                    ),
                )
            )
        outcome.remapped_rows = remap_count
        outcome.expected_sha256 = canonical_table_checksum(
            table, columns, remapped_rows
        )
        if table == _FTS_STATE_TABLE:
            outcome.notes.append(
                "fts_format rewritten to 'tokenized': the standalone rebuild "
                "always uses the kernel tokenization"
            )

        specs = self._unique_specs(table, columns)
        state = _ImportState()
        state.seen = [set() for _ in specs]
        for start in range(0, len(remapped_rows), self._batch_size):
            stop = start + self._batch_size
            await self._import_chunk(
                table,
                columns,
                remapped_rows[start:stop],
                source_rows[start:stop],
                specs,
                state,
            )

        outcome.imported = state.imported
        outcome.skipped = state.skipped
        outcome.failed = state.failed
        outcome.errors = list(state.errors)

        target_rows = await portable_table_rows(self._store, table, columns)
        outcome.target_rows = len(target_rows)
        outcome.target_sha256 = canonical_table_checksum(table, columns, target_rows)
        outcome.target_matches_expected = (
            outcome.target_sha256 == outcome.expected_sha256
        )
        outcome.target_matches_source = outcome.target_sha256 == outcome.source_sha256
        if remap_count:
            outcome.notes.append(
                f"{remap_count:d} row(s) had their legacy document id remapped "
                "into the new document id space"
            )
        if outcome.failed:
            outcome.status = "completed-with-failures"
        return outcome

    async def _rebuild_fts(self) -> dict[str, Any]:
        rebuilt: dict[str, Any] = {}
        for fts_table, (base_table, _id, _content, _label) in FTS_TABLE_SOURCES.items():
            indexed = await self._store.rebuild_fts_table(
                fts_table, batch_size=self._batch_size
            )
            base_rows = await portable_row_count(self._store, base_table)
            fts_rows = await portable_row_count(self._store, fts_table)
            rebuilt[fts_table] = {
                "base_table": base_table,
                "indexed_rows": int(indexed),
                "fts_rows": int(fts_rows),
                "base_rows": int(base_rows),
                "consistent": int(indexed) == int(base_rows) == int(fts_rows),
            }
        rebuilt["notes"] = [
            "memory_atoms_fts / livingmemory_graph_entries_fts are rebuilt with "
            "the kernel preprocessing (jieba tokens + CJK bigrams) because the "
            "frozen schema uses tokenize='unicode61'; upstream used a trigram "
            "index for the graph nodes and a CJK-expansion payload for the "
            "entries, so the token granularity differs from upstream.",
        ]
        return rebuilt
