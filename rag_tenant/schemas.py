"""Request and response models."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field


class IngestRequest(BaseModel):
    external_id: str = Field(
        min_length=1,
        max_length=256,
        description="Caller's identifier for the document. Unique per tenant.",
    )
    content: str = Field(min_length=1, max_length=2_000_000)
    title: str = Field(default="", max_length=512)
    source: str = Field(default="", max_length=512)


class IngestResponse(BaseModel):
    document_id: UUID
    external_id: str
    chunks_indexed: int
    embed_tokens: int
    already_indexed: bool = False


class QueryRequest(BaseModel):
    query: str = Field(min_length=1, max_length=8192)
    top_k: int | None = Field(default=None, ge=1, le=50)


class CitationOut(BaseModel):
    index: int
    document_id: UUID
    document_external_id: str
    document_title: str
    chunk_ordinal: int
    content: str
    score: float
    matched_by: list[str]


class RoutingOut(BaseModel):
    query_class: str
    reason: str
    embed_tokens: int
    embed_tokens_saved: int


class QueryResponse(BaseModel):
    answer: str
    generator: str
    routing: RoutingOut
    citations: list[CitationOut]
    latency_ms: int


class UsageByClass(BaseModel):
    query_class: str
    requests: int
    embed_tokens: int
    embed_tokens_saved: int
    chunks_returned: int


class UsageResponse(BaseModel):
    tenant_id: UUID
    window_seconds: int
    requests: int
    embed_tokens: int
    embed_tokens_saved: int
    embed_tokens_avoided_pct: float
    by_class: list[UsageByClass]
    quota_window_seconds: int
    quota_requests_per_window: int
    quota_embed_tokens_per_window: int
    quota_requests_used: int
    quota_embed_tokens_used: int


class ErrorResponse(BaseModel):
    detail: str
