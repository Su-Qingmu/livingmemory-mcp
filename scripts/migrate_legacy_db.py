#!/usr/bin/env python3
"""Entry point: legacy LivingMemory plugin DB -> standalone new DB (read-only source).

Examples:
    python scripts/migrate_legacy_db.py --source data.db --target new.db --dry-run
    python scripts/migrate_legacy_db.py --source data.db --target new.db --validate --report report.json
    python scripts/migrate_legacy_db.py --source data.db --target new.db --resume --validate
"""
from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from livingmemory.migrations.cli import build_parser, main  # noqa: E402


if __name__ == "__main__":
    argv = sys.argv[1:]
    if not argv:
        build_parser().print_help()
        raise SystemExit(2)
    # parse once for help/errors; main() parses again (argparse is side-effect free)
    build_parser().parse_args(argv)
    raise SystemExit(main(argv))
