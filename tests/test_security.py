from __future__ import annotations

from rag_tenant.security import (
    generate_api_key,
    hash_api_key,
    parse_bearer,
)


def test_generated_keys_are_unique_and_prefixed():
    keys = {generate_api_key()[0] for _ in range(200)}
    assert len(keys) == 200
    assert all(k.startswith("rt_") for k in keys)


def test_the_stored_hash_does_not_contain_the_key():
    full, prefix, digest = generate_api_key()
    assert digest == hash_api_key(full)
    assert full not in digest
    assert len(digest) == 64
    # The prefix is deliberately non-secret and is part of the key.
    assert prefix in full


def test_hashing_is_stable():
    assert hash_api_key("rt_abc_def") == hash_api_key("rt_abc_def")
    assert hash_api_key("rt_abc_def") != hash_api_key("rt_abc_deg")


def test_bearer_parsing_accepts_only_well_formed_headers():
    assert parse_bearer("Bearer rt_a_b") == "rt_a_b"
    assert parse_bearer("bearer rt_a_b") == "rt_a_b"
    assert parse_bearer("Bearer    rt_a_b  ") == "rt_a_b"
    assert parse_bearer(None) is None
    assert parse_bearer("") is None
    assert parse_bearer("rt_a_b") is None
    assert parse_bearer("Basic rt_a_b") is None
    assert parse_bearer("Bearer") is None
    assert parse_bearer("Bearer   ") is None
