"""Synthetic legacy-database fixture for migration / parity tests.

Replaceable on purpose (M1 W3): the authoritative legacy schema binding
happens when the real migration tool (W-migration) lands.  This module models
the staging shape from docs/standalone/database-migration.md §3:
  legacy documents(id, doc_id, text, created_at, updated_at, metadata JSON)
+ the plugin-owned memory_sources table, exported read-only to JSONL.

Categories covered (database-migration.md §3 step 2 / §9):
* plain active rows (Chinese and English content)
* superseded chains (metadata.status="superseded", metadata.superseded_by)
* dual-temporal rows (valid_from / valid_to in metadata)
* unparseable metadata (broken JSON string) -> must survive export, be
  counted in the migration report, and never crash the import
* rows with NULL metadata
* dual temporal cannot be inferred -> tx_from/tx_to stay NULL and the
  uninferrable count is reported (ADR-019)
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

LEGACY_DOCUMENTS_DDL = """
CREATE TABLE documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT UNIQUE,
    text TEXT NOT NULL,
    created_at REAL,
    updated_at REAL,
    metadata TEXT
);
"""

LEGACY_MEMORY_SOURCES_DDL = """
CREATE TABLE memory_sources (
    memory_id INTEGER,
    source TEXT
);
"""


@dataclass(frozen=True, slots=True)
class LegacyRow:
    """One legacy documents row (metadata kept as the raw string)."""

    doc_id: str
    text: str
    created_at: float
    updated_at: float
    metadata: str | None  # raw JSON as stored; may be broken or None


@dataclass(frozen=True, slots=True)
class LegacyDataset:
    rows: tuple[LegacyRow, ...]
    sources: tuple[tuple[int, str], ...] = ()
    notes: tuple[str, ...] = field(default=())


_T = 1_700_000_000.0

# One dataset covering every migration-relevant category.  Deterministic.
DEFAULT_DATASET = LegacyDataset(
    rows=(
        # plain active rows
        LegacyRow(
            "doc-001",
            "用户喜欢在早晨用番茄工作法安排任务",
            _T + 10,
            _T + 10,
            '{"importance": 0.7, "status": "active"}',
        ),
        LegacyRow(
            "doc-002",
            "The deploy window is every Tuesday 09:00 UTC",
            _T + 20,
            _T + 20,
            '{"importance": 0.5, "status": "active"}',
        ),
        LegacyRow(
            "doc-003",
            "项目 LM-MCP 的评审会议定在周四下午",
            _T + 30,
            _T + 30,
            '{"importance": 0.6, "access_count": 3}',
        ),
        # superseded chain: doc-004 replaced by doc-005
        LegacyRow(
            "doc-004",
            "旧版接口地址是 api.example.com/v1",
            _T + 40,
            _T + 45,
            '{"importance": 0.4, "status": "superseded", "superseded_by": "doc-005", "superseded_at": %f}'
            % (_T + 45),
        ),
        LegacyRow(
            "doc-005",
            "新接口地址迁移到 api.example.com/v2",
            _T + 45,
            _T + 45,
            '{"importance": 0.8, "status": "active"}',
        ),
        # dual-temporal: valid window recorded in metadata
        LegacyRow(
            "doc-006",
            "租约合同有效期 2026-01-01 至 2026-12-31",
            _T + 50,
            _T + 50,
            '{"importance": 0.9, "valid_from": 1767225600.0, "valid_to": 1798761600.0}',
        ),
        # dual-temporal open-ended
        LegacyRow(
            "doc-007",
            "用户偏好浅色主题界面",
            _T + 60,
            _T + 60,
            '{"importance": 0.55, "valid_from": 1767225600.0}',
        ),
        # unparseable metadata: export must survive, import must count it
        LegacyRow(
            "doc-008",
            '这条记忆的元数据被截断了 {"importance": 0.4, BROKEN',
            _T + 70,
            _T + 70,
            '{"importance": 0.4, BROKEN',
        ),
        # NULL metadata
        LegacyRow("doc-009", "没有元数据的旧记忆条目", _T + 80, _T + 80, None),
        # superseded with no superseded_at (tx time cannot be inferred)
        LegacyRow(
            "doc-010",
            "过期的发布计划，无失效时间戳",
            _T + 90,
            _T + 90,
            '{"importance": 0.3, "status": "superseded"}',
        ),
        # Chinese-English mixed content for recall parity
        LegacyRow(
            "doc-011",
            "使用 faiss 建索引时注意维度一致",
            _T + 100,
            _T + 100,
            '{"importance": 0.6}',
        ),
        LegacyRow(
            "doc-012",
            "混合检索默认用 RRF k=60 融合",
            _T + 110,
            _T + 110,
            '{"importance": 0.6}',
        ),
        # duplicate text of doc-002 (dedup semantics during migration)
        LegacyRow(
            "doc-013",
            "The deploy window is every Tuesday 09:00 UTC",
            _T + 120,
            _T + 120,
            '{"importance": 0.5}',
        ),
    ),
    sources=(
        (
            1,
            json.dumps({"source": "原始会话片段 A", "ts": _T + 10}, ensure_ascii=False),
        ),
        (
            4,
            json.dumps({"source": "原始会话片段 B", "ts": _T + 40}, ensure_ascii=False),
        ),
    ),
    notes=(
        "doc-008 metadata is intentionally unparseable JSON",
        "doc-010 superseded without superseded_at -> tx time uninferrable (ADR-019)",
        "doc-013 duplicates doc-002 text (dedup check)",
    ),
)


def build_legacy_db(
    path: str | Path, dataset: LegacyDataset = DEFAULT_DATASET
) -> LegacyDataset:
    """Create a legacy-shaped SQLite file with the dataset; returns the dataset."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(LEGACY_DOCUMENTS_DDL)
        conn.execute(LEGACY_MEMORY_SOURCES_DDL)
        for row in dataset.rows:
            conn.execute(
                "INSERT INTO documents (doc_id, text, created_at, updated_at, metadata) VALUES (?, ?, ?, ?, ?)",
                (row.doc_id, row.text, row.created_at, row.updated_at, row.metadata),
            )
        for memory_id, source in dataset.sources:
            conn.execute(
                "INSERT INTO memory_sources (memory_id, source) VALUES (?, ?)",
                (memory_id, source),
            )
        conn.commit()
    finally:
        conn.close()
    return dataset


def export_staging_jsonl(
    path: str | Path, dataset: LegacyDataset = DEFAULT_DATASET
) -> str:
    """Read-only export to staging JSONL (database-migration.md §3 step 1).

    One JSON object per document row.  Returns the sha256 checksum over the
    exported lines so the import side can verify transfer integrity.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in dataset.rows:
            line = json.dumps(
                {
                    "doc_id": row.doc_id,
                    "text": row.text,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                    "metadata_raw": row.metadata,
                },
                ensure_ascii=False,
            )
            fh.write(line + "\n")
            digest.update(line.encode("utf-8"))
    return digest.hexdigest()


def load_staging_jsonl(path: str | Path) -> tuple[list[dict], str]:
    """Read a staging JSONL export; returns (rows, recomputed sha256)."""
    path = Path(path)
    digest = hashlib.sha256()
    rows: list[dict] = []
    with path.open("r", encoding="utf-8", newline="\n") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            digest.update(line.encode("utf-8"))
            rows.append(json.loads(line))
    return rows, digest.hexdigest()


# ---------------------------------------------------------------------------
# M1.5 batch (ADR-023): relational legacy runtime tables
# ---------------------------------------------------------------------------
# The upstream plugin tables are ported into the standalone store WITHOUT
# structural change (livingmemory/storage/schema.py), therefore the legacy
# source database carries exactly the target DDL for them - which is what
# makes the ADR-023 bulk import a plain column-for-column INSERT.
#
# The fixture injects a FIXED number of dangling references (EXPECTED_DANGLING)
# so the reconciliation report has a deterministic, assertable expectation.
# Every injected row is marked in its metadata column with
# {"dangling": "<relation>"} so a failing assertion can be traced to a row.
#
# documents keeps the staging shape of the M1 batch (13 rows, ids 1..13) so
# the existing documents fixture and its assertions stay untouched.

LEGACY_RUNTIME_DDL: dict[str, str] = {
    "graph_nodes": """
CREATE TABLE graph_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_key TEXT NOT NULL UNIQUE,
    node_type TEXT NOT NULL,
    node_value TEXT NOT NULL,
    canonical_value TEXT NOT NULL,
    metadata TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
""",
    "graph_edges": """
CREATE TABLE graph_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    edge_key TEXT NOT NULL UNIQUE,
    source_node_id INTEGER NOT NULL,
    target_node_id INTEGER NOT NULL,
    relation_type TEXT NOT NULL,
    source_memory_id INTEGER NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    confidence REAL NOT NULL DEFAULT 0.8,
    status TEXT NOT NULL DEFAULT 'active',
    metadata TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(source_node_id) REFERENCES graph_nodes(id) ON DELETE CASCADE,
    FOREIGN KEY(target_node_id) REFERENCES graph_nodes(id) ON DELETE CASCADE
)
""",
    "graph_entries": """
CREATE TABLE graph_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_key TEXT NOT NULL UNIQUE,
    source_memory_id INTEGER NOT NULL,
    session_id TEXT,
    persona_id TEXT,
    entry_type TEXT NOT NULL,
    relation_type TEXT,
    content TEXT NOT NULL,
    metadata TEXT DEFAULT '{}',
    edge_id INTEGER,
    vector_doc_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(edge_id) REFERENCES graph_edges(id) ON DELETE CASCADE
)
""",
    "graph_entry_nodes": """
CREATE TABLE graph_entry_nodes (
    entry_id INTEGER NOT NULL,
    node_id INTEGER NOT NULL,
    PRIMARY KEY(entry_id, node_id),
    FOREIGN KEY(entry_id) REFERENCES graph_entries(id) ON DELETE CASCADE,
    FOREIGN KEY(node_id) REFERENCES graph_nodes(id) ON DELETE CASCADE
)
""",
    "memory_atoms": """
CREATE TABLE memory_atoms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_memory_id INTEGER NOT NULL,
    atom_type TEXT NOT NULL DEFAULT 'unknown',
    content TEXT NOT NULL,
    entities TEXT DEFAULT '[]',
    importance REAL NOT NULL DEFAULT 0.5,
    confidence REAL NOT NULL DEFAULT 0.7,
    created_at REAL NOT NULL,
    last_accessed_at REAL NOT NULL,
    last_reinforced_at REAL,
    event_time REAL,
    ttl_days REAL NOT NULL DEFAULT 30.0,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    reinforcement_count INTEGER NOT NULL DEFAULT 0,
    decay_type TEXT NOT NULL DEFAULT 'exponential',
    session_id TEXT,
    persona_id TEXT,
    metadata TEXT DEFAULT '{}'
)
""",
    "atom_store_fts_state": """
CREATE TABLE atom_store_fts_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
""",
    "sessions": """
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT UNIQUE NOT NULL,
    platform TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    message_count INTEGER DEFAULT 0,
    participants TEXT DEFAULT '[]',
    metadata TEXT DEFAULT '{}'
)
""",
    "messages": """
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT,
    group_id TEXT,
    platform TEXT,
    timestamp REAL NOT NULL,
    metadata TEXT DEFAULT '{}',
    FOREIGN KEY (session_id) REFERENCES sessions(session_id)
)
""",
    "memory_sources": """
CREATE TABLE memory_sources (
    memory_id INTEGER PRIMARY KEY,
    source_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
""",
    "memory_profiles": """
CREATE TABLE memory_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    persona_id TEXT,
    profile_json TEXT NOT NULL DEFAULT '{}',
    pending_json TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(scope, persona_id)
)
""",
    "memory_profile_history": """
CREATE TABLE memory_profile_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    profile_json TEXT NOT NULL,
    changed_fields TEXT NOT NULL DEFAULT '[]',
    evidence_memory_ids TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'reflection',
    created_at REAL NOT NULL,
    FOREIGN KEY(profile_id) REFERENCES memory_profiles(id) ON DELETE CASCADE
)
""",
    "external_api_keys": """
CREATE TABLE external_api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL DEFAULT '["read"]',
    allowed_personas TEXT,
    allowed_scopes TEXT,
    rate_limit_per_min INTEGER NOT NULL DEFAULT 60,
    write_limit_per_min INTEGER NOT NULL DEFAULT 20,
    created_at REAL NOT NULL,
    last_used_at REAL,
    revoked_at REAL
)
""",
    "external_api_idempotency": """
CREATE TABLE external_api_idempotency (
    idempotency_key TEXT PRIMARY KEY,
    memory_id INTEGER NOT NULL,
    created_at REAL NOT NULL
)
""",
    "memory_atoms_fts": """
CREATE VIRTUAL TABLE memory_atoms_fts
USING fts5(content, atom_id UNINDEXED, tokenize='unicode61')
""",
    "livingmemory_graph_entries_fts": """
CREATE VIRTUAL TABLE livingmemory_graph_entries_fts
USING fts5(content, entry_id UNINDEXED, tokenize='unicode61')
""",
}

#: Import order: parents before children (ports-contract §11).
LEGACY_RUNTIME_TABLE_ORDER: tuple[str, ...] = (
    "graph_nodes",
    "graph_edges",
    "graph_entries",
    "graph_entry_nodes",
    "memory_atoms",
    "sessions",
    "messages",
    "memory_sources",
    "memory_profiles",
    "memory_profile_history",
    "external_api_keys",
    "external_api_idempotency",
    "atom_store_fts_state",
)

#: FTS tables are REBUILT from their base table, never imported (ADR-023).
LEGACY_FTS_TABLE_ORDER: tuple[str, ...] = (
    "memory_atoms_fts",
    "livingmemory_graph_entries_fts",
)

# -- relation keys ----------------------------------------------------------
RELATION_ATOM_PARENT = "memory_atoms.parent_memory_id->documents.id"
RELATION_EDGE_SOURCE = "graph_edges.source_node_id->graph_nodes.id"
RELATION_EDGE_TARGET = "graph_edges.target_node_id->graph_nodes.id"
RELATION_ENTRY_EDGE = "graph_entries.edge_id->graph_edges.id"
RELATION_ENTRY_NODE_ENTRY = "graph_entry_nodes.entry_id->graph_entries.id"
RELATION_ENTRY_NODE_NODE = "graph_entry_nodes.node_id->graph_nodes.id"
RELATION_MESSAGE_SESSION = "messages.session_id->sessions.session_id"
RELATION_HISTORY_PROFILE = "memory_profile_history.profile_id->memory_profiles.id"
RELATION_IDEMPOTENCY_MEMORY = "external_api_idempotency.memory_id->documents.id"

#: ADR-023 frozen relation list (M1.5 acceptance criterion).
FROZEN_RELATION_KEYS: tuple[str, ...] = (
    RELATION_ATOM_PARENT,
    RELATION_EDGE_SOURCE,
    RELATION_EDGE_TARGET,
    RELATION_ENTRY_EDGE,
    RELATION_ENTRY_NODE_ENTRY,
    RELATION_ENTRY_NODE_NODE,
    RELATION_MESSAGE_SESSION,
)

#: Relations beyond the frozen list: reported, but not part of the gate.
EXTRA_RELATION_KEYS: tuple[str, ...] = (
    RELATION_HISTORY_PROFILE,
    RELATION_IDEMPOTENCY_MEMORY,
)

#: Fixed dangling-reference counts injected by this fixture (do not mutate).
EXPECTED_DANGLING: dict[str, int] = {
    RELATION_ATOM_PARENT: 2,
    RELATION_EDGE_SOURCE: 1,
    RELATION_EDGE_TARGET: 1,
    RELATION_ENTRY_EDGE: 1,
    RELATION_ENTRY_NODE_ENTRY: 1,
    RELATION_ENTRY_NODE_NODE: 1,
    RELATION_MESSAGE_SESSION: 2,
    RELATION_HISTORY_PROFILE: 1,
    RELATION_IDEMPOTENCY_MEMORY: 0,
}

#: Fixed expected row counts per portable table (do not mutate).
EXPECTED_TABLE_ROW_COUNTS: dict[str, int] = {
    "graph_nodes": 5,
    "graph_edges": 6,
    "graph_entries": 5,
    "graph_entry_nodes": 11,
    "memory_atoms": 7,
    "sessions": 2,
    "messages": 7,
    "memory_sources": 2,
    "memory_profiles": 2,
    "memory_profile_history": 3,
    "external_api_keys": 2,
    "external_api_idempotency": 2,
    "atom_store_fts_state": 2,
}

#: Total number of runtime rows the fixture writes (56).
EXPECTED_TOTAL_RUNTIME_ROWS: int = sum(EXPECTED_TABLE_ROW_COUNTS.values())

_TXT = "2026-01-01T00:00:00"


@dataclass(frozen=True, slots=True)
class LegacyTable:
    """One legacy runtime table: column names plus rows in tuple form."""

    name: str
    columns: tuple[str, ...]
    rows: tuple[tuple, ...]

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass(frozen=True, slots=True)
class LegacyRuntimeDataset:
    """The relational legacy dataset (runtime tables + dangling expectations)."""

    tables: tuple[LegacyTable, ...]
    dangling: dict = field(default_factory=dict)
    notes: tuple[str, ...] = field(default=())

    def table(self, name: str) -> LegacyTable:
        for item in self.tables:
            if item.name == name:
                return item
        raise KeyError(name)


_GRAPH_NODES = LegacyTable(
    name="graph_nodes",
    columns=(
        "id",
        "node_key",
        "node_type",
        "node_value",
        "canonical_value",
        "metadata",
        "created_at",
        "updated_at",
    ),
    rows=(
        (
            1,
            "person:suqingmu",
            "person",
            "苏清沐",
            "苏清沐",
            '{"source":"fixture"}',
            _TXT,
            _TXT,
        ),
        (
            2,
            "project:lm-mcp",
            "project",
            "LM-MCP",
            "LM-MCP",
            '{"source":"fixture"}',
            _TXT,
            _TXT,
        ),
        (3, "tool:faiss", "tool", "faiss", "faiss", '{"source":"fixture"}', _TXT, _TXT),
        (
            4,
            "pref:theme",
            "preference",
            "浅色主题",
            "浅色主题",
            '{"source":"fixture"}',
            _TXT,
            _TXT,
        ),
        (
            5,
            "org:ntit",
            "organization",
            "南通理工学院",
            "南通理工学院",
            '{"source":"fixture"}',
            _TXT,
            _TXT,
        ),
    ),
)

_GRAPH_EDGES = LegacyTable(
    name="graph_edges",
    columns=(
        "id",
        "edge_key",
        "source_node_id",
        "target_node_id",
        "relation_type",
        "source_memory_id",
        "weight",
        "confidence",
        "status",
        "metadata",
        "created_at",
        "updated_at",
    ),
    rows=(
        (1, "edge:1->2", 1, 2, "works_on", 1, 1.0, 0.9, "active", "{}", _TXT, _TXT),
        (2, "edge:2->3", 2, 3, "uses", 2, 0.8, 0.8, "active", "{}", _TXT, _TXT),
        (3, "edge:1->4", 1, 4, "prefers", 3, 0.6, 0.7, "active", "{}", _TXT, _TXT),
        (
            4,
            "edge:1->5",
            1,
            5,
            "affiliated_with",
            4,
            0.9,
            0.85,
            "active",
            "{}",
            _TXT,
            _TXT,
        ),
        # dangling source node (node 999 does not exist)
        (
            5,
            "edge:999->2",
            999,
            2,
            "mentions",
            5,
            0.5,
            0.5,
            "active",
            '{"dangling":"graph_edges.source_node_id"}',
            _TXT,
            _TXT,
        ),
        # dangling target node (node 998 does not exist)
        (
            6,
            "edge:2->998",
            2,
            998,
            "mentions",
            6,
            0.5,
            0.5,
            "active",
            '{"dangling":"graph_edges.target_node_id"}',
            _TXT,
            _TXT,
        ),
    ),
)

_GRAPH_ENTRIES = LegacyTable(
    name="graph_entries",
    columns=(
        "id",
        "entry_key",
        "source_memory_id",
        "session_id",
        "persona_id",
        "entry_type",
        "relation_type",
        "content",
        "metadata",
        "edge_id",
        "vector_doc_id",
        "created_at",
        "updated_at",
    ),
    rows=(
        (
            1,
            "entry:1",
            1,
            "sess-001",
            "persona-suqingmu",
            "edge",
            "works_on",
            "苏清沐 在 项目 LM-MCP 上工作",
            "{}",
            1,
            None,
            _TXT,
            _TXT,
        ),
        (
            2,
            "entry:2",
            2,
            "sess-001",
            "persona-suqingmu",
            "edge",
            "uses",
            "项目 LM-MCP 使用 faiss 建立向量索引",
            "{}",
            2,
            None,
            _TXT,
            _TXT,
        ),
        (
            3,
            "entry:3",
            3,
            "sess-002",
            "persona-suqingmu",
            "edge",
            "prefers",
            "苏清沐 偏好 浅色主题 界面",
            "{}",
            3,
            None,
            _TXT,
            _TXT,
        ),
        (
            4,
            "entry:4",
            4,
            "sess-002",
            "persona-suqingmu",
            "edge",
            "affiliated_with",
            "苏清沐 就读于 南通理工学院",
            "{}",
            4,
            None,
            _TXT,
            _TXT,
        ),
        # dangling edge reference (edge 777 does not exist)
        (
            5,
            "entry:5",
            5,
            None,
            "persona-suqingmu",
            "edge",
            "mentions",
            "悬空边引用条目：被引用的边不存在",
            '{"dangling":"graph_entries.edge_id"}',
            777,
            None,
            _TXT,
            _TXT,
        ),
    ),
)

_GRAPH_ENTRY_NODES = LegacyTable(
    name="graph_entry_nodes",
    columns=("entry_id", "node_id"),
    rows=(
        (1, 1),
        (1, 2),
        (2, 2),
        (2, 3),
        (3, 1),
        (3, 4),
        (4, 1),
        (4, 5),
        (5, 2),
        # dangling entry reference (entry 88 does not exist)
        (88, 2),
        # dangling node reference (node 77 does not exist)
        (1, 77),
    ),
)

_MEMORY_ATOMS = LegacyTable(
    name="memory_atoms",
    columns=(
        "id",
        "parent_memory_id",
        "atom_type",
        "content",
        "entities",
        "importance",
        "confidence",
        "created_at",
        "last_accessed_at",
        "last_reinforced_at",
        "event_time",
        "ttl_days",
        "expires_at",
        "status",
        "reinforcement_count",
        "decay_type",
        "session_id",
        "persona_id",
        "metadata",
    ),
    rows=(
        (
            1,
            1,
            "fact",
            "苏清沐 在 项目 LM-MCP 上工作",
            '["苏清沐","LM-MCP"]',
            0.8,
            0.9,
            _T + 10,
            _T + 20,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            2,
            "exponential",
            "sess-001",
            "persona-suqingmu",
            "{}",
        ),
        (
            2,
            2,
            "fact",
            "部署窗口在每周二 09:00 UTC",
            '["UTC"]',
            0.5,
            0.8,
            _T + 20,
            _T + 30,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            1,
            "exponential",
            "sess-001",
            "persona-suqingmu",
            "{}",
        ),
        (
            3,
            3,
            "preference",
            "用户偏好浅色主题界面",
            '["浅色主题"]',
            0.55,
            0.75,
            _T + 50,
            _T + 60,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            0,
            "exponential",
            "sess-002",
            "persona-suqingmu",
            "{}",
        ),
        (
            4,
            4,
            "fact",
            "使用 faiss 建索引时注意维度一致",
            '["faiss"]',
            0.6,
            0.8,
            _T + 100,
            _T + 110,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            1,
            "exponential",
            "sess-002",
            "persona-suqingmu",
            "{}",
        ),
        (
            5,
            7,
            "fact",
            "用户习惯用番茄工作法安排早晨任务",
            '["番茄工作法"]',
            0.7,
            0.85,
            _T + 120,
            _T + 130,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            3,
            "exponential",
            "sess-001",
            "persona-suqingmu",
            "{}",
        ),
        # dangling parent memory (documents.id 9001 does not exist)
        (
            6,
            9001,
            "fact",
            "悬空父记忆引用的原子：父 documents.id 9001 不存在",
            "[]",
            0.3,
            0.4,
            _T + 140,
            _T + 140,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            0,
            "exponential",
            None,
            None,
            '{"dangling":"memory_atoms.parent_memory_id"}',
        ),
        # dangling parent memory (documents.id 9002 does not exist)
        (
            7,
            9002,
            "fact",
            "第二个悬空父记忆引用的原子：父 documents.id 9002 不存在",
            "[]",
            0.3,
            0.4,
            _T + 150,
            _T + 150,
            None,
            None,
            30.0,
            _T + 30 * 86400.0,
            "active",
            0,
            "exponential",
            None,
            None,
            '{"dangling":"memory_atoms.parent_memory_id"}',
        ),
    ),
)

_SESSIONS = LegacyTable(
    name="sessions",
    columns=(
        "id",
        "session_id",
        "platform",
        "created_at",
        "last_active_at",
        "message_count",
        "participants",
        "metadata",
    ),
    rows=(
        (1, "sess-001", "test", _T, _T + 130, 3, '["苏清沐"]', "{}"),
        (2, "sess-002", "test", _T + 40, _T + 110, 2, '["苏清沐","助手"]', "{}"),
    ),
)

_MESSAGES = LegacyTable(
    name="messages",
    columns=(
        "id",
        "session_id",
        "role",
        "content",
        "sender_id",
        "sender_name",
        "group_id",
        "platform",
        "timestamp",
        "metadata",
    ),
    rows=(
        (
            1,
            "sess-001",
            "user",
            "你好，帮我看下 LM-MCP 的全表迁移计划",
            "u-1",
            "苏清沐",
            None,
            "test",
            _T + 10,
            "{}",
        ),
        (
            2,
            "sess-001",
            "assistant",
            "好的，先补全表迁移再开 W2",
            "a-1",
            "助手",
            None,
            "test",
            _T + 20,
            "{}",
        ),
        (
            3,
            "sess-001",
            "user",
            "部署窗口在每周二",
            "u-1",
            "苏清沐",
            None,
            "test",
            _T + 30,
            "{}",
        ),
        (
            4,
            "sess-002",
            "user",
            "我喜欢浅色主题",
            "u-1",
            "苏清沐",
            None,
            "test",
            _T + 50,
            "{}",
        ),
        (
            5,
            "sess-002",
            "assistant",
            "已记录该偏好",
            "a-1",
            "助手",
            None,
            "test",
            _T + 60,
            "{}",
        ),
        # dangling session references (sess-missing-1 / sess-missing-2)
        (
            6,
            "sess-missing-1",
            "user",
            "指向不存在会话的消息 1",
            "u-2",
            "访客",
            None,
            "test",
            _T + 70,
            '{"dangling":"messages.session_id"}',
        ),
        (
            7,
            "sess-missing-2",
            "user",
            "指向不存在会话的消息 2",
            "u-2",
            "访客",
            None,
            "test",
            _T + 80,
            '{"dangling":"messages.session_id"}',
        ),
    ),
)

_MEMORY_SOURCES = LegacyTable(
    name="memory_sources",
    columns=("memory_id", "source_json", "created_at", "updated_at"),
    rows=(
        (1, '{"source":"原始会话片段 A","ts":1700000010.0}', _T + 10, _T + 10),
        (4, '{"source":"原始会话片段 B","ts":1700000040.0}', _T + 40, _T + 40),
    ),
)

_MEMORY_PROFILES = LegacyTable(
    name="memory_profiles",
    columns=(
        "id",
        "scope",
        "persona_id",
        "profile_json",
        "pending_json",
        "version",
        "created_at",
        "updated_at",
    ),
    rows=(
        (
            1,
            "user:suqingmu",
            "persona-suqingmu",
            '{"name":"苏清沐","preferences":{"theme":"light"}}',
            "[]",
            2,
            _T,
            _T + 100,
        ),
        (2, "space:shared", None, '{"style":"concise"}', "[]", 1, _T + 20, _T + 20),
    ),
)

_MEMORY_PROFILE_HISTORY = LegacyTable(
    name="memory_profile_history",
    columns=(
        "id",
        "profile_id",
        "version",
        "profile_json",
        "changed_fields",
        "evidence_memory_ids",
        "source",
        "created_at",
    ),
    rows=(
        (1, 1, 1, '{"name":"苏清沐"}', '["name"]', "[1]", "reflection", _T + 10),
        (
            2,
            1,
            2,
            '{"name":"苏清沐","preferences":{"theme":"light"}}',
            '["preferences"]',
            "[3]",
            "reflection",
            _T + 100,
        ),
        # dangling profile reference (profile 404 does not exist)
        (3, 404, 1, '{"name":"未知画像"}', '["name"]', "[7]", "manual", _T + 110),
    ),
)

_EXTERNAL_API_KEYS = LegacyTable(
    name="external_api_keys",
    columns=(
        "id",
        "name",
        "key_prefix",
        "key_hash",
        "scopes",
        "allowed_personas",
        "allowed_scopes",
        "rate_limit_per_min",
        "write_limit_per_min",
        "created_at",
        "last_used_at",
        "revoked_at",
    ),
    rows=(
        (
            1,
            "legacy-reader",
            "lm_lg_",
            "sha256-legacy-reader-hash-0001",
            '["read"]',
            '["persona-suqingmu"]',
            '["user:suqingmu"]',
            60,
            20,
            _T,
            _T + 50,
            None,
        ),
        (
            2,
            "legacy-writer-revoked",
            "lm_lw_",
            "sha256-legacy-writer-hash-0002",
            '["read","write"]',
            None,
            None,
            30,
            10,
            _T + 10,
            _T + 60,
            _T + 90,
        ),
    ),
)

_EXTERNAL_API_IDEMPOTENCY = LegacyTable(
    name="external_api_idempotency",
    columns=("idempotency_key", "memory_id", "created_at"),
    rows=(
        ("legacy-key-0001", 1, _T + 70),
        ("legacy-key-0002", 2, _T + 80),
    ),
)

_ATOM_STORE_FTS_STATE = LegacyTable(
    name="atom_store_fts_state",
    columns=("key", "value"),
    rows=(
        ("memory_atoms_fts_state_version", "1"),
        ("last_rebuild_at", "1700000100.0"),
    ),
)

#: The relational legacy dataset (runtime tables only; documents come from
#: DEFAULT_DATASET so the M1 documents fixture stays the single source).
LEGACY_RUNTIME_DATASET = LegacyRuntimeDataset(
    tables=(
        _GRAPH_NODES,
        _GRAPH_EDGES,
        _GRAPH_ENTRIES,
        _GRAPH_ENTRY_NODES,
        _MEMORY_ATOMS,
        _SESSIONS,
        _MESSAGES,
        _MEMORY_SOURCES,
        _MEMORY_PROFILES,
        _MEMORY_PROFILE_HISTORY,
        _EXTERNAL_API_KEYS,
        _EXTERNAL_API_IDEMPOTENCY,
        _ATOM_STORE_FTS_STATE,
    ),
    dangling=dict(EXPECTED_DANGLING),
    notes=(
        "graph_edges row 5: source_node_id 999 does not exist",
        "graph_edges row 6: target_node_id 998 does not exist",
        "graph_entries row 5: edge_id 777 does not exist",
        "graph_entry_nodes row (88, 2): entry 88 does not exist",
        "graph_entry_nodes row (1, 77): node 77 does not exist",
        "memory_atoms rows 6 and 7: parent_memory_id 9001 / 9002 do not exist",
        "messages rows 6 and 7: session_id sess-missing-1 / sess-missing-2 do not exist",
        "memory_profile_history row 3: profile_id 404 does not exist",
        "every memory_atoms row is status=active so the FTS row count equals the base table count under any status policy",
    ),
)


def build_legacy_full_db(
    path: str | Path,
    dataset: LegacyRuntimeDataset = LEGACY_RUNTIME_DATASET,
) -> LegacyRuntimeDataset:
    """Create a legacy plugin DB with documents + every portable runtime table.

    The documents table keeps the M1 staging shape (13 rows, ids 1..13) so
    the atoms' parent_memory_id references resolve against real documents.
    The two FTS tables are created EMPTY: they are rebuilt from their base
    table after the migration, never imported.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(LEGACY_DOCUMENTS_DDL)
        for row in DEFAULT_DATASET.rows:
            conn.execute(
                "INSERT INTO documents (doc_id, text, created_at, updated_at, metadata) VALUES (?, ?, ?, ?, ?)",
                (row.doc_id, row.text, row.created_at, row.updated_at, row.metadata),
            )
        for table in dataset.tables:
            conn.execute(LEGACY_RUNTIME_DDL[table.name])
            columns = ", ".join(f'"{name}"' for name in table.columns)
            placeholders = ", ".join("?" * len(table.columns))
            conn.executemany(
                f'INSERT INTO "{table.name}" ({columns}) VALUES ({placeholders})',
                table.rows,
            )
        for fts_table in LEGACY_FTS_TABLE_ORDER:
            conn.execute(LEGACY_RUNTIME_DDL[fts_table])
        conn.commit()
    finally:
        conn.close()
    return dataset


def read_legacy_rows(
    path: str | Path, table: str
) -> tuple[tuple[str, ...], tuple[tuple, ...]]:
    """Read one table from a legacy DB read-only -> (columns, rows)."""
    conn = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        columns = tuple(
            str(row[1])
            for row in conn.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
            if int(row[6]) == 0
        )
        if not columns:
            raise KeyError(f"legacy database has no table {table!r}")
        selected = ", ".join(f'"{name}"' for name in columns)
        rows = tuple(
            tuple(row)
            for row in conn.execute(f'SELECT {selected} FROM "{table}"').fetchall()
        )
        return columns, rows
    finally:
        conn.close()


def _readonly_uri(path: str | Path) -> str:
    from urllib.parse import quote

    return "file:" + quote(Path(path).resolve().as_posix()) + "?mode=ro"
