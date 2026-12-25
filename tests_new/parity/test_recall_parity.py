"""Legacy-engine recall parity driver (ADR-015) - PLACEHOLDER SKIPS.

The full run needs BOTH engines:
  1. the legacy engine (AstrBot + plugin, CI layout) exposed through the
     `legacy_recall` fixture (see tests_new/parity/conftest.py);
  2. the real new-service adapters (livingmemory.storage / .vector, W1-core).
Trigger conditions: both of the above.  Until then every test here skips
with a reason naming the missing side - it must never fake a pass.

The metric math itself is already unit-tested in test_parity_math.py; what
this module adds is the end-to-end driver and the report artifact.
"""

from __future__ import annotations

import json
import os

import pytest

from tests_new.parity.metrics import GATE, QueryParity, evaluate_parity
from tests_new.parity.query_fixtures import generate_query_set

pytestmark = pytest.mark.integration


@pytest.fixture
def legacy_recall(request):
    """Pluggable legacy-engine driver: callable(query) -> dict route -> top ids.

    Wired by setting LM_PARITY_LEGACY_DRIVER to an importable module exposing
    `recall(query, k=5)` once the AstrBot CI layout is available.  Without it
    the parity run cannot be honest, so the tests skip.
    """
    driver_path = os.environ.get("LM_PARITY_LEGACY_DRIVER")
    if not driver_path:
        pytest.skip(
            "legacy recall driver not wired: set LM_PARITY_LEGACY_DRIVER to a module "
            "exposing recall(query, k=5) running in the AstrBot CI layout (trigger condition)",
        )
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lm_parity_legacy_driver", driver_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.recall


def test_recall_parity_gate(legacy_recall, tmp_path):
    """Full ADR-015 run: >= 200 queries, macro Recall@5 >= 0.95, per-route stats."""
    # New-service side: requires the real retrieval stack, not the fakes.
    search_mod = pytest.importorskip(
        "livingmemory.core",
        reason="new-service retrieval stack (livingmemory.core) not landed yet (W1-core/W2); trigger condition for the parity run",
    )
    service = search_mod.build_default_search()
    queries = generate_query_set(200)
    entries = []
    for eq in queries:
        legacy = legacy_recall(eq.query)
        new = service.recall_per_route(eq.query, k=5)
        entries.append(
            QueryParity(
                query=eq.query,
                expected=set(eq.expected_doc_ids),
                legacy_hits=legacy.get("hybrid", ()),
                hits_per_route=new,
            )
        )
    report = evaluate_parity(entries)
    out = tmp_path / "parity_report.json"
    out.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert report.queries >= 200
    assert report.macro_recall5 >= GATE, report.to_dict()
    assert report.failing_routes() == [], report.to_dict()
