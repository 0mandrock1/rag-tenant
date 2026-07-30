from __future__ import annotations

import math

from rag_tenant.embeddings import Embedder, HashingEmbedder, to_pgvector


def test_hashing_embedder_satisfies_the_protocol():
    assert isinstance(HashingEmbedder(384), Embedder)


def test_vectors_are_the_configured_width_and_unit_length():
    vectors = HashingEmbedder(384).embed(["alpha beta gamma", "delta"])
    for vector in vectors:
        assert len(vector) == 384
        assert math.isclose(
            math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-9
        )


def test_embedding_is_deterministic():
    embedder = HashingEmbedder(384)
    assert embedder.embed(["repeatable text"]) == embedder.embed(["repeatable text"])


def test_different_text_gives_different_vectors():
    a, b = HashingEmbedder(384).embed(["supply chain risk", "quarterly revenue"])
    assert a != b


def test_empty_batch_and_empty_string_are_handled():
    assert HashingEmbedder(384).embed([]) == []
    (vector,) = HashingEmbedder(384).embed([""])
    assert vector == [0.0] * 384


def test_pgvector_literal_round_trips_shape():
    literal = to_pgvector([1.0, -0.5, 0.25])
    assert literal.startswith("[") and literal.endswith("]")
    assert literal.count(",") == 2
    assert [float(x) for x in literal[1:-1].split(",")] == [1.0, -0.5, 0.25]
