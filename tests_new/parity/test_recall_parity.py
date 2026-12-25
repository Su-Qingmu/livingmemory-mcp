"""Legacy-engine recall parity driver (ADR-015) - REAL same-source run (W2c).

The placeholder skip is gone.  The driver (tests_new/parity/driver.py) loads
one deterministic corpus into both sides and runs the same >=200 queries
(Chinese / Chinese-English mixed / in-session anaphora) on:

* the new service's BM25 / Vector / Graph / Hybrid routes, and
* the upstream legacy BM25 route, driven in-process from this repository's
  read-only ``core/`` tree (only ``astrbot.api.logger`` is stubbed).

Trigger conditions (the only remaining skips, both named in the reason):
faiss must be installed for the vector legs, and the upstream ``core/`` tree
must be present.  Everything else runs for real - no fake pass.

口径 (also in the W2c report): synthetic programmatically generated corpus,
expected hit = source document, hashing embedding provider (offline,
deterministic).  The numbers gate route wiring / ranking regression; they
are not a semantic-quality claim about a real embedding model.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests_new.parity.driver import run_parity
from tests_new.parity.metrics import GATE

pytestmark = pytest.mark.integration


def _upstream_core_present() -> bool:
    return (Path(__file__).resolve().parents[2] / "core" / "retrieval").is_dir()


def _write_report(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_recall_parity_gate(tmp_path):
    """Full ADR-015 run: >=200 queries, macro Recall@5 >= 0.95, per-route."""
    pytest.importorskip(
        "faiss",
        reason="faiss-cpu not installed: vector legs cannot run "
        "(trigger condition for the parity run)",
    )
    if not _upstream_core_present():
        pytest.skip(
            "upstream core/ tree not present: legacy BM25 driver unavailable "
            "(trigger condition for the parity run)"
        )
    report = await run_parity(tmp_path)
    _write_report(tmp_path / "parity_report.json", report)
    report_path = os.environ.get("LM_PARITY_REPORT")
    if report_path:
        _write_report(Path(report_path), report)
    assert report["queries"] >= 200
    assert set(report["categories"]) == {"chinese", "mixed", "anaphora"}
    assert all(count >= 50 for count in report["categories"].values())
    assert report["macro_recall5"] >= GATE, report
    assert report["failing_routes"] == [], report
    for route in ("bm25", "vector", "graph", "hybrid"):
        assert report["per_route"][route] >= GATE, (route, report)
    # the legacy side ran the same queries on the same documents
    assert report["legacy_bm25_recall5"] >= GATE, report
