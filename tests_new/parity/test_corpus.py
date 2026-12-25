"""Parity corpus fixture: deterministic, categorised, unique (W2c)."""

from __future__ import annotations

from collections import Counter

import pytest

from tests_new.parity.corpus import CATEGORIES, generate_corpus


def test_corpus_is_deterministic_and_unique():
    docs, queries = generate_corpus(400)
    docs2, queries2 = generate_corpus(400)
    assert docs == docs2
    assert queries == queries2
    assert len({doc.text for doc in docs}) == 400
    assert len({query.query for query in queries}) == 400
    assert Counter(query.category for query in queries).keys() == set(CATEGORIES)


def test_corpus_queries_reference_their_source_document():
    docs, queries = generate_corpus(60)
    for query in queries:
        assert 0 <= query.doc_index < len(docs)
        # every query repeats at least one distinctive fact of its document
        doc = docs[query.doc_index]
        assert any(topic in query.query for topic in doc.topics) or any(
            fact.split("，")[0][-4:] in query.query for fact in doc.key_facts
        )


def test_corpus_rejects_bad_sizes():
    with pytest.raises(ValueError):
        generate_corpus(0)
