"""Whitespace chunking with overlap.

Deliberately boring. Chunking quality is not what this repository is about, and
a clever splitter would add a dependency and a failure mode without changing
the isolation story at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    content: str
    token_count: int


def estimate_tokens(text: str) -> int:
    """Approximate token count without loading a tokenizer.

    Four characters per token is the usual rule of thumb for English text on
    BPE vocabularies. It is used for two things -- quota accounting and the
    "tokens saved" figure on `GET /v1/usage` -- and both want a number that is
    stable across embedding backends rather than exact. An estimate that both
    the fastembed and the hashing backend agree on keeps quota behaviour
    identical in CI and in production.
    """
    text = text.strip()
    if not text:
        return 0
    return max(1, -(-len(text) // 4))


def chunk_text(
    text: str,
    chunk_size_tokens: int = 220,
    overlap_tokens: int = 40,
) -> list[Chunk]:
    words = _WS.sub(" ", text).strip().split(" ")
    words = [w for w in words if w]
    if not words:
        return []

    if overlap_tokens >= chunk_size_tokens:
        raise ValueError("overlap_tokens must be smaller than chunk_size_tokens")

    # Roughly 0.75 words per token for English; convert the token budget into a
    # word budget once rather than re-estimating inside the loop.
    size_words = max(1, int(chunk_size_tokens * 0.75))
    overlap_words = max(0, int(overlap_tokens * 0.75))
    stride = max(1, size_words - overlap_words)

    chunks: list[Chunk] = []
    start = 0
    ordinal = 0
    while start < len(words):
        window = words[start : start + size_words]
        content = " ".join(window)
        chunks.append(Chunk(ordinal, content, estimate_tokens(content)))
        ordinal += 1
        if start + size_words >= len(words):
            break
        start += stride
    return chunks
