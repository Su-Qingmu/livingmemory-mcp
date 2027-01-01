"""Storage single-point gate (handoff hard constraint 3, P0).

SQL drivers may only be imported under ``livingmemory/storage/**``
(plus the read-only migration reader, which never writes), and faiss
only under ``livingmemory/vector/**``.  Auth / ingestion / cross-domain
audit SQL moved into the storage layer in the P0 pass; this test keeps
it from drifting back out.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "livingmemory"

_SQL_MODULES = {"sqlite3", "aiosqlite"}
# Read-only legacy export reader: SELECT/PRAGMA only, documented
# exception in ports-contract gate 3 (migration tooling).
_SQL_EXCEPTIONS = {"migrations/legacy_reader.py"}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_sql_only_in_storage_layer():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel.startswith("storage/") or rel in _SQL_EXCEPTIONS:
            continue
        if _imports(path) & _SQL_MODULES:
            offenders.append(rel)
    assert offenders == []


def test_faiss_only_in_vector_layer():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel.startswith("vector/"):
            continue
        if "faiss" in _imports(path):
            offenders.append(rel)
    assert offenders == []


def test_moved_stores_live_in_storage_and_reexport():
    from livingmemory.auth import AuthStore
    from livingmemory.multi_agent import CrossDomainAudit
    from livingmemory.storage.audit_store import CrossDomainAudit as AuditImpl
    from livingmemory.storage.auth_store import AuthStore as AuthImpl
    from livingmemory.storage.ingestion_store import IngestionStore

    assert AuthStore is AuthImpl
    assert CrossDomainAudit is AuditImpl
    assert IngestionStore.__module__ == "livingmemory.storage.ingestion_store"
