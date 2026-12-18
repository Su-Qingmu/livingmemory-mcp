"""Source read-only guarantees (hard requirement 1)."""
from __future__ import annotations

import asyncio

from livingmemory.migrations.legacy_reader import LegacyDatabaseReader, file_sha256

from tests_new.migration.fakes import FakeDocumentStore
from tests_new.migration.test_helpers import run_import_of


def test_reader_connection_is_query_only(legacy_db):
    with LegacyDatabaseReader(legacy_db) as reader:
        assert reader.assert_query_only() is True
        reader.ensure_not_writable()  # writes raise OperationalError internally


def test_full_run_does_not_modify_source(tmp_path, legacy_db, store_factory):
    target = tmp_path / "new.db"
    before = file_sha256(legacy_db)
    exit_code = run_import_of(legacy_db, target, store_factory)
    assert exit_code == 0
    assert file_sha256(legacy_db) == before, "source database file must be byte-identical after migration"


def test_resume_run_does_not_modify_source(tmp_path, legacy_db, store_factory):
    target = tmp_path / "new.db"
    run_import_of(legacy_db, target, store_factory)
    before = file_sha256(legacy_db)
    exit_code = run_import_of(legacy_db, target, store_factory)
    assert exit_code == 0
    assert file_sha256(legacy_db) == before


def test_import_does_not_create_wal_sidecars_on_source(tmp_path, legacy_db, store_factory):
    target = tmp_path / "new.db"
    run_import_of(legacy_db, target, store_factory)
    assert not (legacy_db.parent / "legacy.db-wal").exists()
    assert not (legacy_db.parent / "legacy.db-shm").exists()


def test_reader_rejects_missing_file(tmp_path):
    try:
        LegacyDatabaseReader(tmp_path / "nope.db")
    except FileNotFoundError:
        return
    raise AssertionError("missing file should raise FileNotFoundError")
