"""Staging export/resume + verification checks."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from livingmemory.migrations.documents_importer import DocumentsImporter
from livingmemory.migrations.legacy_reader import LegacyDatabaseReader
from livingmemory.migrations.staging import export_staging, iter_staging, load_manifest
from livingmemory.migrations.verify import reconcile

from tests_new.migration.fakes import FakeDocumentStore


def test_staging_roundtrip_lossless(legacy_db, tmp_path):
    staging = tmp_path / "staging.jsonl"
    with LegacyDatabaseReader(legacy_db) as reader:
        src_rows = list(reader.iterate_documents(batch_size=3))
        total = reader.count_documents()
        manifest = export_staging(reader, staging, batch_size=3)
    assert manifest.rows == total == len(src_rows)
    assert manifest.source_sha256
    assert manifest.staging_sha256

    loaded = load_manifest(staging)
    assert loaded["rows"] == total
    assert loaded["schema"] == "w1-staging-v1"

    replayed = list(iter_staging(staging))
    assert len(replayed) == len(src_rows)
    for a, b in zip(src_rows, replayed):
        assert (a.id, a.doc_id, a.text, a.metadata, a.created_at, a.updated_at) == \
               (b.id, b.doc_id, b.text, b.metadata, b.created_at, b.updated_at)


def test_import_from_staging_matches_direct_import(legacy_db, tmp_path):
    staging = tmp_path / "staging.jsonl"
    with LegacyDatabaseReader(legacy_db) as reader:
        export_staging(reader, staging, batch_size=4)

    store_direct = FakeDocumentStore(":memory:")
    asyncio.run(store_direct.initialize())
    reader = LegacyDatabaseReader(legacy_db)
    asyncio.run(DocumentsImporter(store_direct).run(reader.iterate_documents()))
    reader.close()

    store_staging = FakeDocumentStore(":memory:")
    asyncio.run(store_staging.initialize())
    asyncio.run(DocumentsImporter(store_staging).run(iter_staging(staging)))

    d1 = sorted((d.doc_id, d.text, d.created_at, d.tx_from, d.tx_to) for d in asyncio.run(_all(store_direct)))
    d2 = sorted((d.doc_id, d.text, d.created_at, d.tx_from, d.tx_to) for d in asyncio.run(_all(store_staging)))
    assert d1 == d2


async def _all(store):
    return [d async for d in store.iterate(None)]


def test_reconcile_passes_on_clean_import(legacy_db):
    store = FakeDocumentStore(":memory:")
    asyncio.run(store.initialize())
    reader = LegacyDatabaseReader(legacy_db)
    asyncio.run(DocumentsImporter(store).run(reader.iterate_documents()))
    vres = asyncio.run(reconcile(reader, store, sample_size=10))
    reader.close()
    assert vres.source_rows == 8
    assert vres.target_rows == 8
    assert vres.matched == 8
    assert vres.missing_in_target == 0
    assert vres.checksum_match is True
    assert vres.field_diffs == []
    assert vres.chain_checked == 1  # remapped chains resolve; the dangling one was nulled
    assert vres.chain_broken == 0
