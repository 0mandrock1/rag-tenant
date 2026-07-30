"""Prometheus metrics.

Every metric that could carry a tenant label deliberately does not. Cardinality
is one reason; the better one is that `/metrics` is unauthenticated, and a
per-tenant label would turn the scrape endpoint into a side channel that leaks
which tenants exist and how busy they are. Per-tenant numbers are available on
`GET /v1/usage`, behind an API key, filtered by RLS.
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

REQUESTS = Counter(
    "rag_requests_total",
    "API requests by route and outcome.",
    ["route", "status"],
)

REQUEST_LATENCY = Histogram(
    "rag_request_latency_seconds",
    "End-to-end request latency.",
    ["route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

ROUTER_DECISIONS = Counter(
    "rag_router_decisions_total",
    "Retrieval router decisions by class.",
    ["query_class"],
)

EMBED_TOKENS = Counter(
    "rag_embed_tokens_total",
    "Tokens sent to the embedding model.",
)

EMBED_TOKENS_SAVED = Counter(
    "rag_embed_tokens_saved_total",
    "Tokens an always-embed pipeline would have spent that the router did not.",
)

QUOTA_REJECTIONS = Counter(
    "rag_quota_rejections_total",
    "Requests refused with 429, by which limit was hit.",
    ["limit"],
)

AUTH_FAILURES = Counter(
    "rag_auth_failures_total",
    "Rejected credentials, by reason.",
    ["reason"],
)

CHUNKS_INDEXED = Counter(
    "rag_chunks_indexed_total",
    "Chunks written to the index.",
)
