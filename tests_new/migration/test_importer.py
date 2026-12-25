"""Row conversion and import behavior (hard requirements 2 and 4)."""

from __future__ import annotations

import asyncio

import pytest
from livingmemory.migrations.documents_importer import (
    DocumentsImporter,
    RowConversionError,
    convert_row,
    parse_timestamp,
)
from livingmemory.migrations.legacy_reader import (
    LegacyDatabaseReader,
    LegacyDocumentRow,
)

from tests_new.migration.fakes import FakeDocumentStore


def _row(**kw):
    base = {
        "id": 1,
        "text": "hello",
        "doc_id": "d1",
        "metadata": "{}",
        "created_at": None,
        "updated_at": None,
    }
    base.update(kw)
    return LegacyDocumentRow(**base)


# -- parse_timestamp ----------------------------------------------------------
def test_parse_timestamp_epoch_and_numeric():
    assert parse_timestamp(1760000000.0) == 1760000000.0
    assert parse_timestamp("1760000000.0") == 1760000000.0
    assert parse_timestamp(None) is None
    assert parse_timestamp("") is None
    assert parse_timestamp("garbage") is None


def test_parse_timestamp_iso_formats():
    assert parse_timestamp("2026-01-01 10:30:00") == parse_timestamp(
        "2026-01-01T10:30:00"
    )
    assert parse_timestamp("2026-01-01T10:30:00Z") is not None
    assert parse_timestamp("2026-01-01T18:30:00+08:00") is not None


# -- convert_row ---------------------------------------------------------------
def test_promotes_all_core_keys():
    meta = '{"importance": 0.8, "status": "archived", "session_id": "s1", "persona_id": "p1", "access_count": 4, "last_access_time": 1760000000.0, "confidence": 0.7}'
    res = convert_row(
        _row(
            metadata=meta,
            created_at="2026-01-01 10:00:00",
            updated_at="2026-01-01 11:00:00",
        )
    )
    d = res.doc
    assert d.importance == 0.8 and d.status == "archived"
    assert d.session_id == "s1" and d.persona_id == "p1"
    assert d.access_count == 4 and d.last_access_time == 1760000000.0
    assert d.confidence == 0.7
    # promoted keys must NOT linger in metadata; legacy_memory_id always present
    assert all(
        k not in d.metadata
        for k in ("importance", "status", "session_id", "persona_id", "access_count")
    )
    assert d.metadata["legacy_memory_id"] == 1


def test_unmapped_keys_stay_in_metadata_and_counted():
    meta = '{"importance": 0.5, "memory_type": "GENERAL", "create_time": 123.0, "summary_schema_version": "v1"}'
    res = convert_row(_row(metadata=meta, created_at="2026-01-01 10:00:00"))
    d = res.doc
    assert d.metadata["memory_type"] == "GENERAL"
    assert d.metadata["create_time"] == 123.0
    assert d.metadata["summary_schema_version"] == "v1"
    # every non-promoted key counts as unmapped; promoted keys do not
    assert set(res.unmapped_keys) == {
        "memory_type",
        "create_time",
        "summary_schema_version",
    }


def test_unconvertible_value_goes_back_to_metadata():
    meta = '{"importance": "not-a-number", "memory_type": "X"}'
    res = convert_row(_row(metadata=meta, created_at="2026-01-01 10:00:00"))
    assert "importance" in res.unmapped_keys
    assert res.doc.importance == 0.5  # default kept
    assert res.doc.metadata["importance"] == "not-a-number"  # original preserved


def test_dual_temporal_inference():
    meta = '{"superseded_by": 5, "superseded_at": 1760001000.0}'
    res = convert_row(_row(metadata=meta, created_at="2026-01-01 10:00:00"))
    d = res.doc
    assert d.tx_from == parse_timestamp("2026-01-01 10:00:00")
    assert d.tx_to == 1760001000.0
    assert d.superseded_at == 1760001000.0
    # C4: missing status was 'active' upstream even with supersede markers;
    # superseded_by/at + tx_to are preserved but the row stays recallable.
    assert d.status == "active"
    assert d.superseded_by == 5
    assert d.valid_from is None and d.valid_to is None and d.observed_at is None


def test_doc_id_synthesis_when_missing():
    res = convert_row(_row(id=42, doc_id=None, created_at="2026-01-01 10:00:00"))
    assert res.doc.doc_id == "legacy-42"
    assert res.synthesized_doc_id is True


def test_null_text_is_row_error():
    with pytest.raises(RowConversionError):
        convert_row(_row(text=None, created_at="2026-01-01 10:00:00"))


def test_unparsable_created_at_is_row_error():
    with pytest.raises(RowConversionError):
        convert_row(_row(created_at="not a date", updated_at="also bad"))


def test_unparsable_metadata_json_is_preserved():
    res = convert_row(_row(metadata="{broken json", created_at="2026-01-01 10:00:00"))
    assert "metadata_unparsable" in res.unmapped_keys
    assert res.doc.metadata["metadata_unparsable"] == "{broken json"


# -- import run ------------------------------------------------------------------
def _run_import(legacy_db, store):
    reader = LegacyDatabaseReader(legacy_db)
    try:
        importer = DocumentsImporter(store, batch_size=3)
        return asyncio.run(
            importer.run(
                reader.iterate_documents(batch_size=3),
                source_count=reader.count_documents(),
            )
        )
    finally:
        reader.close()


def test_import_end_to_end_counts(legacy_db):
    store = FakeDocumentStore(":memory:")
    asyncio.run(store.initialize())
    stats = _run_import(legacy_db, store)
    assert stats.source_rows == 8
    assert stats.migrated == 8
    assert stats.failed == 0
    assert stats.tx_from_inferred == 8
    assert stats.migrated + stats.skipped + stats.failed == stats.source_rows


def test_supersede_chain_remapped_to_new_ids(legacy_db):
    store = FakeDocumentStore(":memory:")
    asyncio.run(store.initialize())
    stats = _run_import(legacy_db, store)
    assert stats.superseded_by_present == 2
    assert stats.superseded_by_remapped == 1
    assert stats.superseded_by_dangling == 1
    # doc-002 points at legacy id 3 -> remapped to the NEW memory id of doc-003
    doc2 = asyncio.run(store.get_by_doc_id("doc-002"))
    doc3 = asyncio.run(store.get_by_doc_id("doc-003"))
    assert doc2.superseded_by == doc3.memory_id
    # doc-004 pointed at legacy id 999 (dangling): column nulled, original kept in metadata
    doc4 = asyncio.run(store.get_by_doc_id("doc-004"))
    assert doc4.superseded_by is None
    assert doc4.metadata["legacy_superseded_by"] == 999


def test_resume_is_idempotent_by_doc_id(legacy_db):
    store = FakeDocumentStore(":memory:")
    asyncio.run(store.initialize())
    first = _run_import(legacy_db, store)
    reader = LegacyDatabaseReader(legacy_db)
    try:
        importer = DocumentsImporter(store, batch_size=3)
        second = asyncio.run(
            importer.run(
                reader.iterate_documents(batch_size=3), source_count=8, resume=True
            )
        )
    finally:
        reader.close()
    assert first.migrated == 8
    assert second.skipped == 8
    assert second.migrated == 0
