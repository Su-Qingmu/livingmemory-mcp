"""M1.5 migration tool tests: runtime tables, reconciliation, relations.

The synthetic legacy database carries the ported upstream runtime tables
(same DDL as the standalone schema - the tables were ported unchanged) plus
a legacy-shaped documents table.

These tests live under tests_new/storage/ on purpose: tests_new/fixtures/ and
tests_new/parity/ belong to the parallel W3-ext worker.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from livingmemory.migrations.cli import main
from livingmemory.migrations.legacy_reader import file_sha256
from livingmemory.ports.document_store import PORTABLE_LEGACY_TABLES
from livingmemory.storage.schema import (
    ATOM_SCHEMA_STATEMENTS,
    CONVERSATION_SCHEMA_STATEMENTS,
    EXTERNAL_API_SCHEMA_STATEMENTS,
    GRAPH_SCHEMA_STATEMENTS,
    MEMORY_SOURCE_SCHEMA_STATEMENTS,
    PROFILE_SCHEMA_STATEMENTS,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

LEGACY_DOCUMENTS_DDL = """
CREATE TABLE documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT,
    text TEXT NOT NULL,
    metadata TEXT DEFAULT '{}',
    created_at TEXT,
    updated_at TEXT
)
"""

LEGACY_RUNTIME_STATEMENTS = (
    GRAPH_SCHEMA_STATEMENTS
    + ATOM_SCHEMA_STATEMENTS
    + CONVERSATION_SCHEMA_STATEMENTS
    + MEMORY_SOURCE_SCHEMA_STATEMENTS
    + PROFILE_SCHEMA_STATEMENTS
    + EXTERNAL_API_SCHEMA_STATEMENTS
)

ATOM_COLUMNS = (
    "id, parent_memory_id, atom_type, content, entities, importance, "
    "confidence, created_at, last_accessed_at, last_reinforced_at, event_time, "
    "ttl_days, expires_at, status, reinforcement_count, decay_type, session_id, "
    "persona_id, metadata"
)


def build_legacy_db(path: Path, *, dangling: bool = False) -> Path:
    """Create a legacy plugin shaped database with the runtime tables."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(LEGACY_DOCUMENTS_DDL)
        for statement in LEGACY_RUNTIME_STATEMENTS:
            conn.execute(statement)
        # the legacy database may contain dangling references; keep the
        # fixture writable so we can create them on purpose
        conn.execute("PRAGMA foreign_keys = OFF")

        conn.executemany(
            "INSERT INTO documents (id, doc_id, text, metadata, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            [
                (
                    10,
                    "doc-001",
                    "用户喜欢喝茶",
                    "{}",
                    "2026-01-01 10:00:00",
                    "2026-01-01 10:00:00",
                ),
                (
                    20,
                    "doc-002",
                    "Bob works on LM-MCP",
                    "{}",
                    "2026-01-01 11:00:00",
                    "2026-01-01 11:00:00",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO memory_atoms ({}) VALUES ({})".format(
                ATOM_COLUMNS, ",".join("?" * 19)
            ),
            [
                (
                    1,
                    10,
                    "fact",
                    "用户喜欢喝茶",
                    "[]",
                    0.5,
                    0.7,
                    100.0,
                    200.0,
                    None,
                    None,
                    30.0,
                    300.0,
                    "active",
                    0,
                    "exponential",
                    None,
                    None,
                    "{}",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO graph_nodes (id, node_key, node_type, node_value, canonical_value,"
            " metadata, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            [
                (1, "k1", "person", "Alice", "Alice", "{}", "2026-01-01", "2026-01-01"),
                (
                    2,
                    "k2",
                    "project",
                    "LM-MCP",
                    "LM-MCP",
                    "{}",
                    "2026-01-01",
                    "2026-01-01",
                ),
            ],
        )
        conn.execute(
            "INSERT INTO graph_edges (id, edge_key, source_node_id, target_node_id,"
            " relation_type, source_memory_id, weight, confidence, status, metadata,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                "e1",
                1,
                2,
                "works_on",
                10,
                1.0,
                0.8,
                "active",
                "{}",
                "2026-01-01",
                "2026-01-01",
            ),
        )
        conn.execute(
            "INSERT INTO graph_entries (id, entry_key, source_memory_id, session_id,"
            " persona_id, entry_type, relation_type, content, metadata, edge_id,"
            " vector_doc_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                "en1",
                10,
                "s1",
                None,
                "fact",
                None,
                "用户喜欢喝茶",
                "{}",
                1,
                None,
                "2026-01-01",
                "2026-01-01",
            ),
        )
        conn.executemany(
            "INSERT INTO graph_entry_nodes (entry_id, node_id) VALUES (?,?)",
            [(1, 1), (1, 2)],
        )
        conn.execute(
            "INSERT INTO sessions (id, session_id, platform, created_at, last_active_at,"
            " message_count, participants, metadata) VALUES (?,?,?,?,?,?,?,?)",
            (1, "s1", "test", 100.0, 200.0, 1, "[]", "{}"),
        )
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, sender_id, sender_name,"
            " group_id, platform, timestamp, metadata) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (1, "s1", "user", "hello", "u1", None, None, "test", 100.0, "{}"),
        )
        conn.execute(
            "INSERT INTO memory_sources (memory_id, source_json, created_at, updated_at)"
            " VALUES (?,?,?,?)",
            (10, "[]", 1.0, 1.0),
        )
        conn.execute(
            "INSERT INTO memory_profiles (id, scope, persona_id, profile_json, pending_json,"
            " version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (1, "global", None, "{}", "[]", 0, 1.0, 2.0),
        )
        conn.execute(
            "INSERT INTO memory_profile_history (id, profile_id, version, profile_json,"
            " changed_fields, evidence_memory_ids, source, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (1, 1, 1, "{}", "[]", "[]", "reflection", 3.0),
        )
        conn.execute(
            "INSERT INTO external_api_keys (id, name, key_prefix, key_hash, scopes,"
            " allowed_personas, allowed_scopes, rate_limit_per_min, write_limit_per_min,"
            " created_at, last_used_at, revoked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                "key-1",
                "abc",
                "hash-1",
                '["read"]',
                None,
                None,
                60,
                20,
                1.0,
                None,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO external_api_idempotency (idempotency_key, memory_id, created_at)"
            " VALUES (?,?,?)",
            ("idem-1", 10, 1.0),
        )
        conn.execute(
            "INSERT INTO atom_store_fts_state (key, value) VALUES (?,?)",
            ("fts_format", "raw"),
        )
        # bookkeeping tables the batch explicitly does not move
        conn.execute(
            "CREATE TABLE db_version (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " version INTEGER NOT NULL, description TEXT, migrated_at TEXT NOT NULL,"
            " migration_duration_seconds REAL)"
        )
        conn.execute(
            "INSERT INTO db_version (version, migrated_at) VALUES (1, '2026-01-01')"
        )
        conn.execute(
            "CREATE TABLE migration_status (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
        )
        conn.execute("INSERT INTO migration_status (key, value) VALUES ('x', 'y')")

        if dangling:
            conn.execute(
                "INSERT INTO memory_atoms ({}) VALUES ({})".format(
                    ATOM_COLUMNS, ",".join("?" * 19)
                ),
                (
                    2,
                    999,
                    "fact",
                    "这条原子指向不存在的文档",
                    "[]",
                    0.5,
                    0.7,
                    100.0,
                    200.0,
                    None,
                    None,
                    30.0,
                    300.0,
                    "active",
                    0,
                    "exponential",
                    None,
                    None,
                    "{}",
                ),
            )
            conn.execute(
                "INSERT INTO graph_entries (id, entry_key, source_memory_id, session_id,"
                " persona_id, entry_type, relation_type, content, metadata, edge_id,"
                " vector_doc_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    2,
                    "en2",
                    10,
                    "s1",
                    None,
                    "fact",
                    None,
                    "悬空的边引用",
                    "{}",
                    99,
                    None,
                    "2026-01-01",
                    "2026-01-01",
                ),
            )
            conn.executemany(
                "INSERT INTO graph_entry_nodes (entry_id, node_id) VALUES (?,?)",
                [(2, 99)],
            )
            conn.execute(
                "INSERT INTO messages (id, session_id, role, content, sender_id, sender_name,"
                " group_id, platform, timestamp, metadata) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    2,
                    "missing-session",
                    "user",
                    "orphan",
                    "u2",
                    None,
                    None,
                    "test",
                    200.0,
                    "{}",
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _report(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _tables(report: dict) -> dict:
    return {item["table"]: item for item in report["runtime_tables"]["tables"]}


def _relations(report: dict, phase: str) -> dict:
    return {
        item["name"]: item for item in report["relationship_integrity"].get(phase, [])
    }


def test_dry_run_reports_runtime_tables_and_relations(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db", dangling=True)
    report_path = tmp_path / "report.json"
    code = main(["--source", str(legacy), "--dry-run", "--report", str(report_path)])
    assert code == 0
    assert not (tmp_path / "new.db").exists(), "dry-run must not create the target"

    rep = _report(report_path)
    runtime = rep["runtime_tables"]
    assert runtime["status"] == "planned"
    tables = {item["table"]: item for item in runtime["tables"]}
    assert tables["memory_atoms"]["source_rows"] == 2
    assert tables["graph_nodes"]["source_rows"] == 2
    assert tables["graph_edges"]["source_rows"] == 1
    assert tables["sessions"]["source_rows"] == 1
    assert tables["messages"]["source_rows"] == 2

    precheck = _relations(rep, "precheck")
    atoms = precheck["memory_atoms.parent_memory_id -> documents.id"]
    assert atoms["dangling"] == 1
    assert atoms["samples"][0]["missing_parent"] == 999
    assert precheck["graph_entries.edge_id -> graph_edges.id"]["dangling"] == 1
    assert precheck["graph_entry_nodes.node_id -> graph_nodes.id"]["dangling"] == 1
    assert precheck["messages.session_id -> sessions.session_id"]["dangling"] == 1


def test_full_run_migrates_every_runtime_table(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "new.db"
    report_path = tmp_path / "report.json"
    code = main(
        [
            "--source",
            str(legacy),
            "--target",
            str(target),
            "--validate",
            "--report",
            str(report_path),
        ]
    )
    assert code == 0

    rep = _report(report_path)
    tables = _tables(rep)
    expected_rows = {
        "memory_atoms": 1,
        "graph_nodes": 2,
        "graph_edges": 1,
        "graph_entries": 1,
        "graph_entry_nodes": 2,
        "sessions": 1,
        "messages": 1,
        "memory_sources": 1,
        "memory_profiles": 1,
        "memory_profile_history": 1,
        "external_api_keys": 1,
        "external_api_idempotency": 1,
        "atom_store_fts_state": 1,
    }
    for table, rows in expected_rows.items():
        item = tables[table]
        assert item["source_rows"] == rows, table
        assert item["imported"] == rows, table
        assert item["failed"] == 0, table
        assert item["target_rows"] == rows, table
        assert item["target_matches_expected"] is True, table
        assert item["target_sha256"], table

    fts = rep["fts_rebuild"]
    assert fts["memory_atoms_fts"]["consistent"] is True
    assert fts["memory_atoms_fts"]["base_rows"] == 1
    assert fts["livingmemory_graph_entries_fts"]["consistent"] is True
    assert fts["livingmemory_graph_entries_fts"]["base_rows"] == 1
    assert fts["notes"]


def test_document_references_are_remapped_into_the_new_id_space(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "new.db"
    code = main(["--source", str(legacy), "--target", str(target), "--validate"])
    assert code == 0

    conn = sqlite3.connect(str(target))
    try:
        # legacy document ids were 10 / 20, the new ones are 1 / 2
        doc_ids = [
            row[0] for row in conn.execute("SELECT id FROM documents ORDER BY id")
        ]
        assert doc_ids == [1, 2]
        assert conn.execute("SELECT parent_memory_id FROM memory_atoms").fetchall() == [
            (1,)
        ]
        assert conn.execute("SELECT memory_id FROM memory_sources").fetchall() == [(1,)]
        assert conn.execute("SELECT source_memory_id FROM graph_edges").fetchall() == [
            (1,)
        ]
        assert conn.execute(
            "SELECT source_memory_id FROM graph_entries"
        ).fetchall() == [(1,)]
        assert conn.execute(
            "SELECT memory_id FROM external_api_idempotency"
        ).fetchall() == [(1,)]
        # the FTS format marker follows the standalone tokenization
        assert conn.execute(
            "SELECT value FROM atom_store_fts_state WHERE key = 'fts_format'"
        ).fetchall() == [("tokenized",)]
    finally:
        conn.close()


def test_source_database_stays_byte_identical(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db", dangling=True)
    before = file_sha256(legacy)
    main(["--source", str(legacy), "--target", str(tmp_path / "new.db")])
    assert file_sha256(legacy) == before
    assert not (legacy.parent / "legacy.db-wal").exists()
    assert not (legacy.parent / "legacy.db-shm").exists()


def test_dangling_references_are_counted_and_rows_reported(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db", dangling=True)
    target = tmp_path / "new.db"
    report_path = tmp_path / "report.json"
    code = main(
        [
            "--source",
            str(legacy),
            "--target",
            str(target),
            "--report",
            str(report_path),
        ]
    )
    # a dangling reference must never make the import reject a row
    assert code == 0

    rep = _report(report_path)
    precheck = _relations(rep, "precheck")
    postcheck = _relations(rep, "postcheck")
    atoms_name = "memory_atoms.parent_memory_id -> documents.id"
    assert precheck[atoms_name]["dangling"] == 1
    assert postcheck[atoms_name]["dangling"] == 1
    assert postcheck[atoms_name]["unresolved_remap"] == 1
    assert postcheck[atoms_name]["samples"][0]["missing_parent"] == 999
    assert postcheck["graph_entries.edge_id -> graph_edges.id"]["dangling"] == 1
    assert postcheck["graph_entry_nodes.node_id -> graph_nodes.id"]["dangling"] == 1
    assert postcheck["messages.session_id -> sessions.session_id"]["dangling"] == 1

    tables = _tables(rep)
    # every source row was migrated, none was dropped
    assert tables["memory_atoms"]["source_rows"] == 2
    assert tables["memory_atoms"]["imported"] == 2
    assert tables["memory_atoms"]["failed"] == 0
    assert tables["graph_entries"]["failed"] == 0
    assert tables["messages"]["failed"] == 0

    conn = sqlite3.connect(str(target))
    try:
        # the dangling atom kept its legacy value and was imported
        assert conn.execute(
            "SELECT parent_memory_id FROM memory_atoms ORDER BY id"
        ).fetchall() == [(1,), (999,)]
    finally:
        conn.close()


def test_resume_is_idempotent(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "new.db"
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "--source",
                str(legacy),
                "--target",
                str(target),
                "--resume",
                "--report",
                str(report_path),
            ]
        )
        == 0
    )

    second = tmp_path / "report2.json"
    code = main(
        [
            "--source",
            str(legacy),
            "--target",
            str(target),
            "--resume",
            "--report",
            str(second),
        ]
    )
    assert code == 0
    rep = _report(second)
    tables = _tables(rep)
    assert tables["graph_nodes"]["imported"] == 0
    assert tables["graph_nodes"]["skipped"] == 2
    assert tables["graph_nodes"]["failed"] == 0

    conn = sqlite3.connect(str(target))
    try:
        assert conn.execute("SELECT COUNT(*) FROM graph_nodes").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM memory_atoms").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM memory_atoms_fts").fetchone()[0] == 1
    finally:
        conn.close()


def test_report_states_the_explicitly_excluded_scope(tmp_path):
    legacy = build_legacy_db(tmp_path / "legacy.db")
    report_path = tmp_path / "report.json"
    assert (
        main(
            [
                "--source",
                str(legacy),
                "--target",
                str(tmp_path / "new.db"),
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    rep = _report(report_path)
    notes = " ".join(rep["scope_notes"])
    assert "external_api_keys" in notes
    assert "tokens/grants" in notes
    assert "M2" in notes
    assert "db_version" in notes
    assert "migration_status" in notes
    assert "lm_schema_version" in notes

    names = {item["name"] for item in rep["tables_not_migrated"]}
    assert "db_version" in names
    assert "migration_status" in names


def test_migration_tool_writes_no_sql_for_the_portable_tables():
    """The storage layer owns every statement for the ported tables."""
    package = _PROJECT_ROOT / "livingmemory" / "migrations"
    pattern = re.compile(
        r"\b(insert\s+into|update|delete\s+from|replace\s+into)\s+[\"']?([A-Za-z_][A-Za-z0-9_]*)",
        re.IGNORECASE,
    )
    offenders = []
    for path in sorted(package.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            if match.group(2).lower() in PORTABLE_LEGACY_TABLES:
                offenders.append(f"{path.name}: {match.group(0)}")
    assert offenders == []
