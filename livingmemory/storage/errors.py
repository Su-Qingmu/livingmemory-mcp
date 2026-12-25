"""Translation of sqlite3 / aiosqlite exceptions to frozen PortError subclasses.

Mapping (per the M1 DocumentStore contract):
* unique doc_id collision / UNIQUE violations............... ConflictError
* CHECK / FOREIGN KEY failures............................. DataIntegrityError
* database locked/busy after busy_timeout, disk full,
  transient I/O failures................................... TransientError
* missing tables/columns, malformed database image,
  schema or checksum anomalies............................. DataIntegrityError

Messages keep only table/column/error-shape information, never memory text.
"""

from __future__ import annotations

import errno as _errno
import sqlite3

import aiosqlite

from livingmemory.ports.errors import ConflictError, DataIntegrityError, TransientError


def is_disk_full_error(exc: BaseException) -> bool:
    """Detect ENOSPC-style failures (upstream heuristic, unchanged)."""
    if isinstance(exc, OSError) and exc.errno == _errno.ENOSPC:
        return True
    msg = str(exc).lower()
    return "disk is full" in msg or "no space left on device" in msg


def translate_storage_error(exc: BaseException) -> Exception:
    """Map a sqlite3/aiosqlite exception to the matching PortError subclass.

    The original exception is returned (not raised) so callers can use
    "raise translate_storage_error(exc) from exc".
    """
    if isinstance(exc, (ConflictError, DataIntegrityError, TransientError)):
        return exc

    message = str(exc)
    lowered = message.lower()

    disk_full = is_disk_full_error(exc)
    locked = (
        "database is locked" in lowered
        or "database table is locked" in lowered
        or "busy" in lowered
    )

    if isinstance(exc, sqlite3.IntegrityError):
        if "unique constraint failed: documents.doc_id" in lowered:
            return ConflictError(
                "document doc_id already exists with different content"
            )
        if "unique constraint failed: vector_index_generations" in lowered:
            return ConflictError("vector generation uniqueness violated: " + message)
        if "unique constraint" in lowered:
            return ConflictError(message)
        # CHECK / FOREIGN KEY / NOT NULL violations:
        return DataIntegrityError(message)

    if isinstance(exc, sqlite3.OperationalError):
        if disk_full or locked:
            return TransientError(message)
        if (
            "no such table" in lowered
            or "no such column" in lowered
            or "no such function" in lowered
        ):
            return DataIntegrityError(message)
        return TransientError(message)

    if isinstance(exc, sqlite3.DatabaseError):
        if disk_full:
            return TransientError(message)
        if "malformed" in lowered or "corrupt" in lowered or "encrypted" in lowered:
            return DataIntegrityError(message)
        return DataIntegrityError(message)

    if isinstance(exc, (sqlite3.Error, aiosqlite.Error)):
        if disk_full or locked:
            return TransientError(message)
        return TransientError(message)

    # sqlite3.Warning and anything else: leave untouched (defect path).
    return exc if isinstance(exc, Exception) else RuntimeError(str(exc))


__all__ = [
    "translate_storage_error",
    "is_disk_full_error",
]
