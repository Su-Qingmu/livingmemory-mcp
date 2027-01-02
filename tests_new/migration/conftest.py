"""Fixtures: legacy plugin DB replicas + fake DocumentStore factory (M1-W1 tests)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

# allow running pytest from the project root or this directory
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from tests_new.migration.fakes import FakeDocumentStore  # noqa: E402

LEGACY_DOCUMENTS_DDL = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT,
    text TEXT NOT NULL,
    metadata TEXT DEFAULT '{}',
    created_at TEXT,
    updated_at TEXT
)
"""


def _legacy_factory_factory():
    """Return a create_document_store-like factory handing out FakeDocumentStore."""

    def factory(db_path, *args, **kwargs):
        return FakeDocumentStore(db_path)

    return factory


@pytest.fixture
def store_factory():
    return _legacy_factory_factory()


def make_legacy_db(path: Path, *, n_docs: int = 8, extra_tables: bool = True) -> Path:
    """Create a legacy-shaped plugin database under path."""
    conn = sqlite3.connect(str(path))
    conn.execute(LEGACY_DOCUMENTS_DDL)
    rows = _sample_rows(n_docs)
    for r in rows:
        conn.execute(
            "INSERT INTO documents (doc_id, text, metadata, created_at, updated_at) VALUES (?,?,?,?,?)",
            (r["doc_id"], r["text"], r["metadata"], r["created_at"], r["updated_at"]),
        )
    if extra_tables:
        conn.execute("""
            CREATE TABLE memory_sources (
                memory_id INTEGER PRIMARY KEY,
                source_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )""")
        conn.execute(
            "INSERT INTO memory_sources (memory_id, source_json, created_at, updated_at) VALUES (1, '[]', 1.0, 1.0)"
        )
        conn.execute("""
            CREATE TABLE graph_nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_key TEXT NOT NULL UNIQUE,
                node_type TEXT NOT NULL,
                node_value TEXT NOT NULL,
                canonical_value TEXT NOT NULL,
                metadata TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
        conn.execute(
            "INSERT INTO graph_nodes (node_key, node_type, node_value, canonical_value, metadata, created_at, updated_at)"
            " VALUES ('k1', 'person', 'alice', 'Alice', '{}', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
    conn.commit()
    conn.close()
    return path


def _sample_rows(n_docs: int) -> list[dict]:
    rows: list[dict] = []
    meta_full = {
        "importance": 0.8,
        "status": "active",
        "session_id": "qq:FriendMessage:123",
        "persona_id": "default",
        "access_count": 3,
        "last_access_time": 1760000000.5,
        "confidence": 0.9,
        "memory_type": "GENERAL",
        "create_time": 1759990000.0,
    }
    meta_chained = {
        "importance": 0.4,
        "access_count": 1,
        "superseded_by": 3,  # legacy row id: row3 is the replacement
        "superseded_at": 1760001000.0,
        "topics": ["work"],
    }
    meta_dangling = {
        "importance": 0.5,
        "superseded_by": 999,  # points at nothing
        "superseded_at": 1760002000.0,
    }
    for i in range(1, n_docs + 1):
        if i == 1:
            meta, doc_id = meta_full, "doc-001"
        elif i == 2:
            meta, doc_id = meta_chained, "doc-002"
        elif i == 4:
            meta, doc_id = meta_dangling, "doc-004"
        elif i == 3:
            meta, doc_id = (
                {"importance": 0.95, "session_id": "qq:FriendMessage:456"},
                "doc-003",
            )
        else:
            meta, doc_id = dict(meta_full), f"doc-{i:03d}"
            meta["importance"] = 0.5 + (i % 5) * 0.05
        rows.append(
            {
                "doc_id": doc_id,
                "text": f"记忆 {i:03d}：与协作者讨论 LivingMemory 迁移方案。",
                "metadata": json.dumps(meta, ensure_ascii=False),
                "created_at": f"2026-01-{min(28, i):02d} 10:30:00",
                "updated_at": f"2026-01-{min(28, i):02d} 12:00:00",
            }
        )
    return rows


@pytest.fixture
def legacy_db(tmp_path) -> Path:
    return make_legacy_db(tmp_path / "legacy.db")
