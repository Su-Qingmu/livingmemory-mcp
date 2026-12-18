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
        LegacyRow("doc-001", "用户喜欢在早晨用番茄工作法安排任务", _T + 10, _T + 10, '{"importance": 0.7, "status": "active"}'),
        LegacyRow("doc-002", "The deploy window is every Tuesday 09:00 UTC", _T + 20, _T + 20, '{"importance": 0.5, "status": "active"}'),
        LegacyRow("doc-003", "项目 LM-MCP 的评审会议定在周四下午", _T + 30, _T + 30, '{"importance": 0.6, "access_count": 3}'),
        # superseded chain: doc-004 replaced by doc-005
        LegacyRow("doc-004", "旧版接口地址是 api.example.com/v1", _T + 40, _T + 45, '{"importance": 0.4, "status": "superseded", "superseded_by": "doc-005", "superseded_at": %f}' % (_T + 45)),
        LegacyRow("doc-005", "新接口地址迁移到 api.example.com/v2", _T + 45, _T + 45, '{"importance": 0.8, "status": "active"}'),
        # dual-temporal: valid window recorded in metadata
        LegacyRow("doc-006", "租约合同有效期 2026-01-01 至 2026-12-31", _T + 50, _T + 50, '{"importance": 0.9, "valid_from": 1767225600.0, "valid_to": 1798761600.0}'),
        # dual-temporal open-ended
        LegacyRow("doc-007", "用户偏好浅色主题界面", _T + 60, _T + 60, '{"importance": 0.55, "valid_from": 1767225600.0}'),
        # unparseable metadata: export must survive, import must count it
        LegacyRow("doc-008", "这条记忆的元数据被截断了 {\"importance\": 0.4, BROKEN", _T + 70, _T + 70, '{"importance": 0.4, BROKEN'),
        # NULL metadata
        LegacyRow("doc-009", "没有元数据的旧记忆条目", _T + 80, _T + 80, None),
        # superseded with no superseded_at (tx time cannot be inferred)
        LegacyRow("doc-010", "过期的发布计划，无失效时间戳", _T + 90, _T + 90, '{"importance": 0.3, "status": "superseded"}'),
        # Chinese-English mixed content for recall parity
        LegacyRow("doc-011", "使用 faiss 建索引时注意维度一致", _T + 100, _T + 100, '{"importance": 0.6}'),
        LegacyRow("doc-012", "混合检索默认用 RRF k=60 融合", _T + 110, _T + 110, '{"importance": 0.6}'),
        # duplicate text of doc-002 (dedup semantics during migration)
        LegacyRow("doc-013", "The deploy window is every Tuesday 09:00 UTC", _T + 120, _T + 120, '{"importance": 0.5}'),
    ),
    sources=(

        (1, json.dumps({"source": "原始会话片段 A", "ts": _T + 10}, ensure_ascii=False)),
        (4, json.dumps({"source": "原始会话片段 B", "ts": _T + 40}, ensure_ascii=False)),
    ),
    notes=(

        "doc-008 metadata is intentionally unparseable JSON",
        "doc-010 superseded without superseded_at -> tx time uninferrable (ADR-019)",
        "doc-013 duplicates doc-002 text (dedup check)",
    ),
)


def build_legacy_db(path: str | Path, dataset: LegacyDataset = DEFAULT_DATASET) -> LegacyDataset:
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
            conn.execute("INSERT INTO memory_sources (memory_id, source) VALUES (?, ?)", (memory_id, source))
        conn.commit()
    finally:
        conn.close()
    return dataset


def export_staging_jsonl(path: str | Path, dataset: LegacyDataset = DEFAULT_DATASET) -> str:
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