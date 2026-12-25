#!/usr/bin/env python3
"""Lead-architect end-to-end verification for the M1.5 batch (full-table migration).

This script is the *integration* proof that the M1.5 batch works end to end
against a REAL SQLite store and the REAL migration tool (not the fake stores
used by the unit tests):

1. The production migration CLI moves every portable runtime table
   (13 tables) into the standalone store, through the frozen port methods.
2. Every cell of the target equals the source, EXCEPT the cells the report
   registers as a deliberate transformation (ADR-023 A4).
3. The relationship-integrity counters are identical before and after the
   migration (no reference is created or dropped on the way).
4. Both ported FTS indexes are rebuilt from their base table.
5. The legacy source database is byte-identical afterwards (read-only source).
6. Re-running the migration with --resume is idempotent.

Usage (PowerShell):
    $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*
    & '<venv>\\Scripts\\python.exe' scripts\verify_standalone_m15.py

Exit code 0 = all checks passed.  Each check prints [PASS]/[FAIL].
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from tests_new.fixtures.legacy_db import (  # noqa: E402 -- script bootstrap: repo root inserted into sys.path above
    EXPECTED_DANGLING,
    EXPECTED_TABLE_ROW_COUNTS,
    LEGACY_RUNTIME_TABLE_ORDER,
    build_legacy_full_db,
)
from tests_new.parity.migration_reconcile import (  # noqa: E402 -- same bootstrap as above
    dangling_counts,
    open_readonly,
)

RESULTS: list[tuple[bool, str, str]] = []

#: the upstream FTS format marker (the frozen fixture keeps
#: atom_store_fts_state at 2 rows, so this row is added here)
FTS_FORMAT_KEY = "fts_format"
FTS_FORMAT_LEGACY = "raw"
FTS_FORMAT_TARGET = "tokenized"


def check(ok: bool, name: str, detail: str = "") -> bool:
    RESULTS.append((bool(ok), name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
    return bool(ok)


def build_legacy_db(path: Path) -> None:
    """Synthetic legacy DB: documents + 13 portable runtime tables + the
    upstream FTS format marker."""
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


def run_migration(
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


def table_columns(conn, table: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [str(row[1]) for row in rows]


def table_pk(conn, table: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    ordered = sorted((row[5], row[1]) for row in rows if row[5])
    return [name for _order, name in ordered]


def rows_by_pk(conn, table: str, columns: list[str], pk: list[str]) -> dict:
    selected = ", ".join(f'"{name}"' for name in columns)
    sql = f'SELECT {selected} FROM "{table}"'
    if pk:
        sql += " ORDER BY " + ", ".join(f'"{name}"' for name in pk)
    rows: dict[tuple, list] = {}
    for row in conn.execute(sql):
        key = tuple(row[columns.index(name)] for name in pk)
        rows[key] = list(row)
    return rows


def cell_differences(source, target, tables) -> list[tuple]:
    """(table, column, before, after) for every cell that differs."""
    differences: list[tuple] = []
    for table in tables:
        columns = table_columns(source, table)
        pk = table_pk(source, table)
        source_rows = rows_by_pk(source, table, columns, pk)
        target_rows = rows_by_pk(target, table, columns, pk)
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


def part1_migration(tmp: Path) -> tuple[Path, Path, dict]:
    """Legacy DB -> standalone DB through the production CLI."""
    legacy = tmp / "legacy-full.db"
    target = tmp / "standalone.db"
    report_path = tmp / "report.json"
    build_legacy_db(legacy)
    before = legacy.read_bytes()

    code, report = run_migration(legacy, target, report_path)

    check(code == 0, "migration exit code is 0", f"exit={code}")
    check(
        report.get("status") == "ok",
        "report status is ok",
        f"status={report.get('status')}",
    )
    check(
        int(report.get("failed_total", -1)) == 0,
        "no failed row",
        f"failed_total={report.get('failed_total')}",
    )
    check(
        int(report.get("migrated", -1)) == 13,
        "13 documents migrated",
        f"migrated={report.get('migrated')}",
    )
    check(
        report.get("checksum_match") is True,
        "documents checksum matches",
        f"checksum_match={report.get('checksum_match')}",
    )
    check(
        int(report.get("verification", {}).get("chain_broken", -1)) == 0,
        "supersede chain is intact in the target",
        f"chain_broken={report.get('verification', {}).get('chain_broken')}",
    )
    check(
        legacy.read_bytes() == before,
        "legacy source database is byte-identical after migration",
    )
    return legacy, target, report


def part2_runtime_tables(report: dict) -> None:
    """Every portable runtime table: row counts and the transformation ledger."""
    runtime = report.get("runtime_tables") or {}
    check(
        runtime.get("status") == "migrated",
        "runtime tables migrated",
        f"status={runtime.get('status')}",
    )
    check(
        int(runtime.get("failed", -1)) == 0,
        "no runtime row failed",
        f"failed={runtime.get('failed')}",
    )
    total_rows = sum(EXPECTED_TABLE_ROW_COUNTS.values()) + 1
    check(
        int(runtime.get("imported", -1)) == total_rows,
        "every runtime row imported",
        f"imported={runtime.get('imported')} expected={total_rows}",
    )
    counts = runtime.get("row_counts") or {}
    for table, expected in EXPECTED_TABLE_ROW_COUNTS.items():
        if table == "atom_store_fts_state":
            expected += 1  # the FTS format marker row added by this script
        item = counts.get(table) or {}
        check(
            item.get("source") == expected
            and item.get("imported") == expected
            and item.get("target") == expected,
            f"row count preserved: {table}",
            f"source={item.get('source')} imported={item.get('imported')} target={item.get('target')} expected={expected}",
        )


def part3_cell_fidelity(legacy: Path, target: Path, report: dict) -> None:
    """Every cell equals the source, except the registered transformations."""
    source_conn = open_readonly(legacy)
    target_conn = open_readonly(target)
    try:
        differences = cell_differences(
            source_conn, target_conn, LEGACY_RUNTIME_TABLE_ORDER
        )
    finally:
        source_conn.close()
        target_conn.close()

    declared = (report.get("runtime_tables") or {}).get("transformations") or []
    observed = Counter((table, column) for table, column, _b, _a in differences)
    expected: Counter = Counter()
    for item in declared:
        expected[(item.get("table"), item.get("column"))] += int(item.get("rows", 0))
    check(
        observed == expected,
        "every differing cell is registered as a transformation",
        f"observed={dict(observed)} registered={dict(expected)}",
    )
    marker = [item for item in declared if item.get("kind") == "value_rewrite"]
    check(
        len(marker) == 1,
        "exactly one value rewrite is registered",
        f"count={len(marker)}",
    )
    if marker:
        item = marker[0]
        check(
            item.get("table") == "atom_store_fts_state"
            and item.get("before") == FTS_FORMAT_LEGACY
            and item.get("after") == FTS_FORMAT_TARGET,
            "the rewrite is the FTS format marker",
            f"{item.get('table')}.{item.get('column')}: {item.get('before')} -> {item.get('after')}",
        )
        check(
            ("atom_store_fts_state", "value", FTS_FORMAT_LEGACY, FTS_FORMAT_TARGET)
            in differences,
            "the rewritten cell is the only difference in that table",
        )


def part4_relationships(target: Path, report: dict) -> None:
    """Relationship integrity: identical before/after, and equal to the fixture."""
    relations = report.get("relationship_integrity") or {}
    pre = {item.get("name"): item for item in relations.get("precheck", [])}
    post = {item.get("name"): item for item in relations.get("postcheck", [])}
    check(
        set(pre) == set(post) and bool(pre),
        "precheck and postcheck cover the same relations",
        f"n={len(pre)}",
    )
    for name, item in pre.items():
        check(
            int(post[name].get("dangling", -1)) == int(item.get("dangling", -2)),
            f"dangling count unchanged: {name}",
            f"precheck={item.get('dangling')} postcheck={post[name].get('dangling')}",
        )
    for key, dangling in EXPECTED_DANGLING.items():
        name = key.replace("->", " -> ")
        check(
            int((pre.get(name) or {}).get("dangling", -1)) == dangling,
            f"dangling count matches the fixture: {key}",
            f"reported={(pre.get(name) or {}).get('dangling')} expected={dangling}",
        )

    conn = open_readonly(target)
    try:
        measured = dangling_counts(conn)
    finally:
        conn.close()
    check(
        measured == EXPECTED_DANGLING,
        "dangling counts measured on the migrated database match the fixture",
        f"measured={measured}",
    )


def part5_fts(target: Path, report: dict) -> None:
    """Both FTS indexes are rebuilt from their base table."""
    fts = report.get("fts_rebuild") or {}
    for fts_table, base_table in (
        ("memory_atoms_fts", "memory_atoms"),
        ("livingmemory_graph_entries_fts", "graph_entries"),
    ):
        item = fts.get(fts_table) or {}
        expected = EXPECTED_TABLE_ROW_COUNTS[base_table]
        check(
            item.get("consistent") is True,
            f"FTS rebuild is consistent: {fts_table}",
            f"consistent={item.get('consistent')}",
        )
        check(
            int(item.get("fts_rows", -1)) == expected,
            f"FTS rows equal the base table rows: {fts_table}",
            f"fts_rows={item.get('fts_rows')} base_rows={item.get('base_rows')} expected={expected}",
        )
    conn = open_readonly(target)
    try:
        for fts_table, base_table in (
            ("memory_atoms_fts", "memory_atoms"),
            ("livingmemory_graph_entries_fts", "graph_entries"),
        ):
            row = conn.execute(f'SELECT count(*) FROM "{fts_table}"').fetchone()
            measured = int(row[0]) if row else -1
            expected = EXPECTED_TABLE_ROW_COUNTS[base_table]
            check(
                measured == expected,
                f"FTS row count measured in the database: {fts_table}",
                f"measured={measured} expected={expected}",
            )
    finally:
        conn.close()


def _table_counts(target: Path) -> dict:
    conn = sqlite3.connect(target)
    try:
        return {
            table: int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
            for table in LEGACY_RUNTIME_TABLE_ORDER
        }
    finally:
        conn.close()


def part6_resume(tmp: Path, legacy: Path, target: Path) -> None:
    """Re-running with --resume must not duplicate or fail any row."""
    report_path = tmp / "report-resume.json"
    before = _table_counts(target)
    code, report = run_migration(legacy, target, report_path, "--resume")
    runtime = report.get("runtime_tables") or {}
    total_rows = sum(EXPECTED_TABLE_ROW_COUNTS.values()) + 1
    check(code == 0, "resume run exit code is 0", f"exit={code}")
    check(
        int(report.get("migrated", -1)) == 0 and int(report.get("skipped", -1)) == 13,
        "resume run skips every document, including the superseded ones",
        f"migrated={report.get('migrated')} skipped={report.get('skipped')}",
    )
    check(
        int(runtime.get("imported", -1)) == 0
        and int(runtime.get("skipped", -1)) == total_rows
        and int(runtime.get("failed", -1)) == 0,
        "resume run imports nothing and skips every existing row",
        f"imported={runtime.get('imported')} skipped={runtime.get('skipped')} failed={runtime.get('failed')}",
    )
    check(
        _table_counts(target) == before,
        "resume run leaves the table row counts unchanged",
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lm-m15-verify-"))
    try:
        print("=== part 1: production migration CLI (read-only source, real store) ===")
        legacy, target, report = part1_migration(tmp)
        print("=== part 2: every runtime table migrated (row counts) ===")
        part2_runtime_tables(report)
        print(
            "=== part 3: every cell preserved except the registered transformations ==="
        )
        part3_cell_fidelity(legacy, target, report)
        print(
            "=== part 4: relationship integrity (precheck == postcheck == fixture) ==="
        )
        part4_relationships(target, report)
        print("=== part 5: FTS rebuilds (report + measured in the database) ===")
        part5_fts(target, report)
        print("=== part 6: --resume is idempotent ===")
        part6_resume(tmp, legacy, target)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in RESULTS if not r[0]]
    print("\n=== SUMMARY ===")
    print(
        f"total={len(RESULTS)} passed={len(RESULTS) - len(failed)} failed={len(failed)}"
    )
    for _, name, detail in failed:
        print(f"  FAILED: {name} :: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
