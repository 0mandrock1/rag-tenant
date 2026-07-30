"""Fusion arithmetic, exercised without a database."""

from __future__ import annotations

import uuid

from rag_tenant.retrieval import RRF_K, Hit, reciprocal_rank_fusion


def _hit(rank, *, arm):
    chunk_id = uuid.UUID(int=rank if arm == "lexical" else rank + 100)
    kwargs = {f"{arm}_rank": rank}
    return Hit(chunk_id, uuid.uuid4(), 0, f"{arm}-{rank}", 1.0, **kwargs)


def test_a_chunk_found_by_both_arms_outranks_one_found_by_either():
    shared = uuid.uuid4()
    lexical = [
        Hit(shared, uuid.uuid4(), 0, "shared", 1.0, lexical_rank=3),
        _hit(1, arm="lexical"),
    ]
    vector = [
        Hit(shared, uuid.uuid4(), 0, "shared", 1.0, vector_rank=3),
        _hit(1, arm="vector"),
    ]
    fused = reciprocal_rank_fusion(lexical, vector, top_k=5)
    assert fused[0].chunk_id == shared
    assert set(fused[0].arms) == {"lexical", "vector"}


def test_scores_follow_the_rrf_formula():
    lexical = [_hit(1, arm="lexical")]
    vector = [_hit(2, arm="vector")]
    fused = reciprocal_rank_fusion(lexical, vector, top_k=5)
    by_content = {h.content: h.score for h in fused}
    assert by_content["lexical-1"] == 1.0 / (RRF_K + 1)
    assert by_content["vector-2"] == 1.0 / (RRF_K + 2)


def test_fusion_deduplicates_and_respects_top_k():
    lexical = [_hit(i, arm="lexical") for i in range(1, 6)]
    vector = [_hit(i, arm="vector") for i in range(1, 6)]
    fused = reciprocal_rank_fusion(lexical, vector, top_k=3)
    assert len(fused) == 3
    assert len({h.chunk_id for h in fused}) == 3


def test_fusion_of_one_empty_arm_preserves_the_other_order():
    lexical = [_hit(i, arm="lexical") for i in range(1, 4)]
    fused = reciprocal_rank_fusion(lexical, [], top_k=10)
    assert [h.content for h in fused] == ["lexical-1", "lexical-2", "lexical-3"]


def test_fusion_of_two_empty_arms_is_empty():
    assert reciprocal_rank_fusion([], [], top_k=5) == []
