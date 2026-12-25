"""Optional staging layer: lossless JSONL export of the legacy documents table.

Staging sits between the read-only source and the port-based import:

    [legacy db (ro)] --export--> [staging JSONL + manifest] --import--> [new store]

Why staging exists
------------------
* a stable, inspectable copy of exactly what was read (safe to resume from);
* resume for very large databases without re-reading a live source file;
* the manifest records sha256 of both the source database file and the
  staging file, so a resumed run can prove it is replaying the same snapshot.

The export is lossless: raw TEXT timestamps and the raw metadata JSON string
are preserved verbatim; parsing stays with the importer.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .legacy_reader import LegacyDatabaseReader, LegacyDocumentRow, file_sha256

MANIFEST_SUFFIX = ".manifest.json"


@dataclass(frozen=True, slots=True)
class StagingManifest:
    schema: str
    table: str
    rows: int
    staging_sha256: str
    source_path: str
    source_sha256: str

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "table": self.table,
            "rows": self.rows,
            "staging_sha256": self.staging_sha256,
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
        }


def export_staging(
    reader: LegacyDatabaseReader,
    out_path: str | Path,
    *,
    batch_size: int = 1000,
) -> StagingManifest:
    """Export every legacy document row to a JSONL staging file (single pass)."""
    out = Path(out_path)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        for row in reader.iterate_documents(batch_size=batch_size):
            fh.write(
                json.dumps(
                    {
                        "legacy_id": row.id,
                        "doc_id": row.doc_id,
                        "text": row.text,
                        "metadata": row.metadata,
                        "created_at": row.created_at,
                        "updated_at": row.updated_at,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            rows_written += 1
    staging_sha = file_sha256(out)
    manifest = StagingManifest(
        schema="w1-staging-v1",
        table="documents",
        rows=rows_written,
        staging_sha256=staging_sha,
        source_path=str(reader.path),
        source_sha256=file_sha256(reader.path),
    )
    with open(out.with_name(out.name + MANIFEST_SUFFIX), "w", encoding="utf-8") as fh:
        json.dump(manifest.as_dict(), fh, ensure_ascii=False, indent=2)
    return manifest


def load_manifest(staging_path: str | Path) -> dict[str, object]:
    path = Path(staging_path)
    with open(path.with_name(path.name + MANIFEST_SUFFIX), encoding="utf-8") as fh:
        return dict(json.load(fh))


def iter_staging(staging_path: str | Path) -> Iterator[LegacyDocumentRow]:
    """Replay staging rows as LegacyDocumentRow objects."""
    with open(staging_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            yield LegacyDocumentRow(
                id=int(obj["legacy_id"]),
                doc_id=obj.get("doc_id"),
                text=obj.get("text"),
                metadata=obj.get("metadata"),
                created_at=obj.get("created_at"),
                updated_at=obj.get("updated_at"),
            )
