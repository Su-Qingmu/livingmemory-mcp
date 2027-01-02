"""Deterministic query fixture generator checks (ADR-015 >= 200 queries)."""

from __future__ import annotations

import pytest

from tests_new.parity.query_fixtures import CATEGORIES, EvalQuery, generate_query_set


@pytest.mark.contract
def test_default_set_has_at_least_200_unique_queries():
    queries = generate_query_set()
    assert len(queries) >= 200
    assert len({q.query for q in queries}) == len(queries)
    assert all(isinstance(q, EvalQuery) for q in queries)
    assert all(q.expected_doc_ids for q in queries)


def test_generator_is_deterministic():
    a = generate_query_set(200)
    b = generate_query_set(200)
    assert a == b
    c = generate_query_set(200, seed=7)
    assert c != a  # different seed reshuffles the order


def test_categories_covered():
    queries = generate_query_set(200)
    present = {q.category for q in queries}
    assert present.issubset(set(CATEGORIES))
    # every ADR-015 category is represented
    assert {"chinese", "mixed", "anaphora", "keyword", "long_tail"}.issubset(present)


def test_small_replaceable_variant():
    queries = generate_query_set(5)
    assert len(queries) == 5
    with pytest.raises(ValueError):
        generate_query_set(0)
