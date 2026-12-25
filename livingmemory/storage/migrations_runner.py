"""Versioned schema migrations on the lm_schema_version ledger.

Contract (M1 freeze):
* sequential, idempotent migrations; each version is applied at most once;
* the sha256 checksum of every applied migration source is recorded and
  re-verified on every start (mismatch -> DataIntegrityError);
* each application runs inside a single immediate transaction, so a failure
  never leaves a half-applied migration;
* before any upgrade of an existing database a timestamped standalone backup
  file is created;
* the migration tool never writes to a database it was not pointed at - the
  legacy plugin source database stays read-only elsewhere.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

from livingmemory.ports.errors import DataIntegrityError
from livingmemory.ports.types import SchemaMigrationReport

from .connection import backup_sqlite_file
from .logging import logger
from .schema import CORE_SCHEMA_STATEMENTS, RUNTIME_SCHEMA_STATEMENTS


def _join(statements: tuple[str, ...]) -> str:
    """Join statements into one checksummed source with explicit separators."""
    return ";\n".join(statement.strip() for statement in statements) + ";"


# Migration v1: frozen core schema + upstream tables ported unchanged.
MIGRATION_V1_NOTE = "standalone core schema v1 (M1 freeze) + ported upstream tables"
MIGRATION_V1_SQL = _join(CORE_SCHEMA_STATEMENTS + tuple(RUNTIME_SCHEMA_STATEMENTS))


@dataclass(frozen=True, slots=True)
class _Migration:
    version: int
    sql: str  # joined source, the sha256-checksummed identity of the migration
    statements: tuple[str, ...]  # applied one by one inside the same transaction
    note: str


MIGRATIONS: tuple[_Migration, ...] = (
    _Migration(
        version=1,
        sql=MIGRATION_V1_SQL,
        statements=tuple(
            statement.strip()
            for statement in CORE_SCHEMA_STATEMENTS + tuple(RUNTIME_SCHEMA_STATEMENTS)
        ),
        note=MIGRATION_V1_NOTE,
    ),
)

NEWEST_SCHEMA_VERSION = max(item.version for item in MIGRATIONS)


def checksum_of(sql: str) -> str:
    """sha256 hex of a migration source (contract column lm_schema_version.checksum)."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MigrationTarget:
    db_path: str
    busy_timeout_ms: int = 10000


async def current_schema_version(db: aiosqlite.Connection) -> int:
    """Read the highest applied version from the ledger (0 when empty/missing)."""
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='lm_schema_version'"
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return 0
    cursor = await db.execute("SELECT COALESCE(MAX(version), 0) FROM lm_schema_version")
    version_row = await cursor.fetchone()
    await cursor.close()
    return (
        int(version_row[0])
        if version_row is not None and version_row[0] is not None
        else 0
    )


async def _verify_applied_checksums(db: aiosqlite.Connection) -> bool:
    """Re-verify stored checksums of all known migrations; return overall ok.

    A database without the ledger table yet (fresh file) has nothing to
    verify, so the check passes vacuously.
    """
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='lm_schema_version'"
    )
    ledger_row = await cursor.fetchone()
    await cursor.close()
    if ledger_row is None:
        return True
    cursor = await db.execute("SELECT version, checksum FROM lm_schema_version")
    rows = await cursor.fetchall()
    await cursor.close()
    ledger = {int(version): str(checksum_1) for version, checksum_1 in rows}
    ok = True
    for item in MIGRATIONS:
        stored = ledger.get(item.version)
        if stored is None:
            continue
        if stored != checksum_of(item.sql):
            logger.error(
                f"lm_schema_version checksum mismatch for migration {item.version}: "
                f"stored {stored!r} != expected"
            )
            ok = False
    return ok


def make_upgrade_backup(db_path: str) -> Path:
    """Create a timestamped standalone backup next to the database file."""
    stem = Path(db_path).name or "livingmemory.db"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = Path(db_path).parent / f"{stem}.backup-{stamp}"
    backup_sqlite_file(Path(db_path), dest)
    return dest


async def apply_migrations(
    db_path: str,
    *,
    busy_timeout_ms: int = 10000,
    make_backup: bool = True,
) -> SchemaMigrationReport:
    """Apply pending lm_schema_version migrations and return the report.

    Safe to run on every start.  Raises DataIntegrityError when the ledger
    records an unknown newer version or a checksum mismatch; those conditions
    are never "fixed" in place.
    """
    started = time.monotonic()
    from_version = 0
    path = Path(db_path)

    db = await aiosqlite.connect(str(path))
    try:
        await db.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        from_version = await current_schema_version(db)
        if from_version > NEWEST_SCHEMA_VERSION:
            raise DataIntegrityError(
                f"database schema version {from_version} is newer than the known"
                f" maximum {NEWEST_SCHEMA_VERSION}; refusing to touch the database"
            )
        checksum_ok = await _verify_applied_checksums(db)
        if not checksum_ok:
            raise DataIntegrityError(
                "lm_schema_version checksum mismatch; the database was modified"
                " by an unknown schema source"
            )
    finally:
        await db.close()

    pending = tuple(item for item in MIGRATIONS if item.version > from_version)
    if pending and make_backup and path.exists() and from_version >= 1:
        # Upgrading an existing database: snapshot it first.
        backup_path = await _backup_async(path)
        logger.info(f"Schema upgrade backup written to {backup_path}")

    applied_versions: list[int] = []
    db = await aiosqlite.connect(str(path))
    to_version = from_version
    try:
        await db.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        for item in pending:
            try:
                await db.execute("BEGIN IMMEDIATE")
                for statement in item.statements:
                    await db.execute(statement)
                await db.execute(
                    "INSERT INTO lm_schema_version (version, applied_at, checksum, note)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        item.version,
                        time.time(),
                        checksum_of(item.sql),
                        item.note,
                    ),
                )
                await db.commit()
            except sqlite3.Error:
                # A failure inside the transaction leaves the database at the
                # previous version; roll back and surface the error untouched.
                try:
                    await db.rollback()
                except sqlite3.Error:
                    pass
                raise
            applied_versions.append(item.version)
            to_version = item.version
            logger.info(f"Applied schema migration v{item.version}: {item.note}")
    finally:
        await db.close()

    duration_ms = (time.monotonic() - started) * 1000.0
    return SchemaMigrationReport(
        from_version=from_version,
        to_version=to_version,
        applied=tuple(applied_versions),
        checksum_ok=True,
        duration_ms=duration_ms,
        already_current=not applied_versions,
    )


async def _backup_async(path: Path) -> Path:
    return await asyncio.to_thread(make_upgrade_backup, str(path))


__all__ = [
    "MIGRATIONS",
    "MIGRATION_V1_SQL",
    "NEWEST_SCHEMA_VERSION",
    "checksum_of",
    "current_schema_version",
    "apply_migrations",
    "make_upgrade_backup",
]
