"""Offline recall-quality golden gate (pytest marker: eval).

Adapted from upstream tests/eval/test_recall_golden.py: same shape (metrics +
baseline.json + tolerance), independent implementation over the frozen port
layer.  Runs only with -m eval (excluded by tests_new/pytest.ini addopts).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests_new.eval.harness import NEGATIVE_THRESHOLD, TOLERANCE, run_eval

BASELINE_PATH = Path(__file__).resolve().parent / "baseline.json"


@pytest.mark.eval
def test_recall_golden_regression():
    """Current ranking must stay within tolerance of the committed baseline."""
    metrics, checks = run_eval()
    assert metrics["negative_queries"] >= 2
    assert metrics["negative_injection_rate"] == 0
    assert metrics["p95_ms"] < 500  # hard latency ceiling, mirrors upstream
    failed = [c for c in checks if not c["passed"]]
    assert not failed, failed


@pytest.mark.eval
def test_baseline_file_is_valid():
    """The committed baseline must expose every guarded metric."""
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    for metric in ("recall@5", "mrr@10", "ndcg@5", "negative_injection_rate"):
        assert isinstance(baseline.get(metric), (int, float)), metric
    assert baseline["tolerance"] == TOLERANCE


@pytest.mark.eval
def test_negative_threshold_is_purging_injections():
    """Negative queries must rank clearly below the injection threshold."""
    import tests_new.eval.harness as harness

    doc_vectors = {doc_id: harness.embed([text])[0] for doc_id, text in harness.CORPUS}
    for query, expected in harness.QUERIES:
        if expected:
            continue
        top = harness.rank(query, doc_vectors)[0]
        assert top.score < NEGATIVE_THRESHOLD, (query, top)
