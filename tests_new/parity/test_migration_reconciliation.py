"""Migration reconciliation framework (database-migration.md §3, ADR-019).

Runs today against the synthetic legacy fixture + the in-memory fake store
(framework validation).  When the real storage adapter lands, the same
reconcile function runs against it (importorskip test at the bottom -
trigger condition: livingmemory.storage exists).

Import rules exercised:
* metadata JSON unparseable -> row still imported, raw text preserved,
  reported;
* tx_from = created_at; tx_to = superseded_at when present (§9);
* a superseded row WITHOUT superseded_at cannot infer its transaction time ->
  stays NULL and is reported (ADR-019);
* superseded_by doc-id references resolve to the new memory ids;
* staging checksum must match.
"""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import dataclass

import pytest

from livingmemory.ports import DocumentQuery, MemoryDoc
from livingmemory.ports.errors import InvalidRequestError
from tests_new.fixtures.legacy_db import (
    DEFAULT_DATASET,
    EXPECTED_DANGLING,
    EXPECTED_TABLE_ROW_COUNTS,
    EXPECTED_TOTAL_RUNTIME_ROWS,
    EXTRA_RELATION_KEYS,
    FROZEN_RELATION_KEYS,
    LEGACY_FTS_TABLE_ORDER,
    LEGACY_RUNTIME_DATASET,
    LEGACY_RUNTIME_TABLE_ORDER,
    build_legacy_db,
    build_legacy_full_db,
    export_staging_jsonl,
    load_staging_jsonl,
)
from tests_new.parity.migration_reconcile import (
    MIGRATION_CAPABILITY_REASON,
    assert_has_columns,
    dangling_counts,
    find_store_class,
    fts_row_count,
    import_runtime_tables,
    missing_migration_capabilities,
    open_readonly,
    table_content_sha256,
    table_exists,
    table_row_count,
)


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    total_source_rows: int
    imported: int
    unparseable_metadata: tuple
    uninferrable_temporal: tuple
    superseded_rows: int
    checksum_ok: bool
    text_mismatches: tuple = ()
    missing_doc_ids: tuple = ()

    def is_clean(self) -> bool:
        return (
            self.imported == self.total_source_rows
            and not self.text_mismatches
            and not self.missing_doc_ids
            and self.checksum_ok
        )


def _parse_metadata(raw):
    """Parse legacy metadata JSON; broken payloads stay raw and are flagged."""
    if raw is None:
        return {}, False
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {"_legacy_raw": raw}, True
    if not isinstance(parsed, dict):
        return {"_legacy_raw": raw}, True
    return parsed, False


async def reconcile_import(rows, store, *, expected_checksum=None):
    """Import staging rows through the frozen DocumentStore port and reconcile.

    `store` is anything satisfying the DocumentStore protocol (the in-memory
    fake here, the real SQLite adapter once it lands).  Returns a
    ReconciliationReport; every anomaly is reported, never swallowed.
    """
    unparseable = []
    uninferrable = []
    superseded = 0
    staged = []
    for row in rows:
        meta, broken = _parse_metadata(row.get("metadata_raw"))
        if broken:
            unparseable.append(row["doc_id"])
        tx_from = row.get("created_at")
        tx_to = meta.get("superseded_at")
        if meta.get("status") == "superseded" and tx_to is None:
            # §9: tx_to defaults to superseded_at; a superseded row without it
            # has no inferable transaction time -> NULL + reported (ADR-019).
            uninferrable.append(row["doc_id"])
        if meta.get("status") == "superseded":
            superseded += 1
        staged.append((row, meta, tx_from, tx_to))

    checksum_ok = True
    if expected_checksum is not None:
        digest = __import__("hashlib").sha256()
        for row in rows:
            line = json.dumps(
                {
                    k: row[k]
                    for k in (
                        "doc_id",
                        "text",
                        "created_at",
                        "updated_at",
                        "metadata_raw",
                    )
                },
                ensure_ascii=False,
            )
            digest.update(line.encode("utf-8"))
        checksum_ok = digest.hexdigest() == expected_checksum

    # pass 1: insert every row (original doc_id preserved)
    doc_id_to_memory_id = {}
    for row, meta, tx_from, tx_to in staged:
        importance = meta.get("importance")
        doc = MemoryDoc(
            doc_id=row["doc_id"],
            text=row["text"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            space_id="migrated",
            importance=float(importance) if importance is not None else 0.5,
            status=meta.get("status", "active"),
            valid_from=meta.get("valid_from"),
            valid_to=meta.get("valid_to"),
            tx_from=tx_from,
            tx_to=tx_to,
            superseded_at=tx_to,
            metadata=meta,
        )
        memory_id = await store.upsert(doc)
        doc_id_to_memory_id[row["doc_id"]] = memory_id

    # pass 2: resolve superseded_by doc-id references to new memory ids
    for row, meta, _, _ in staged:
        ref = meta.get("superseded_by")
        if ref and ref in doc_id_to_memory_id:
            stored = await store.get_by_doc_id(row["doc_id"])
            if stored is not None and stored.superseded_by != doc_id_to_memory_id[ref]:
                from dataclasses import replace

                await store.upsert(
                    replace(stored, superseded_by=doc_id_to_memory_id[ref])
                )

    # pass 3: reconcile the store against the source rows
    mismatches = []
    missing = []
    # List every status: the reconciliation must see imported rows even when
    # they are archived / superseded (the default DocumentQuery only lists
    # active rows, which would report those rows as missing).
    stored_rows = await store.list(
        DocumentQuery(statuses=("active", "archived", "superseded", "deleted"))
    )
    by_doc_id = {r.doc_id: r for r in stored_rows}
    for row, _, _, _ in staged:
        got = by_doc_id.get(row["doc_id"])
        if got is None:
            missing.append(row["doc_id"])
        elif got.text != row["text"]:
            mismatches.append(row["doc_id"])
    return ReconciliationReport(
        total_source_rows=len(rows),
        imported=len(rows) - len(missing),
        unparseable_metadata=tuple(unparseable),
        uninferrable_temporal=tuple(uninferrable),
        superseded_rows=superseded,
        checksum_ok=checksum_ok,
        text_mismatches=tuple(mismatches),
        missing_doc_ids=tuple(missing),
    )


async def _reconcile_default_dataset(store, tmp_path):
    staging = tmp_path / "staging.jsonl"
    checksum = export_staging_jsonl(staging)
    rows, recomputed = load_staging_jsonl(staging)
    assert recomputed == checksum  # staging round-trip integrity
    return await reconcile_import(rows, store, expected_checksum=checksum)


# ---------------------------------------------------------------------------
# framework validation against the fake store (runs today)
# ---------------------------------------------------------------------------
async def test_full_dataset_imports_clean_with_expected_categories(tmp_path):
    from tests_new.contract.fakes_store import FakeDocumentStore

    store = FakeDocumentStore()
    await store.initialize()
    report = await _reconcile_default_dataset(store, tmp_path)
    assert report.total_source_rows == len(DEFAULT_DATASET.rows) == 13
    assert report.imported == 13
    assert report.is_clean(), report
    # category accounting (database-migration §3 step 2)
    assert report.unparseable_metadata == ("doc-008",)
    assert report.uninferrable_temporal == ("doc-010",)  # superseded w/o superseded_at
    assert report.superseded_rows == 2  # doc-004 and doc-010


async def test_broken_metadata_preserved_never_crashes_import(tmp_path):
    from tests_new.contract.fakes_store import FakeDocumentStore

    store = FakeDocumentStore()
    await store.initialize()
    await _reconcile_default_dataset(store, tmp_path)
    row = await store.get_by_doc_id("doc-008")
    assert row is not None  # imported despite the broken metadata
    assert row.metadata["_legacy_raw"] == '{"importance": 0.4, BROKEN'


async def test_null_metadata_row_imported_as_empty_metadata(tmp_path):
    from tests_new.contract.fakes_store import FakeDocumentStore

    store = FakeDocumentStore()
    await store.initialize()
    await _reconcile_default_dataset(store, tmp_path)
    row = await store.get_by_doc_id("doc-009")
    assert row is not None and row.metadata == {}


async def test_superseded_chain_reference_resolves_to_new_id(tmp_path):
    from tests_new.contract.fakes_store import FakeDocumentStore

    store = FakeDocumentStore()
    await store.initialize()
    await _reconcile_default_dataset(store, tmp_path)
    old = await store.get_by_doc_id("doc-004")
    new = await store.get_by_doc_id("doc-005")
    assert old.status == "superseded"
    assert old.superseded_by == new.memory_id  # doc-id reference -> memory id
    assert old.tx_to == old.superseded_at is not None  # §9 dual-temporal mirror


async def test_checksum_mismatch_is_reported_not_raised(tmp_path):
    from tests_new.contract.fakes_store import FakeDocumentStore

    store = FakeDocumentStore()
    await store.initialize()
    staging = tmp_path / "staging.jsonl"
    export_staging_jsonl(staging)
    rows, _ = load_staging_jsonl(staging)
    report = await reconcile_import(rows, store, expected_checksum="deadbeef")
    assert report.checksum_ok is False
    assert report.is_clean() is False


async def test_dual_temporal_columns_populated_when_inferable(tmp_path):
    from tests_new.contract.fakes_store import FakeDocumentStore

    store = FakeDocumentStore()
    await store.initialize()
    await _reconcile_default_dataset(store, tmp_path)
    row = await store.get_by_doc_id("doc-006")
    assert row.tx_from == row.created_at  # §9 mapping
    assert row.valid_from is not None and row.tx_to is None  # active row
    superseded = await store.get_by_doc_id("doc-004")
    assert superseded.tx_from == superseded.created_at
    assert superseded.tx_to is not None


# ---------------------------------------------------------------------------
# real-adapter variant (auto-activates when W1-core lands)
# ---------------------------------------------------------------------------
storage_mod = pytest.importorskip(
    "livingmemory.storage",
    reason="real storage adapter (livingmemory.storage) not landed yet (W1-core); auto-activates when the module exists",
)


async def test_reconciliation_against_real_storage_adapter(tmp_path):
    """Same reconcile flow over the real SQLite adapter (migration e2e)."""
    cls = next(
        obj
        for name, obj in vars(storage_mod).items()
        if "store" in name.lower() and "Store" in name
    )
    store = cls(str(tmp_path / "reconcile.db"))
    await store.initialize()
    try:
        await store.migrate()
        report = await _reconcile_default_dataset(store, tmp_path)
        assert report.is_clean(), report
        assert report.unparseable_metadata == ("doc-008",)
        assert report.superseded_rows == 2
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# M1.5 batch (ADR-023): full-table migration reconciliation
# ---------------------------------------------------------------------------
# Fixture level cases run today (they only need the synthetic legacy DB).
# The real-adapter cases activate automatically once W1-migrate-ext implements
# DocumentStore.import_legacy_rows / rebuild_fts_table (ports-contract §11);
# until then they SKIP with the explicit trigger condition - never pass.


@pytest.fixture()
def legacy_full_db(tmp_path):
    """Synthetic legacy plugin DB: documents + every portable runtime table."""
    path = tmp_path / "legacy-full.db"
    build_legacy_full_db(path)
    return path


def _real_store_class():
    return find_store_class(storage_mod)


def _require_migration_capability(target):
    """Skip (with the trigger condition) until the ADR-023 methods exist."""
    missing = missing_migration_capabilities(target)
    if missing:
        pytest.skip(
            MIGRATION_CAPABILITY_REASON + " (missing: {})".format(", ".join(missing))
        )


async def _prepare_full_migration(store, legacy_full_db, tmp_path):
    """documents (M1 flow) first, then every runtime table (ADR-023 order)."""
    report = await _reconcile_default_dataset(store, tmp_path)
    assert report.is_clean(), report
    imported = await import_runtime_tables(store, legacy_full_db)
    return report, imported


# -- fixture level (runs today) --------------------------------------------
def test_runtime_fixture_covers_every_portable_legacy_table():
    from livingmemory.ports.document_store import PORTABLE_LEGACY_TABLES

    assert {table.name for table in LEGACY_RUNTIME_DATASET.tables} == set(
        PORTABLE_LEGACY_TABLES
    )
    assert set(LEGACY_RUNTIME_TABLE_ORDER) == set(PORTABLE_LEGACY_TABLES)


def test_runtime_fixture_row_counts_match_constants(legacy_full_db):
    with closing(open_readonly(legacy_full_db)) as conn:
        counts = {
            name: table_row_count(conn, name) for name in LEGACY_RUNTIME_TABLE_ORDER
        }
    assert counts == EXPECTED_TABLE_ROW_COUNTS
    assert sum(counts.values()) == EXPECTED_TOTAL_RUNTIME_ROWS


def test_runtime_fixture_dangling_counts_match_constants(legacy_full_db):
    with closing(open_readonly(legacy_full_db)) as conn:
        counts = dangling_counts(conn)
    assert counts == EXPECTED_DANGLING
    frozen = {key: counts[key] for key in FROZEN_RELATION_KEYS}
    assert frozen == {key: EXPECTED_DANGLING[key] for key in FROZEN_RELATION_KEYS}
    extras = {key: counts[key] for key in EXTRA_RELATION_KEYS}
    assert extras == {key: EXPECTED_DANGLING[key] for key in EXTRA_RELATION_KEYS}


def test_legacy_full_db_carries_documents_and_empty_fts(legacy_full_db):
    with closing(open_readonly(legacy_full_db)) as conn:
        assert table_row_count(conn, "documents") == len(DEFAULT_DATASET.rows) == 13
        for name in LEGACY_RUNTIME_TABLE_ORDER:
            assert table_exists(conn, name), name
        for name in LEGACY_FTS_TABLE_ORDER:
            assert table_exists(conn, name), name
            # FTS is rebuilt from the base table, never imported
            assert table_row_count(conn, name) == 0


def test_existing_documents_fixture_stays_intact(tmp_path):
    """The M1 documents fixture (13 rows) must survive the M1.5 extension."""
    assert len(DEFAULT_DATASET.rows) == 13
    path = tmp_path / "legacy-docs.db"
    build_legacy_db(path)
    with closing(open_readonly(path)) as conn:
        assert table_row_count(conn, "documents") == 13
        assert table_row_count(conn, "memory_sources") == 2


# -- real adapter (auto-activates when W1-migrate-ext lands) ---------------
async def test_migration_reconciliation_all_tables_counts_and_checksums(
    tmp_path, legacy_full_db
):
    """Every portable table: row count equal + canonical content sha256 equal."""
    cls = _real_store_class()
    _require_migration_capability(cls)
    target_path = tmp_path / "reconcile-all.db"
    store = cls(str(target_path))
    await store.initialize()
    try:
        await store.migrate()
        _require_migration_capability(store)
        report, imported = await _prepare_full_migration(
            store, legacy_full_db, tmp_path
        )
        assert report.imported == 13
        assert imported == EXPECTED_TABLE_ROW_COUNTS
    finally:
        await store.close()
    with (
        closing(open_readonly(legacy_full_db)) as src,
        closing(open_readonly(target_path)) as dst,
    ):
        assert table_row_count(dst, "documents") == table_row_count(src, "documents")
        for name in LEGACY_RUNTIME_TABLE_ORDER:
            columns = LEGACY_RUNTIME_DATASET.table(name).columns
            assert_has_columns(dst, name, columns)
            assert table_row_count(dst, name) == EXPECTED_TABLE_ROW_COUNTS[name]
            assert table_row_count(dst, name) == table_row_count(src, name)
            assert table_content_sha256(dst, name, columns) == table_content_sha256(
                src, name, columns
            )


async def test_migration_reconciliation_relational_integrity_counts(
    tmp_path, legacy_full_db
):
    """Dangling references after the migration equal the fixture constants."""
    cls = _real_store_class()
    _require_migration_capability(cls)
    target_path = tmp_path / "reconcile-integrity.db"
    store = cls(str(target_path))
    await store.initialize()
    try:
        await store.migrate()
        _require_migration_capability(store)
        await _prepare_full_migration(store, legacy_full_db, tmp_path)
    finally:
        await store.close()
    with closing(open_readonly(target_path)) as conn:
        counts = dangling_counts(conn)
    assert counts == EXPECTED_DANGLING
    frozen = {key: counts[key] for key in FROZEN_RELATION_KEYS}
    assert frozen == {key: EXPECTED_DANGLING[key] for key in FROZEN_RELATION_KEYS}


async def test_migration_reconciliation_fts_rebuild_row_counts(
    tmp_path, legacy_full_db
):
    """Rebuilt FTS indexes carry exactly one row per base-table row."""
    cls = _real_store_class()
    _require_migration_capability(cls)
    target_path = tmp_path / "reconcile-fts.db"
    store = cls(str(target_path))
    await store.initialize()
    try:
        await store.migrate()
        _require_migration_capability(store)
        await _prepare_full_migration(store, legacy_full_db, tmp_path)
        atoms_indexed = await store.rebuild_fts_table("memory_atoms_fts")
        entries_indexed = await store.rebuild_fts_table(
            "livingmemory_graph_entries_fts"
        )
        # re-running must not duplicate rows (ports-contract §11)
        await store.rebuild_fts_table("memory_atoms_fts")
        await store.rebuild_fts_table("livingmemory_graph_entries_fts")
    finally:
        await store.close()
    assert atoms_indexed == EXPECTED_TABLE_ROW_COUNTS["memory_atoms"]
    assert entries_indexed == EXPECTED_TABLE_ROW_COUNTS["graph_entries"]
    with closing(open_readonly(target_path)) as conn:
        assert (
            table_row_count(conn, "memory_atoms")
            == EXPECTED_TABLE_ROW_COUNTS["memory_atoms"]
        )
        assert (
            table_row_count(conn, "graph_entries")
            == EXPECTED_TABLE_ROW_COUNTS["graph_entries"]
        )
        assert (
            fts_row_count(conn, "memory_atoms_fts")
            == EXPECTED_TABLE_ROW_COUNTS["memory_atoms"]
        )
        assert (
            fts_row_count(conn, "livingmemory_graph_entries_fts")
            == EXPECTED_TABLE_ROW_COUNTS["graph_entries"]
        )


async def test_migration_reconciliation_rejects_unknown_table_and_columns(tmp_path):
    """The port whitelist and row-width validation (ports-contract §11)."""
    cls = _real_store_class()
    _require_migration_capability(cls)
    store = cls(str(tmp_path / "reconcile-errors.db"))
    await store.initialize()
    try:
        await store.migrate()
        _require_migration_capability(store)
        # frozen core objects are NOT importable
        with pytest.raises(InvalidRequestError):
            await store.import_legacy_rows("documents", ("doc_id",), [("x",)])
        # unknown column
        with pytest.raises(InvalidRequestError):
            await store.import_legacy_rows("graph_nodes", ("no_such_column",), [(1,)])
        # row width mismatch
        with pytest.raises(InvalidRequestError):
            await store.import_legacy_rows("graph_nodes", ("id",), [(1, 2)])
        # frozen core FTS index is not a portable FTS table
        with pytest.raises(InvalidRequestError):
            await store.rebuild_fts_table("livingmemory_memories_fts")
    finally:
        await store.close()
