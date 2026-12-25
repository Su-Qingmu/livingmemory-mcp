"""Shared run helpers for migration tests."""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from livingmemory.migrations.cli import main  # noqa: E402


def run_import_of(legacy_db, target, store_factory, *extra, report=None):
    args = [
        "--source",
        str(legacy_db),
        "--target",
        str(target),
        "--report",
        str(report or (str(target) + ".report.json")),
    ]
    args.extend(extra)
    return main(args, store_factory=store_factory, stdout=None)
