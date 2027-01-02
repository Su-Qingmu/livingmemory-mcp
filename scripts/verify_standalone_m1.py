#!/usr/bin/env python3
"""Lead-architect end-to-end verification for the M1 batch 1 (standalone service).

This script is the *integration* proof that the three W1 deliverables work
together against a REAL SQLite store (not the fake stores used by the unit
tests):

1. Legacy -> standalone migration (read-only source, real DocumentStore).
2. Real DocumentStore: initialize / migrate / upsert / FTS rebuild / FTS search.
3. Real FAISS VectorIndex on top of the real store (generation + rebuild).
4. BM25-only degradation (no embedding provider).

Usage (PowerShell):
    $env:HTTP_PROXY=''; $env:HTTPS_PROXY=''; $env:NO_PROXY='*'
    & '<venv>\\Scripts\\python.exe' scripts\verify_standalone_m1.py

Exit code 0 = all checks passed.  Each check prints [PASS]/[FAIL].
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

RESULTS: list[tuple[bool, str, str]] = []


def check(ok: bool, name: str, detail: str = "") -> bool:
    RESULTS.append((bool(ok), name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
    return bool(ok)


def build_legacy_db(path: Path, rows: list[dict]) -> None:
    """Create a legacy-shaped plugin database (documents table with metadata JSON)."""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id TEXT NOT NULL UNIQUE,
            text TEXT NOT NULL,
            metadata TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    for row in rows:
        conn.execute(
            "INSERT INTO documents (doc_id, text, metadata, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                row["doc_id"],
                row["text"],
                json.dumps(row["metadata"], ensure_ascii=False),
                row["created_at"],
                row["updated_at"],
            ),
        )
    conn.commit()
    conn.close()


def part1_migration(tmp: Path) -> None:
    """Legacy DB -> standalone DB through the real DocumentStore factory.

    Synchronous on purpose: the migration CLI owns its own event loop via
    asyncio.run(), so it must not be called from inside a running loop.
    """
    from livingmemory.migrations.cli import main as migrate_main

    legacy = tmp / "legacy.db"
    target = tmp / "standalone.db"
    build_legacy_db(
        legacy,
        [
            {
                "doc_id": "doc-1",
                "text": "用户喜欢喝美式咖啡",
                "created_at": 1700000000.0,
                "updated_at": 1700000100.0,
                "metadata": {"importance": 0.8, "status": "active", "session_id": "s1"},
            },
            {
                "doc_id": "doc-2",
                "text": "用户在南通理工学院读书",
                "created_at": 1700000200.0,
                "updated_at": 1700000300.0,
                "metadata": {"importance": 0.4, "status": "active"},
            },
            {
                "doc_id": "doc-3",
                "text": "旧版本记忆，已被取代",
                "created_at": 1700000400.0,
                "updated_at": 1700000500.0,
                "metadata": {
                    "importance": 0.3,
                    "status": "superseded",
                    "superseded_by": 1,
                    "superseded_at": 1700000600.0,
                },
            },
        ],
    )
    before = legacy.read_bytes()

    report_path = tmp / "report.json"
    code = migrate_main(
        [
            "--source",
            str(legacy),
            "--target",
            str(target),
            "--report",
            str(report_path),
        ]
    )
    check(code == 0, "migration exit code is 0", f"exit={code}")
    check(
        legacy.read_bytes() == before,
        "legacy source database is byte-identical after migration",
    )

    report = json.loads(report_path.read_text(encoding="utf-8"))
    check(
        int(report.get("migrated", 0)) == 3,
        "migration imported 3 documents",
        f"migrated={report.get('migrated')} failed={report.get('failed')}",
    )

    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    rows = {r["doc_id"]: r for r in conn.execute("SELECT * FROM documents")}
    check(len(rows) == 3, "target documents table has 3 rows", f"rows={len(rows)}")
    r1 = rows.get("doc-1")
    check(
        r1 is not None and abs(float(r1["importance"]) - 0.8) < 1e-6,
        "metadata.importance promoted to physical column",
        f"importance={None if r1 is None else r1['importance']}",
    )
    check(
        r1 is not None and r1["session_id"] == "s1",
        "metadata.session_id promoted to physical column",
        f"session_id={None if r1 is None else r1['session_id']}",
    )
    check(
        r1 is not None and abs(float(r1["tx_from"]) - 1700000000.0) < 1e-6,
        "tx_from inferred from legacy created_at",
        f"tx_from={None if r1 is None else r1['tx_from']}",
    )
    r3 = rows.get("doc-3")
    check(
        r3 is not None
        and r3["tx_to"] is not None
        and abs(float(r3["tx_to"]) - 1700000600.0) < 1e-6,
        "tx_to inferred from legacy superseded_at",
        f"tx_to={None if r3 is None else r3['tx_to']}",
    )
    check(
        r3 is not None and r3["superseded_by"] is not None,
        "supersede chain remapped to new row id",
        f"superseded_by={None if r3 is None else r3['superseded_by']}",
    )
    fts = conn.execute("SELECT count(*) FROM livingmemory_memories_fts").fetchone()[0]
    check(int(fts) == 3, "FTS index rebuilt for migrated rows", f"fts_rows={fts}")
    conn.close()


async def part2_store(tmp: Path) -> None:
    """Real DocumentStore: lifecycle, transaction semantics, FTS rebuild."""
    from livingmemory.storage import create_document_store

    db = tmp / "store.db"
    store = create_document_store(str(db))
    try:
        await _part2_body(store)
    finally:
        await store.close()


async def _part2_body(store) -> None:
    from livingmemory.ports.types import MemoryDoc

    await store.initialize()
    report = await store.migrate()
    check(
        report is not None,
        "migrate() returned a schema report",
        f"to_version={getattr(report, 'to_version', None)}",
    )

    doc = MemoryDoc(
        doc_id="live-1",
        text="独立服务写入的记忆：南通理工学院",
        created_at=1700001000.0,
        updated_at=1700001000.0,
        space_id="shared:1",
        importance=0.7,
    )
    mid = await store.upsert(doc)
    check(isinstance(mid, int) and mid > 0, "upsert returned a row id", f"id={mid}")

    got = await store.get(mid)
    check(
        got is not None and got.doc_id == "live-1", "get() returns the written document"
    )

    hits = await store.search_fts("南通", limit=5)
    check(len(hits) >= 1, "search_fts finds the CJK-bigram token", f"hits={len(hits)}")

    resumed = await store.rebuild_fts(batch_size=2)
    check(
        resumed.completed and resumed.total >= 1,
        "rebuild_fts completes over the documents table",
        f"total={resumed.total} indexed={resumed.indexed} (resume=True skips rows already indexed)",
    )
    rebuilt = await store.rebuild_fts(batch_size=2, resume=False)
    check(
        rebuilt.indexed >= 1,
        "rebuild_fts(resume=False) rebuilds every row",
        f"indexed={rebuilt.indexed}",
    )
    hits2 = await store.search_fts("南通", limit=5)
    check(len(hits2) >= 1, "search_fts still works after rebuild", f"hits={len(hits2)}")

    # transaction semantics: the forced error must roll back and re-raise
    raised = None
    try:
        async with store.transaction() as tx:
            await store.upsert(
                MemoryDoc(
                    doc_id="rolled-back",
                    text="这条应当被回滚",
                    created_at=1700002000.0,
                    updated_at=1700002000.0,
                ),
                tx=tx,
            )
            raise RuntimeError("forced rollback")
    except RuntimeError as exc:
        raised = exc
    check(
        raised is not None,
        "transaction re-raises the original error",
        f"error={raised!r}",
    )

    after = await store.get_by_doc_id("rolled-back")
    check(after is None, "transaction rollback discards the row")

    health = await store.health()
    check(
        bool(health.ok),
        "health() reports ok",
        f"journal={health.journal_mode} schema={health.schema_version}",
    )


async def part3_vector(tmp: Path) -> None:
    """Real FAISS VectorIndex on the real store + BM25-only degradation."""
    from livingmemory.storage import create_document_store

    db = tmp / "vector.db"
    store = create_document_store(str(db))
    try:
        await _part3_body(tmp, store)
    finally:
        await store.close()


async def _part3_body(tmp: Path, store) -> None:
    from livingmemory.storage import create_document_store
    from livingmemory.vector import FaissVectorIndex, HashingEmbedder

    await store.initialize()
    await store.migrate()

    index = FaissVectorIndex(
        str(tmp / "vectors"),
        store,
        provider=HashingEmbedder(dim=32),
    )
    await index.initialize()
    check(
        index.enabled,
        "vector index enabled with a provider",
        f"dimension={index.dimension}",
    )

    report = await index.rebuild(
        [(1, "第一段记忆文本"), (2, "第二段记忆文本")], batch_size=1
    )
    check(
        report.completed and report.processed == 2,
        "rebuild processed both documents",
        f"processed={report.processed}",
    )

    meta = await index.metadata()
    check(
        meta is not None and meta.generation >= 1 and meta.dimension == 32,
        "generation metadata exposes model/dimension/generation",
        f"generation={None if meta is None else meta.generation}",
    )

    hits = await index.search_by_text("记忆文本", k=2)
    check(len(hits) >= 1, "search_by_text returns hits", f"hits={len(hits)}")

    stats = await index.stats()
    check(stats.count >= 2, "vector stats report indexed count", f"count={stats.count}")
    await index.close()

    # BM25-only: no provider
    db2 = tmp / "vector_noprovider.db"
    store2 = create_document_store(str(db2))
    try:
        await store2.initialize()
        await store2.migrate()
        index2 = FaissVectorIndex(str(tmp / "vectors_np"), store2)
        await index2.initialize()
        check(not index2.enabled, "vector disabled without provider (BM25-only mode)")
        added = await index2.add_texts([1], ["文本"])
        check(added == 0, "add_texts returns 0 in BM25-only mode")
        await index2.close()
    finally:
        await store2.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lm-m1-verify-"))
    try:
        print("=== part 1: legacy migration (read-only source, real store) ===")
        part1_migration(tmp)
        print("=== part 2: real DocumentStore (transaction + FTS) ===")
        asyncio.run(part2_store(tmp))
        print("=== part 3: real FAISS index + BM25-only degradation ===")
        asyncio.run(part3_vector(tmp))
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
