"""Migration CLI: argument parsing, orchestration, structured reporting (M1-W1).

Modes
-----
* --dry-run          : plan only. Zero writes; the target file is never created
                       or touched. Reports what would be imported, unmapped
                       metadata key statistics, an estimated duration and the
                       validation plan.
* default            : legacy (ro) -> DocumentStore port -> new database,
                       then optional --validate reconciliation.
* --staging <path>   : first snapshot the legacy documents table to JSONL
                       (lossless), then import from that snapshot.

Exit codes: 0 = success, 1 = completed with failures / failed validation,
2 = fatal pre-condition error (bad source schema, missing store factory...).

Target writes MUST go through the frozen DocumentStore port. The store is
created by livingmemory.storage.create_document_store (W1-core); when that
factory is not present yet the CLI can accept an injected/dotted-path factory
(tests and ops fallback), otherwise it exits 2 with an explicit error.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import sys
import time
from collections import Counter
from collections.abc import Callable
from typing import Any, TextIO

from livingmemory.ports.document_store import PORTABLE_FTS_TABLES

from .documents_importer import DocumentsImporter, RowError, convert_row
from .legacy_reader import LegacyDatabaseReader, LegacySchemaError, file_sha256
from .runtime_importer import RuntimeTableImporter, supports_runtime_migration
from .staging import export_staging, iter_staging
from .verify import reconcile

SCHEMA_VERSION = "1"
TOOL_NAME = "lm-migrate-legacy-w1"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="migrate_legacy_db",
        description="Migrate the legacy AstrBot plugin database (read-only) into the standalone storage.",
    )
    p.add_argument(
        "--source",
        required=True,
        help="path to the legacy SQLite database (opened read-only)",
    )
    p.add_argument(
        "--target",
        help="path to the new standalone database (required unless --dry-run)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="plan only; zero writes, target file never created",
    )
    p.add_argument(
        "--validate",
        action="store_true",
        help="run reconciliation after import and fail on mismatch",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="skip rows already present in the target (idempotent by doc_id)",
    )
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument(
        "--sample-size",
        type=int,
        default=25,
        help="rows compared field-by-field during --validate",
    )
    p.add_argument(
        "--staging", help="optional JSONL staging path (export then import from it)"
    )
    p.add_argument("--report", help="write the JSON migration report to this path")
    p.add_argument(
        "--failures",
        help="write per-row failures as JSONL to this path "
        "(default: <report>.failures.jsonl or <stdout-only>)",
    )
    p.add_argument(
        "--store-factory",
        help="dotted path to a DocumentStore factory (default: livingmemory.storage.create_document_store)",
    )
    p.add_argument("--quiet", action="store_true")
    return p


def _resolve_store_factory(
    explicit: str | None, injected: Callable[..., Any] | None
) -> Callable[..., Any]:
    if injected is not None:
        return injected
    if explicit:
        module_name, _, attr = explicit.rpartition(".")
        if not module_name:
            raise ImportError(
                "store factory must be a dotted path like pkg.module.factory"
            )
        return getattr(importlib.import_module(module_name), attr)
    from livingmemory.storage import create_document_store  # provided by W1-core

    return create_document_store


def _print_human(report: dict[str, Any], stream: TextIO) -> None:
    mode = (
        "dry-run"
        if report.get("dry_run")
        else ("staging+import" if report.get("staging") else "import")
    )
    print(f"== {TOOL_NAME} ({mode}) ==", file=stream)
    print(
        "source            : {} (sha256 {})".format(
            report.get("source"), report.get("source_sha256", "-")[:12]
        ),
        file=stream,
    )
    print("documents rows    : {}".format(report.get("source_rows")), file=stream)
    if report.get("dry_run"):
        print("would migrate     : {}".format(report.get("would_migrate")), file=stream)
        print(
            "estimated         : {} ms".format(report.get("estimated_duration_ms")),
            file=stream,
        )
        print(
            "validation plan   : {}".format(
                "; ".join(report.get("validation_plan", []))
            ),
            file=stream,
        )
    else:
        print("target            : {}".format(report.get("target")), file=stream)
        print(
            "migrated/skipped/failed: {} / {} / {}".format(
                report.get("migrated"), report.get("skipped"), report.get("failed")
            ),
            file=stream,
        )
        print(
            "tx_from/tx_to/valid inferred: {} / {} / {}".format(
                report.get("tx_from_inferred"),
                report.get("tx_to_inferred"),
                report.get("valid_inferred"),
            ),
            file=stream,
        )
        print(
            "checksum match    : {}".format(report.get("checksum_match")), file=stream
        )
    print(
        "unmapped metadata : {}".format(
            json.dumps(report.get("unmapped_metadata_keys", {}), ensure_ascii=False)
        ),
        file=stream,
    )
    not_migrated = report.get("tables_not_migrated", [])
    if not_migrated:
        print("not migrated (pending architect decision):", file=stream)
        for t in not_migrated:
            print(
                "  - {}: rows={} cols={}".format(
                    t["name"], t.get("row_count"), len(t.get("columns", []))
                ),
                file=stream,
            )
    runtime = report.get("runtime_tables") or {}
    print("runtime tables    : {}".format(runtime.get("status", "-")), file=stream)
    for item in runtime.get("tables", []):
        print(
            "  - {}: src={} imported={} skipped={} failed={} target={} checksum={}".format(
                item.get("table"),
                item.get("source_rows"),
                item.get("imported"),
                item.get("skipped"),
                item.get("failed"),
                item.get("target_rows"),
                item.get("target_matches_expected"),
            ),
            file=stream,
        )
    relations = report.get("relationship_integrity") or {}
    precheck = relations.get("precheck") or []
    postcheck = relations.get("postcheck") or []
    print(
        "dangling refs     : precheck={} postcheck={}".format(
            sum(int(r.get("dangling", 0)) for r in precheck),
            sum(int(r.get("dangling", 0)) for r in postcheck),
        ),
        file=stream,
    )
    for note in report.get("scope_notes", []):
        print(f"scope note        : {note}", file=stream)
    print("duration_ms       : {}".format(report.get("duration_ms")), file=stream)
    print(
        "status            : {} (exit {})".format(
            report.get("status"), report.get("exit_code")
        ),
        file=stream,
    )


def _write_failures(path: str | None, records: list[dict[str, Any]]) -> None:
    if not path or not records:
        return
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _scan_plan(reader: LegacyDatabaseReader) -> dict[str, Any]:
    """Full read-only scan used by --dry-run (and reused for real-run stats)."""
    unmapped: Counter = Counter()
    promoted: Counter = Counter()
    would_fail = 0
    n = 0
    t0 = time.perf_counter()
    for row in reader.iterate_documents(batch_size=1000):
        n += 1
        try:
            res = convert_row(row)
        except ValueError:
            would_fail += 1
            continue
        unmapped.update(res.unmapped_keys)
        d = res.doc
        if d.importance != 0.5 and "importance" not in res.unmapped_keys:
            promoted["importance"] += 1
        if d.status != "active":
            promoted["status"] += 1
        if d.session_id is not None:
            promoted["session_id"] += 1
        if d.persona_id is not None:
            promoted["persona_id"] += 1
        if d.access_count != 0:
            promoted["access_count"] += 1
        if d.last_access_time is not None:
            promoted["last_access_time"] += 1
        if d.superseded_by is not None:
            promoted["superseded_by"] += 1
        if d.superseded_at is not None:
            promoted["superseded_at"] += 1
        if d.confidence is not None:
            promoted["confidence"] += 1
    elapsed = time.perf_counter() - t0
    per_row = elapsed / max(1, n)
    return {
        "rows": n,
        "would_fail": would_fail,
        "unmapped": dict(unmapped),
        "promoted": dict(promoted),
        "convert_seconds": elapsed,
        "per_row_seconds": per_row,
    }


VALIDATION_PLAN = [
    "documents row count equality (converted source vs target)",
    "aggregate sha256 over sorted (doc_id, text) pairs",
    "sampled field diff of 12 fields on a random subset",
    "supersede chain integrity: every superseded_by resolves inside the target",
    "unmapped metadata key counts compared against importer stats",
]


def _tables_not_migrated(reader: LegacyDatabaseReader) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in reader.reported_tables_info():
        if t.name in PORTABLE_FTS_TABLES:
            status = (
                "rebuilt in the target from its base table (not copied) - "
                "the source FTS content is not migrated verbatim"
            )
        else:
            status = (
                "structure-checked, rows counted, read-only export planned "
                "- NOT migrated in M1 batch 1 (pending architect decision)"
            )
        out.append(
            {
                "name": t.name,
                "exists": t.exists,
                "columns": list(t.columns),
                "row_count": t.row_count,
                "status": status if t.exists else "absent in source",
                "migrated": False,
            }
        )
    return out


def main(
    argv: list[str] | None = None,
    *,
    store_factory: Callable[..., Any] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    out = stdout if stdout is not None else sys.stdout

    report: dict[str, Any] = {
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "dry_run": args.dry_run,
        "source": args.source,
        "target": None if args.dry_run else args.target,
        "source_rows": 0,
        "migrated": 0,
        "skipped": 0,
        "failed": 0,
        "unmapped_metadata_keys": {},
        "promoted_keys": {},
        "tx_from_inferred": 0,
        "tx_to_inferred": 0,
        "valid_inferred": 0,
        "checksum_match": None,
        "duration_ms": 0.0,
        "tables_not_migrated": [],
        "runtime_tables": {},
        "relationship_integrity": {},
        "fts_rebuild": {},
        "failed_total": 0,
        "scope_notes": [
            "external_api_keys rows are migrated verbatim; the tokens/grants "
            "identity model rework belongs to M2 (identity) and was NOT done",
            "db_version and migration_status are NOT migrated: the standalone "
            "store keeps its own lm_schema_version ledger",
        ],
        "status": "error",
    }
    started = time.perf_counter()
    reader: LegacyDatabaseReader | None = None
    store: Any = None
    exit_code = 2
    try:
        reader = LegacyDatabaseReader(args.source)
        if reader.documents_columns() is None:
            raise LegacySchemaError(
                "source database has no documents table; nothing this tool can migrate"
            )
        report["source_sha256"] = file_sha256(args.source)
        report["source_read_only_pragma"] = reader.assert_query_only()
        report["tables_not_migrated"] = _tables_not_migrated(reader)

        if args.dry_run:
            plan = _scan_plan(reader)
            report["source_rows"] = plan["rows"]
            report["would_migrate"] = plan["rows"] - plan["would_fail"]
            report["would_fail"] = plan["would_fail"]
            report["unmapped_metadata_keys"] = plan["unmapped"]
            report["promoted_keys"] = plan["promoted"]
            # estimate: convert cost measured; import (port writes + checksums) ~3x
            report["estimated_duration_ms"] = round(plan["convert_seconds"] * 4000.0, 1)
            report["estimated_duration_method"] = (
                "measured read/convert rate x4 import overhead"
            )
            report["validation_plan"] = VALIDATION_PLAN
            runtime_plan = asyncio.run(_plan_runtime_tables(reader))
            report["runtime_tables"] = runtime_plan
            report["relationship_integrity"] = {
                "precheck": runtime_plan.get("relations", []),
            }
            report["status"] = "dry-run-ok"
            exit_code = 0
        else:
            if not args.target:
                raise ValueError("--target is required unless --dry-run")
            factory = _resolve_store_factory(args.store_factory, store_factory)
            store = factory(args.target)
            asyncio.run(_run_import(args, reader, store, report))

            if args.validate:

                async def _verify() -> dict[str, Any]:
                    return await reconcile(reader, store, sample_size=args.sample_size)

                vres = asyncio.run(_verify())
                report["verification"] = vres.as_dict()
                report["checksum_match"] = vres.checksum_match
                report["source_rows"] = max(report["source_rows"], vres.source_rows)

            report["failed_total"] = int(report["failed"]) + int(
                report["runtime_tables"].get("failed", 0)
                if isinstance(report["runtime_tables"], dict)
                else 0
            )
            if report["failed_total"] == 0 and report["status"] == "ok":
                if args.validate and (
                    report["checksum_match"] is not True
                    or report["verification"]["chain_broken"] > 0
                    or not _runtime_checksums_ok(report)
                ):
                    report["status"] = "validation-failed"
                    exit_code = 1
                else:
                    report["status"] = "ok"
                    exit_code = 0
            else:
                report["status"] = "completed-with-failures"
                exit_code = 1
    except Exception as exc:  # fatal pre-condition / runtime error
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["status"] = "error"
        exit_code = 2
    finally:
        report["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        if store is not None:
            try:
                asyncio.run(_safe_close(store))
            except Exception:
                pass
        if reader is not None:
            reader.close()

    report["exit_code"] = exit_code
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        report["report_path"] = args.report
    if not args.quiet:
        _print_human(report, out)
    return exit_code


async def _safe_close(store: Any) -> None:
    await store.close()


async def _plan_runtime_tables(reader: LegacyDatabaseReader) -> dict[str, Any]:
    """Read-only plan of the M1.5 runtime tables (used by --dry-run)."""
    importer = RuntimeTableImporter(None, reader)  # type: ignore[arg-type]
    return await importer.plan()


async def _run_runtime_import(
    args: argparse.Namespace,
    reader: LegacyDatabaseReader,
    store: Any,
    report: dict[str, Any],
    *,
    document_id_map: dict[int, int],
) -> list[Any]:
    """Migrate the ported runtime tables through the frozen port methods.

    The tool itself never writes those tables: the writes go through
    DocumentStore.import_legacy_rows / rebuild_fts_table, whose SQL lives
    in livingmemory/storage/**.
    """
    if not supports_runtime_migration(store):
        report["runtime_tables"] = {
            "status": "skipped",
            "reason": (
                "the target store does not implement the frozen M1.5 port "
                "methods (import_legacy_rows / rebuild_fts_table); the runtime "
                "tables were not migrated"
            ),
            "tables": [],
        }
        return []
    importer = RuntimeTableImporter(
        store, reader, batch_size=args.batch_size, resume=args.resume
    )
    result = await importer.run(document_id_map=document_id_map)
    report["runtime_tables"] = result.as_dict()
    report["relationship_integrity"] = {
        "precheck": result.relations_precheck,
        "postcheck": result.relations_postcheck,
        "dangling_counts": {
            pre["name"]: {
                "precheck": int(pre.get("dangling", 0)),
                "postcheck": int(
                    next(
                        (
                            item.get("dangling", 0)
                            for item in result.relations_postcheck
                            if item.get("name") == pre["name"]
                        ),
                        0,
                    )
                ),
            }
            for pre in result.relations_precheck
        },
    }
    report["fts_rebuild"] = result.fts
    migrated = {
        item.table for item in result.tables if item.status != "absent-in-source"
    }
    _mark_migrated_tables(report, migrated)
    return [error for item in result.tables for error in item.errors]


def _mark_migrated_tables(report: dict[str, Any], migrated: set[str]) -> None:
    """Drop the migrated tables from the "not migrated" list."""
    remaining = [
        item
        for item in report.get("tables_not_migrated", [])
        if item.get("name") not in migrated
    ]
    report["tables_not_migrated"] = remaining


def _runtime_checksums_ok(report: dict[str, Any]) -> bool:
    """Every migrated runtime table must match its expected checksum."""
    runtime = report.get("runtime_tables")
    if not isinstance(runtime, dict):
        return True
    for item in runtime.get("tables", []):
        if item.get("status") == "absent-in-source":
            continue
        if not item.get("target_matches_expected", False):
            return False
    return True


async def _run_import(
    args: argparse.Namespace,
    reader: LegacyDatabaseReader,
    store: Any,
    report: dict[str, Any],
) -> None:
    await store.initialize()
    await store.migrate()

    failures_path = args.failures or (
        args.report + ".failures.jsonl" if args.report else None
    )

    if args.staging:
        manifest = export_staging(
            reader, args.staging, batch_size=max(args.batch_size, 1)
        )
        report["staging"] = {
            "path": str(args.staging),
            "rows": manifest.rows,
            "staging_sha256": manifest.staging_sha256,
            "source_sha256": manifest.source_sha256,
        }
        rows = iter_staging(args.staging)
    else:
        rows = reader.iterate_documents(batch_size=max(args.batch_size, 1))

    def on_error(err: RowError) -> None:
        report["failed"] += 0  # counted on stats; streaming hook reserved

    importer = DocumentsImporter(store, batch_size=args.batch_size)
    stats = await importer.run(
        rows, resume=args.resume, source_count=reader.count_documents()
    )

    report["source_rows"] = stats.source_rows
    report["migrated"] = stats.migrated
    report["skipped"] = stats.skipped
    report["failed"] = stats.failed
    report["synthesized_doc_ids"] = stats.synthesized_doc_ids
    report["unmapped_metadata_keys"] = dict(stats.unmapped_metadata_keys)
    report["promoted_keys"] = dict(stats.promoted_keys)
    report["tx_from_inferred"] = stats.tx_from_inferred
    report["tx_to_inferred"] = stats.tx_to_inferred
    report["valid_inferred"] = stats.valid_inferred
    report["supersede_chain"] = stats.as_dict()["supersede_chain"]
    report["failures_path"] = failures_path

    runtime_errors = await _run_runtime_import(
        args, reader, store, report, document_id_map=stats.id_map
    )

    failure_records = [
        {"legacy_id": e.legacy_id, "doc_id": e.doc_id, "reason": e.reason}
        for e in stats.errors
    ] + [
        {"table": e.table, "row_id": e.row_id, "reason": e.reason}
        for e in runtime_errors
    ]
    _write_failures(failures_path, failure_records)
    report["status"] = "ok"
