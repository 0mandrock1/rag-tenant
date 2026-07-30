"""Router classification. No database, no model, no network."""

from __future__ import annotations

import pytest

from rag_tenant.router import QueryClass, classify, embed_tokens_for


@pytest.mark.parametrize(
    "query",
    [
        "hi",
        "hello there",
        "thanks!",
        "ok",
        "who are you",
        "what can you do?",
        "   ",
        "the of and to",
    ],
)
def test_conversational_and_meta_queries_skip_retrieval(query):
    assert classify(query).query_class is QueryClass.NO_RETRIEVAL


@pytest.mark.parametrize(
    "query",
    [
        "ERR_CONN_REFUSED",
        "why does connect_timeout keep firing",
        "getUserProfile returns null",
        "stack trace in migrate.py",
        "upgrade to 1.4.2",
        'find "exactly this phrase"',
        "504 gateway",
        "billing",
    ],
)
def test_literal_and_thin_queries_use_lexical_search_only(query):
    decision = classify(query)
    assert decision.query_class is QueryClass.LEXICAL_ONLY
    assert decision.uses_lexical
    assert not decision.embeds_query


@pytest.mark.parametrize(
    "query",
    [
        "how should we handle a regional failover for the primary cluster",
        "summarise the expense reimbursement rules for contractors",
        "what did the quarterly report say about customer churn drivers",
    ],
)
def test_natural_language_queries_go_hybrid(query):
    decision = classify(query)
    assert decision.query_class is QueryClass.HYBRID
    assert decision.embeds_query
    assert decision.uses_lexical


def test_every_decision_carries_a_reason():
    for query in ["hi", "ERR_X_Y", "how do I rotate credentials safely today"]:
        assert classify(query).reason


def test_only_hybrid_spends_embedding_tokens():
    query = "how do I rotate database credentials without downtime"
    spent, saved = embed_tokens_for(classify(query), query)
    assert spent > 0 and saved == 0

    literal = "ERR_CONN_REFUSED"
    spent, saved = embed_tokens_for(classify(literal), literal)
    assert spent == 0 and saved > 0


def test_classification_is_deterministic():
    query = "what does the deployment runbook say about failover procedure"
    first = classify(query)
    for _ in range(20):
        assert classify(query) == first
