from __future__ import annotations

import pytest

from rag_tenant.chunking import chunk_text, estimate_tokens


def test_empty_input_produces_no_chunks():
    assert chunk_text("") == []
    assert chunk_text("   \n\t ") == []


def test_short_document_is_a_single_chunk():
    chunks = chunk_text("a short sentence of text", 220, 40)
    assert len(chunks) == 1
    assert chunks[0].ordinal == 0
    assert chunks[0].content == "a short sentence of text"


def test_chunks_are_contiguous_and_ordered():
    text = " ".join(f"word{i}" for i in range(1000))
    chunks = chunk_text(text, 100, 20)
    assert len(chunks) > 1
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    # Every source word survives somewhere.
    seen = set()
    for chunk in chunks:
        seen.update(chunk.content.split())
    assert seen == set(text.split())


def test_consecutive_chunks_overlap():
    text = " ".join(f"word{i}" for i in range(400))
    chunks = chunk_text(text, 100, 40)
    first = chunks[0].content.split()
    second = chunks[1].content.split()
    assert set(first) & set(second), "expected overlap between adjacent chunks"


def test_overlap_must_be_smaller_than_chunk_size():
    with pytest.raises(ValueError):
        chunk_text("some text here", 50, 50)


def test_token_estimate_is_monotonic_and_never_zero_for_content():
    assert estimate_tokens("") == 0
    assert estimate_tokens("a") == 1
    assert estimate_tokens("a" * 400) > estimate_tokens("a" * 40)
