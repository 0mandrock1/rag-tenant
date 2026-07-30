"""Retrieval arms and fusion.

Read every query in this module and note what is *not* there: no
`WHERE tenant_id = %s`. Not in the lexical arm, not in the vector arm, not in
the fetch-by-id used to build citations.

That is the whole design. If a tenant predicate appeared here it would be a
second, redundant enforcement point -- and a redundant enforcement point is
worse than none, because it hides whether the real one still works. With no
filter in Python, dropping a policy does not degrade the service quietly; it
breaks the isolation tests immediately and loudly.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import psycopg

from .embeddings import to_pgvector

# Reciprocal rank fusion constant. 60 is the value from the original RRF paper
# and is not sensitive: it damps the influence of the top rank enough that one
# arm's confident wrong answer does not dominate the other arm's correct one.
RRF_K = 60


@dataclass
class Hit:
    chunk_id: UUID
    document_id: UUID
    ordinal: int
    content: str
    score: float
    lexical_rank: int | None = None
    vector_rank: int | None = None

    @property
    def arms(self) -> list[str]:
        found = []
        if self.lexical_rank is not None:
            found.append("lexical")
        if self.vector_rank is not None:
            found.append("vector")
        return found


def lexical_search(cur: psycopg.Cursor, query: str, limit: int) -> list[Hit]:
    """Full-text search over the generated `tsv` column.

    `websearch_to_tsquery` is used rather than `plainto_tsquery` so that the
    quoting and negation a user already knows from a search box work, which is
    also what makes the router's `lexical_only` class useful.
    """
    cur.execute(
        """
        SELECT chunk_id, document_id, ordinal, content,
               ts_rank_cd(tsv, q) AS score
          FROM chunks, websearch_to_tsquery('english', %s) AS q
         WHERE tsv @@ q
         ORDER BY score DESC, chunk_id
         LIMIT %s
        """,
        (query, limit),
    )
    return [
        Hit(cid, did, ordinal, content, float(score), lexical_rank=rank)
        for rank, (cid, did, ordinal, content, score) in enumerate(
            cur.fetchall(), start=1
        )
    ]


def vector_search(
    cur: psycopg.Cursor, embedding: list[float], limit: int
) -> list[Hit]:
    """Approximate nearest neighbour over the HNSW index.

    Rows another tenant owns may well be visited during the index scan -- the
    index is shared and knows nothing about tenancy -- but RLS filters the rows
    the scan produces, so they cannot be returned. Isolation does not depend on
    the index; it survives whatever the planner decides to do.
    """
    literal = to_pgvector(embedding)
    cur.execute(
        """
        SELECT chunk_id, document_id, ordinal, content,
               1 - (embedding <=> %s::vector) AS score
          FROM chunks
         WHERE embedding IS NOT NULL
         ORDER BY embedding <=> %s::vector
         LIMIT %s
        """,
        (literal, literal, limit),
    )
    return [
        Hit(cid, did, ordinal, content, float(score), vector_rank=rank)
        for rank, (cid, did, ordinal, content, score) in enumerate(
            cur.fetchall(), start=1
        )
    ]


def reciprocal_rank_fusion(
    lexical: list[Hit], vector: list[Hit], top_k: int
) -> list[Hit]:
    """Merge two ranked lists by rank rather than by score.

    The two arms produce scores on incomparable scales -- `ts_rank_cd` is
    unbounded and corpus dependent, cosine similarity is in [-1, 1]. Fusing on
    rank sidesteps the calibration problem entirely.
    """
    merged: dict[UUID, Hit] = {}

    for hit in lexical:
        merged[hit.chunk_id] = Hit(
            hit.chunk_id, hit.document_id, hit.ordinal, hit.content,
            0.0, lexical_rank=hit.lexical_rank,
        )
    for hit in vector:
        existing = merged.get(hit.chunk_id)
        if existing is None:
            merged[hit.chunk_id] = Hit(
                hit.chunk_id, hit.document_id, hit.ordinal, hit.content,
                0.0, vector_rank=hit.vector_rank,
            )
        else:
            existing.vector_rank = hit.vector_rank

    for hit in merged.values():
        score = 0.0
        if hit.lexical_rank is not None:
            score += 1.0 / (RRF_K + hit.lexical_rank)
        if hit.vector_rank is not None:
            score += 1.0 / (RRF_K + hit.vector_rank)
        hit.score = score

    ordered = sorted(
        merged.values(), key=lambda h: (-h.score, str(h.chunk_id))
    )
    return ordered[:top_k]


def document_titles(
    cur: psycopg.Cursor, document_ids: list[UUID]
) -> dict[UUID, tuple[str, str]]:
    """Map document ids to `(external_id, title)`.

    Again no tenant predicate: ids belonging to another tenant simply do not
    come back, so a citation can never be labelled with a foreign document's
    title even if an id leaked from somewhere.
    """
    if not document_ids:
        return {}
    cur.execute(
        "SELECT document_id, external_id, title FROM documents"
        " WHERE document_id = ANY(%s)",
        (list(document_ids),),
    )
    return {row[0]: (row[1], row[2]) for row in cur.fetchall()}
