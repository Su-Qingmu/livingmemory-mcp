"""M1.5 production-path end-to-end reconciliation (ADR-023 + A4).

Why this module exists
----------------------
The M1.5 acceptance cases added by the test batch drive the frozen PORT
method directly (tests_new/parity/migration_reconcile.py).  This module
drives the PRODUCTION path - the migration CLI, i.e. DocumentsImporter +
RuntimeTableImporter + the post-migration reconciliation - against the
synthetic legacy database and the REAL SQLiteDocumentStore, and proves:

1. every portable runtime table is migrated with the same row count;
2. every cell of the target equals the source, EXCEPT the cells that the
   report registers as a deliberate transformation (ADR-023 A4);
3. the relationship-integrity counters are identical before and after the
   migration (no reference is created or dropped on the way);
4. both ported FTS indexes are rebuilt from their base table;
5. the legacy source file is byte-identical after the run (read-only source).

The regression this module pins down: the migration test fake
(tests_new/migration/fakes.py) ignores the status filter of a read query,
so the M1 verification path only ever saw the active rows.  Against the
real store a legacy database with superseded documents was reported as
"missing in target" and failed its own --validate gate even though every
row had been migrated.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import Counter
from pathlib import Path

from tests_new.fixtures.legacy_db import (
    EXPECTED_DANGLING,
    EXPECTED_TABLE_ROW_COUNTS,
    LEGACY_RUNTIME_TABLE_ORDER,
    build_legacy_full_db,
)
from tests_new.parity.migration_reconcile import dangling_counts, open_readonly

#: the one row this module adds to the frozen fixture: the upstream FTS
#: format marker.  The frozen fixture keeps atom_store_fts_state at 2 rows
#: so the batch-1 row counts stay stable.
FTS_FORMAT_KEY = "fts_format"
FTS_FORMAT_LEGACY = "raw"
FTS_FORMAT_TARGET = "tokenized"


def _legacy_db_with_fts_marker(path: Path) -> Path:
    """Synthetic legacy DB that also carries the upstream FTS format marker."""
    build_legacy_full_db(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO atom_store_fts_state(key, value) VALUES (?, ?)",
            (FTS_FORMAT_KEY, FTS_FORMAT_LEGACY),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _migrate(
    legacy: Path, target: Path, report_path: Path, *extra: str
) -> tuple[int, dict]:
    """Run the production migration CLI (it owns its own event loop)."""
    from livingmemory.migrations.cli import main as migrate_main

    code = migrate_main(
        [
            "--source",
            str(legacy),
            "--target",
            str(target),
            "--report",
            str(report_path),
            "--validate",
            *extra,
        ]
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    return code, report


def _table_columns(conn, table: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [str(row[1]) for row in rows]


def _table_pk(conn, table: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    ordered = sorted((row[5], row[1]) for row in rows if row[5])
    return [name for _order, name in ordered]


def _rows_by_pk(conn, table: str, columns: list[str], pk: list[str]) -> dict:
    selected = ", ".join(f'"{name}"' for name in columns)
    sql = f'SELECT {selected} FROM "{table}"'
    if pk:
        sql += " ORDER BY " + ", ".join(f'"{name}"' for name in pk)
    rows: dict[tuple, list] = {}
    for row in conn.execute(sql):
        key = tuple(row[columns.index(name)] for name in pk)
        rows[key] = list(row)
    return rows


def _cell_differences(source, target, tables) -> list[tuple]:
    """(table, column, before, after) for every cell that differs."""
    differences: list[tuple] = []
    for table in tables:
        columns = _table_columns(source, table)
        pk = _table_pk(source, table)
        source_rows = _rows_by_pk(source, table, columns, pk)
        target_rows = _rows_by_pk(target, table, columns, pk)
        if set(source_rows) != set(target_rows):
            differences.append(
                (
                    table,
                    "<primary key set>",
                    sorted(set(source_rows) - set(target_rows)),
                    sorted(set(target_rows) - set(source_rows)),
                )
            )
            continue
        for key in source_rows:
            for index, column in enumerate(columns):
                before = source_rows[key][index]
                after = target_rows[key][index]
                if before != after:
                    differences.append((table, column, before, after))
    return differences


def test_production_migration_preserves_every_cell_except_registered_transformations(
    tmp_path,
):
    """The whole runtime table set, through the CLI, against the real store."""
    legacy = _legacy_db_with_fts_marker(tmp_path / "legacy-full.db")
    target = tmp_path / "standalone.db"
    report_path = tmp_path / "report.json"
    before = legacy.read_bytes()

    code, report = _migrate(legacy, target, report_path)

    # -- the gate itself ----------------------------------------------------
    assert code == 0, report
    assert report["status"] == "ok", report
    assert report["failed_total"] == 0
    assert report["migrated"] == 13
    assert report["checksum_match"] is True
    assert report["verification"]["chain_broken"] == 0

    # -- the source is opened read-only ------------------------------------
    assert legacy.read_bytes() == before

    runtime = report["runtime_tables"]
    assert runtime["status"] == "migrated"
    assert runtime["failed"] == 0
    assert runtime["imported"] == sum(EXPECTED_TABLE_ROW_COUNTS.values()) + 1

    counts = runtime["row_counts"]
    for table, expected in EXPECTED_TABLE_ROW_COUNTS.items():
        if table == "atom_store_fts_state":
            expected += 1  # the FTS format marker row added by this test
        assert counts[table]["source"] == expected, table
        assert counts[table]["imported"] == expected, table
        assert counts[table]["target"] == expected, table

    # -- every cell is preserved, except the registered transformations -----
    source_conn = open_readonly(legacy)
    target_conn = open_readonly(target)
    try:
        differences = _cell_differences(
            source_conn, target_conn, LEGACY_RUNTIME_TABLE_ORDER
        )
        measured = dangling_counts(target_conn)
    finally:
        source_conn.close()
        target_conn.close()

    declared = runtime.get("transformations", [])
    observed = Counter((table, column) for table, column, _b, _a in differences)
    expected_diffs: Counter = Counter()
    for item in declared:
        expected_diffs[(item["table"], item["column"])] += item["rows"]
    assert observed == expected_diffs, (observed, expected_diffs, differences)

    marker = [item for item in declared if item["kind"] == "value_rewrite"]
    assert len(marker) == 1, declared
    assert marker[0]["table"] == "atom_store_fts_state"
    assert marker[0]["before"] == FTS_FORMAT_LEGACY
    assert marker[0]["after"] == FTS_FORMAT_TARGET
    assert (
        "atom_store_fts_state",
        "value",
        FTS_FORMAT_LEGACY,
        FTS_FORMAT_TARGET,
    ) in differences

    # -- relational integrity: nothing created, nothing dropped --------------
    relations = report["relationship_integrity"]
    pre = {item["name"]: item for item in relations["precheck"]}
    post = {item["name"]: item for item in relations["postcheck"]}
    assert set(pre) == set(post)
    for name, item in pre.items():
        assert post[name]["dangling"] == item["dangling"], name
    for key, dangling in EXPECTED_DANGLING.items():
        name = key.replace("->", " -> ")
        assert pre[name]["dangling"] == dangling, name
    assert measured == EXPECTED_DANGLING, measured

    # -- both FTS indexes are rebuilt from their base table ------------------
    fts = report["fts_rebuild"]
    assert fts["memory_atoms_fts"]["consistent"] is True
    assert (
        fts["memory_atoms_fts"]["fts_rows"] == EXPECTED_TABLE_ROW_COUNTS["memory_atoms"]
    )
    assert fts["livingmemory_graph_entries_fts"]["consistent"] is True
    assert (
        fts["livingmemory_graph_entries_fts"]["fts_rows"]
        == EXPECTED_TABLE_ROW_COUNTS["graph_entries"]
    )


def test_resume_skips_every_document_including_superseded(tmp_path):
    """Regression: the resume snapshot must see the non-active documents.

    The default read query only returns the active rows, so the superseded
    documents looked like new rows: they were re-imported instead of being
    skipped, and their chain reference was not remapped.  The importer
    explicitly documents that the snapshot exists to remap the supersede
    chain, so the status filter defeated its own purpose.
    """
    legacy = tmp_path / "legacy-full.db"
    build_legacy_full_db(legacy)
    target = tmp_path / "standalone.db"

    code, first = _migrate(legacy, target, tmp_path / "report-1.json")
    assert code == 0, first
    assert first["migrated"] == 13
    assert first["skipped"] == 0

    code, second = _migrate(legacy, target, tmp_path / "report-2.json", "--resume")
    assert code == 0, second
    # every document is recognised as already imported - including the
    # superseded ones (the fixture holds 2 of them)
    assert second["migrated"] == 0
    assert second["skipped"] == 13
    assert second["checksum_match"] is True
    assert second["verification"]["chain_broken"] == 0

    runtime = second["runtime_tables"]
    assert runtime["imported"] == 0
    assert runtime["skipped"] == sum(EXPECTED_TABLE_ROW_COUNTS.values())
    assert runtime["failed"] == 0


def test_reconcile_sees_superseded_documents_on_the_real_store(tmp_path):
    """Regression: the reconciliation must not read only the active rows.

    The M1 verification path used the default read query, whose status
    filter is ("active",).  A legacy database with superseded documents was
    therefore reported as "missing in target" and failed the --validate gate
    although every row had been migrated.
    """
    from livingmemory.migrations.documents_importer import DocumentsImporter
    from livingmemory.migrations.legacy_reader import LegacyDatabaseReader
    from livingmemory.migrations.verify import reconcile
    from livingmemory.storage import create_document_store

    legacy = tmp_path / "legacy-docs.db"
    build_legacy_full_db(legacy)

    store = create_document_store(str(tmp_path / "store.db"))
    reader = LegacyDatabaseReader(str(legacy))
    try:
        asyncio.run(store.initialize())
        asyncio.run(store.migrate())
        asyncio.run(DocumentsImporter(store).run(reader.iterate_documents()))
        result = asyncio.run(reconcile(reader, store))
    finally:
        reader.close()
        asyncio.run(store.close())

    assert result.source_rows == 13
    assert result.target_rows == 13
    assert result.matched == 13
    assert result.missing_in_target == 0
    assert result.checksum_match is True
    assert result.chain_broken == 0
