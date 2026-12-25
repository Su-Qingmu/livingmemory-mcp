"""Unit tests for the ADR-015 parity metric math (no engines required)."""

from __future__ import annotations

import pytest

from tests_new.parity.metrics import (
    GATE,
    QueryParity,
    evaluate_parity,
    macro_average,
    recall_at_k,
    rrf_fuse,
    top5_overlap,
)


def test_recall_at_k_exact_fractions():
    assert recall_at_k({1, 2}, [1, 2, 3, 4, 5]) == 1.0
    assert recall_at_k({1, 2, 3, 4}, [1, 2]) == 0.5
    assert recall_at_k({1}, [2, 3, 4, 5, 6]) == 0.0
    # only the top-k window counts
    assert recall_at_k({6}, [1, 2, 3, 4, 5, 6]) == 0.0
    assert recall_at_k({6}, [1, 2, 3, 4, 5, 6], k=6) == 1.0


def test_recall_at_k_rejects_empty_expected():
    with pytest.raises(ValueError):
        recall_at_k(set(), [1, 2])


def test_macro_average_and_empty_guard():
    assert macro_average([1.0, 0.5]) == 0.75
    with pytest.raises(ValueError):
        macro_average([])


def test_top5_overlap():
    assert top5_overlap([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]) == 1.0
    assert (
        top5_overlap([1, 2, 3, 4, 5], [5, 4, 3, 2, 9]) == 0.8
    )  # set semantics: {2,3,4,5}
    assert top5_overlap([1, 2, 3, 4, 5], [6, 7, 8, 9, 10]) == 0.0
    assert top5_overlap([1, 2], [1]) == 0.2  # denominator is k=5


def test_rrf_fuse_matches_upstream_k60():
    # 1 -> 1/61 (bm25 #1), 2 -> 1/61 (vector #1), 3 -> 1/62 + 1/62 (both #2):
    # the doc ranked second on BOTH routes wins (0.0323 > 0.0164).
    fused = rrf_fuse({"bm25": [1, 3], "vector": [2, 3]}, k=60, top_n=3)
    assert fused[0] == 3
    assert sorted(fused[1:]) == [1, 2]  # tie between 1 and 2 -> id ascending


def test_rrf_single_route_preserves_order():
    assert rrf_fuse({"bm25": [7, 5, 9]}, k=60, top_n=3) == [7, 5, 9]


def _entry(query, expected, legacy, per_route):
    return QueryParity(
        query=query, expected=expected, legacy_hits=legacy, hits_per_route=per_route
    )


def test_evaluate_parity_perfect_run_meets_gate():
    entries = [
        _entry(
            "q1",
            {1},
            [1, 2, 3],
            {"bm25": [1, 2], "vector": [1, 3], "graph": [1], "hybrid": [1, 2, 3]},
        ),
        _entry(
            "q2",
            {4},
            [4, 5, 6],
            {"bm25": [4], "vector": [4, 5], "graph": [4], "hybrid": [4, 5]},
        ),
    ]
    report = evaluate_parity(entries)
    assert report.queries == 2
    assert report.macro_recall5 == 1.0
    assert report.per_route == dict.fromkeys(("bm25", "vector", "graph", "hybrid"), 1.0)
    assert report.meets_gate() is True
    assert report.failing_routes() == []


def test_evaluate_parity_one_route_below_gate_is_regression():
    # 20 queries; "graph" route returns nothing on one of five queries (80%).
    entries = []
    for i in range(5):
        miss = i == 0
        entries.append(
            _entry(
                f"q{i}",
                {100 + i},
                [100 + i],
                {
                    "bm25": [100 + i],
                    "vector": [100 + i],
                    "graph": [] if miss else [100 + i],
                    "hybrid": [100 + i],
                },
            )
        )
    report = evaluate_parity(entries)
    assert report.per_route["graph"] == pytest.approx(0.8)
    assert report.macro_recall5 == pytest.approx(1.0)  # fusion still finds the doc
    assert report.failing_routes() == ["graph"]
    assert report.meets_gate() is False  # per-route gate rule (ADR-015)


def test_gate_boundary_is_inclusive():
    entries = []
    for i in range(20):
        hit = i >= 1  # 19/20 = 0.95 exactly
        entries.append(
            _entry(
                f"q{i}",
                {i},
                [i],
                {
                    "bm25": [i] if hit else [],
                    "vector": [i] if hit else [],
                    "graph": [i] if hit else [],
                    "hybrid": [i] if hit else [],
                },
            )
        )
    report = evaluate_parity(entries)
    assert report.macro_recall5 == pytest.approx(GATE)
    assert report.meets_gate() is True


def test_evaluate_parity_counts_rrf_changes_and_overlap():
    entry = _entry(
        "q",
        {1},
        [1, 2, 3, 4, 5],
        {"bm25": [2, 1], "vector": [3], "graph": [], "hybrid": []},
    )
    report = evaluate_parity([entry])
    # fused: 1 (1/61+1/62) vs 2 (1/61+1/63) vs 3 (1/61) -> [1, 2, 3, ...]
    assert report.mean_top5_overlap == pytest.approx(0.6)  # {1,2,3} ∩ {1,2,3,4,5} = 3/5
    assert report.rrf_changed == 1  # fused set {1,2,3} == legacy set -> 0? see below
