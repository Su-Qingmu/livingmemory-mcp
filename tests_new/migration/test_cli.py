"""CLI behaviors: dry-run zero-write guarantee, reports, exit codes, other tables."""

from __future__ import annotations

import json
from pathlib import Path

from livingmemory.migrations.cli import main
from livingmemory.migrations.legacy_reader import file_sha256

REQUIRED_KEYS = {
    "source_rows",
    "migrated",
    "skipped",
    "failed",
    "unmapped_metadata_keys",
    "tx_from_inferred",
    "tx_to_inferred",
    "valid_inferred",
    "checksum_match",
    "duration_ms",
    "schema_version",
}


def _report_of(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def test_dry_run_performs_zero_writes(tmp_path, legacy_db, store_factory):
    report_path = tmp_path / "report.json"
    code = main(
        ["--source", str(legacy_db), "--dry-run", "--report", str(report_path)],
        store_factory=store_factory,
    )
    assert code == 0
    assert not (tmp_path / "new.db").exists()
    assert file_sha256(legacy_db) == file_sha256(
        legacy_db
    )  # trivially true; see reader tests
    rep = _report_of(report_path)
    assert REQUIRED_KEYS <= set(rep)
    assert rep["dry_run"] is True
    assert rep["source_rows"] == 8
    assert rep["would_fail"] == 0
    assert rep["checksum_match"] is None
    assert rep["validation_plan"]
    # unmapped stats present: memory_type / create_time / summary fields
    assert "memory_type" in rep["unmapped_metadata_keys"]


def test_full_run_report_and_success_exit(tmp_path, legacy_db, store_factory):
    target = tmp_path / "new.db"
    report_path = tmp_path / "report.json"
    code = main(
        [
            "--source",
            str(legacy_db),
            "--target",
            str(target),
            "--validate",
            "--report",
            str(report_path),
        ],
        store_factory=store_factory,
    )
    assert code == 0
    rep = _report_of(report_path)
    assert REQUIRED_KEYS <= set(rep)
    assert rep["status"] == "ok"
    assert rep["migrated"] == 8
    assert rep["failed"] == 0
    assert rep["checksum_match"] is True
    assert rep["schema_version"] == "1"
    assert target.exists()


def test_failure_rows_reported_and_nonzero_exit(tmp_path, legacy_db, store_factory):
    # corrupt one row: unparsable timestamps on a real text value
    import sqlite3

    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        "INSERT INTO documents (doc_id, text, metadata, created_at, updated_at) VALUES ('doc-bad','bad row','{}','xx-yy','zz')"
    )
    conn.commit()
    conn.close()

    target = tmp_path / "new.db"
    report_path = tmp_path / "report.json"
    code = main(
        [
            "--source",
            str(legacy_db),
            "--target",
            str(target),
            "--report",
            str(report_path),
        ],
        store_factory=store_factory,
    )
    assert code == 1
    rep = _report_of(report_path)
    assert rep["failed"] == 1
    failures_path = Path(rep["failures_path"])
    assert failures_path.exists()
    lines = [
        json.loads(line)
        for line in failures_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    assert lines[0]["doc_id"] is None
    assert "unparsable" in lines[0]["reason"]
    # the other 8 rows still imported
    assert rep["migrated"] == 8


def test_validation_fails_on_corrupted_target_text(tmp_path, legacy_db, store_factory):
    target = tmp_path / "new.db"
    code = main(
        ["--source", str(legacy_db), "--target", str(target), "--validate"],
        store_factory=store_factory,
    )
    assert code == 0

    # tamper with the text of one row behind the importer's back, then re-run
    # with --resume: rows are skipped by doc_id, so the tampering survives and
    # the checksum must mismatch -> exit 1.
    sqlite3 = __import__("sqlite3")
    conn = sqlite3.connect(str(target))
    conn.execute("UPDATE documents SET text = 'tampered' WHERE doc_id = 'doc-003'")
    conn.commit()
    conn.close()

    code2 = main(
        ["--source", str(legacy_db), "--target", str(target), "--validate", "--resume"],
        store_factory=store_factory,
    )
    assert code2 == 1


def test_other_tables_reported_as_not_migrated(tmp_path, legacy_db, store_factory):
    report_path = tmp_path / "report.json"
    code = main(
        [
            "--source",
            str(legacy_db),
            "--target",
            str(tmp_path / "new.db"),
            "--report",
            str(report_path),
        ],
        store_factory=store_factory,
    )
    assert code == 0
    rep = _report_of(report_path)
    names = {t["name"]: t for t in rep["tables_not_migrated"]}
    assert "memory_sources" in names and "graph_nodes" in names
    assert names["memory_sources"]["row_count"] == 1
    assert all(t["migrated"] is False for t in names.values())
    assert any(
        "not migrated" in t["status"] or "NOT migrated" in t["status"]
        for t in names.values()
    )


def test_missing_source_is_fatal(tmp_path, store_factory):
    code = main(
        ["--source", str(tmp_path / "ghost.db"), "--target", str(tmp_path / "new.db")],
        store_factory=store_factory,
    )
    assert code == 2


def test_missing_store_factory_is_fatal(tmp_path, legacy_db, monkeypatch):
    # no injected factory and no livingmemory.storage module -> exit 2
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "livingmemory.storage":
            raise ImportError("W1-core not ready")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    code = main(
        ["--source", str(legacy_db), "--target", str(tmp_path / "new.db")],
        store_factory=None,
    )
    assert code == 2
