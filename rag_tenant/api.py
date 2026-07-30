"""FastAPI application.

Route handlers are plain `def`, not `async def`, so Starlette runs them in its
worker threadpool. That matches the synchronous psycopg pool underneath: there
is no event loop to block, and no async/sync bridge to get subtly wrong. On a
2 vCPU box the bottleneck is ONNX inference and Postgres, neither of which an
async handler would help with.

One rule is load-bearing throughout: **no database connection is held while
CPU work happens.** Embedding a batch of chunks takes far longer than any query
in this service, and holding a pooled connection across it would idle out the
pool under trivial concurrency. Each handler therefore does its database work
in short, explicit, tenant-scoped transactions with the expensive part in
between.
"""

from __future__ import annotations

import hashlib
import logging
import time
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg import errors as pg_errors

from . import quota as quota_mod
from . import retrieval, router
from .auth import Principal, require_principal, touch_last_used
from .chunking import chunk_text
from .config import get_settings
from .db import close_pool, get_pool, tenant_transaction
from .embeddings import get_embedder, to_pgvector
from .generator import Citation, EchoGenerator, Generator, build_generator
from .metrics import (
    CHUNKS_INDEXED,
    EMBED_TOKENS,
    EMBED_TOKENS_SAVED,
    QUOTA_REJECTIONS,
    REQUEST_LATENCY,
    REQUESTS,
    ROUTER_DECISIONS,
)
from .schemas import (
    CitationOut,
    IngestRequest,
    IngestResponse,
    QueryRequest,
    QueryResponse,
    RoutingOut,
    UsageByClass,
    UsageResponse,
)

log = logging.getLogger(__name__)

_generator: Generator = EchoGenerator()


def get_generator() -> Generator:
    return _generator


def set_generator(generator: Generator) -> None:
    """Override the process generator. Used by tests."""
    global _generator
    _generator = generator


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _generator
    settings = get_settings()
    _generator = build_generator(settings)
    get_pool()
    try:
        yield
    finally:
        close_pool()


app = FastAPI(
    title="rag-tenant",
    version="0.1.0",
    description=(
        "Multi-tenant RAG service. Tenant isolation is enforced by Postgres "
        "row-level security, not by application query construction."
    ),
    lifespan=lifespan,
)


# --------------------------------------------------------------------------
# usage recording
# --------------------------------------------------------------------------

def _record_usage(
    tenant_id: UUID,
    route: str,
    *,
    query_class: str | None = None,
    retrieval_used: bool = False,
    chunks_returned: int = 0,
    embed_calls: int = 0,
    embed_tokens: int = 0,
    embed_tokens_saved: int = 0,
    latency_ms: int = 0,
    status_code: int = 200,
    cur=None,
) -> None:
    """Append one usage event.

    `cur` lets the caller fold the write into a transaction that is already
    open. When it is omitted a short transaction of its own is used -- needed
    on the rejection paths, where the surrounding transaction has been rolled
    back by the exception that caused the rejection.
    """
    sql = """
        INSERT INTO usage_events (
            tenant_id, route, query_class, retrieval_used, chunks_returned,
            embed_calls, embed_tokens, embed_tokens_saved, latency_ms,
            status_code
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """
    params = (
        tenant_id, route, query_class, retrieval_used, chunks_returned,
        embed_calls, embed_tokens, embed_tokens_saved, latency_ms, status_code,
    )
    if cur is not None:
        cur.execute(sql, params)
        return
    with tenant_transaction(tenant_id) as own_cur:
        own_cur.execute(sql, params)


def _reject_over_quota(
    tenant_id: UUID, route: str, verdict: quota_mod.QuotaVerdict, started: float
) -> HTTPException:
    QUOTA_REJECTIONS.labels(limit=verdict.limit_name).inc()
    _record_usage(
        tenant_id,
        route,
        latency_ms=int((time.perf_counter() - started) * 1000),
        status_code=429,
    )
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=verdict.detail,
        headers={"Retry-After": str(max(1, verdict.retry_after))},
    )


# --------------------------------------------------------------------------
# middleware
# --------------------------------------------------------------------------

@app.middleware("http")
async def observe(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    path = getattr(route, "path", request.url.path)
    REQUESTS.labels(route=path, status=str(response.status_code)).inc()
    REQUEST_LATENCY.labels(route=path).observe(time.perf_counter() - started)
    return response


# --------------------------------------------------------------------------
# endpoints
# --------------------------------------------------------------------------

@app.get("/healthz", include_in_schema=False)
def healthz() -> JSONResponse:
    """Liveness plus a real database round trip.

    The probe deliberately uses the unprivileged application role, so a
    misconfiguration that leaves the service unable to authenticate as rag_app
    is reported as unhealthy rather than discovered on the first request.
    """
    try:
        pool = get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception as exc:  # pragma: no cover - exercised operationally
        log.exception("health check failed")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unhealthy", "error": str(exc)},
        )
    return JSONResponse(content={"status": "ok"})


@app.get("/metrics", include_in_schema=False)
def metrics() -> PlainTextResponse:
    return PlainTextResponse(
        generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST
    )


@app.post(
    "/v1/documents",
    response_model=IngestResponse,
    status_code=status.HTTP_201_CREATED,
)
def ingest_document(
    body: IngestRequest,
    principal: Principal = Depends(require_principal),
) -> IngestResponse:
    started = time.perf_counter()
    settings = get_settings()
    tenant_id = principal.tenant_id

    chunks = chunk_text(
        body.content,
        settings.chunk_size_tokens,
        settings.chunk_overlap_tokens,
    )
    if not chunks:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="document contains no indexable text",
        )
    projected_tokens = sum(c.token_count for c in chunks)
    content_hash = hashlib.sha256(body.content.encode("utf-8")).hexdigest()

    # Transaction 1: authorise. Short, read-mostly, released before the model
    # is touched.
    with tenant_transaction(tenant_id) as cur:
        touch_last_used(cur, principal.api_key_id)
        verdict, _, _ = quota_mod.check(cur, tenant_id, projected_tokens)
        existing = None
        if verdict.allowed:
            cur.execute(
                "SELECT document_id, content_hash FROM documents"
                " WHERE external_id = %s",
                (body.external_id,),
            )
            existing = cur.fetchone()

    if not verdict.allowed:
        raise _reject_over_quota(tenant_id, "/v1/documents", verdict, started)

    if existing is not None:
        document_id, previous_hash = existing
        if previous_hash == content_hash:
            # Idempotent replay of the same content: cheapest correct answer is
            # to do nothing.
            _record_usage(
                tenant_id,
                "/v1/documents",
                query_class="ingest",
                latency_ms=int((time.perf_counter() - started) * 1000),
                status_code=200,
            )
            return IngestResponse(
                document_id=document_id,
                external_id=body.external_id,
                chunks_indexed=0,
                embed_tokens=0,
                already_indexed=True,
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"external_id {body.external_id!r} already exists with "
                "different content. Re-indexing in place would require "
                "deleting chunks, and the application role holds no DELETE "
                "grant by design; ingest under a new external_id."
            ),
        )

    # Expensive part, with no connection checked out.
    embedder = get_embedder()
    vectors = embedder.embed([c.content for c in chunks])

    # Transaction 2: persist. Document, chunks and the usage event land
    # together or not at all.
    with tenant_transaction(tenant_id) as cur:
        try:
            cur.execute(
                "INSERT INTO documents"
                " (tenant_id, external_id, title, source, content_hash)"
                " VALUES (%s, %s, %s, %s, %s) RETURNING document_id",
                (
                    tenant_id, body.external_id, body.title, body.source,
                    content_hash,
                ),
            )
        except pg_errors.UniqueViolation:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"external_id {body.external_id!r} already exists",
            ) from None
        (document_id,) = cur.fetchone()

        cur.executemany(
            "INSERT INTO chunks"
            " (tenant_id, document_id, ordinal, content, token_count, embedding)"
            " VALUES (%s, %s, %s, %s, %s, %s::vector)",
            [
                (
                    tenant_id, document_id, chunk.ordinal, chunk.content,
                    chunk.token_count, to_pgvector(vector),
                )
                for chunk, vector in zip(chunks, vectors, strict=True)
            ],
        )

        latency_ms = int((time.perf_counter() - started) * 1000)
        _record_usage(
            tenant_id,
            "/v1/documents",
            # Ingest has no query to classify, but its embedding cost is real
            # and belongs in the usage breakdown rather than under a null.
            query_class="ingest",
            embed_calls=1,
            embed_tokens=projected_tokens,
            chunks_returned=len(chunks),
            latency_ms=latency_ms,
            status_code=201,
            cur=cur,
        )

    EMBED_TOKENS.inc(projected_tokens)
    CHUNKS_INDEXED.inc(len(chunks))
    return IngestResponse(
        document_id=document_id,
        external_id=body.external_id,
        chunks_indexed=len(chunks),
        embed_tokens=projected_tokens,
    )


@app.post("/v1/query", response_model=QueryResponse)
def query(
    body: QueryRequest,
    principal: Principal = Depends(require_principal),
) -> QueryResponse:
    started = time.perf_counter()
    settings = get_settings()
    tenant_id = principal.tenant_id
    top_k = body.top_k or settings.retrieval_top_k

    decision = router.classify(body.query)
    projected_tokens, saved_tokens = router.embed_tokens_for(
        decision, body.query
    )

    with tenant_transaction(tenant_id) as cur:
        touch_last_used(cur, principal.api_key_id)
        verdict, _, _ = quota_mod.check(cur, tenant_id, projected_tokens)

    if not verdict.allowed:
        raise _reject_over_quota(tenant_id, "/v1/query", verdict, started)

    ROUTER_DECISIONS.labels(query_class=str(decision.query_class)).inc()

    embedding = None
    embed_calls = 0
    if decision.embeds_query:
        embedding = get_embedder().embed([body.query])[0]
        embed_calls = 1

    citations: list[Citation] = []
    if decision.uses_retrieval:
        with tenant_transaction(tenant_id) as cur:
            lexical = retrieval.lexical_search(
                cur, body.query, settings.retrieval_candidates
            )
            vector = (
                retrieval.vector_search(
                    cur, embedding, settings.retrieval_candidates
                )
                if embedding is not None
                else []
            )
            hits = (
                retrieval.reciprocal_rank_fusion(lexical, vector, top_k)
                if vector
                else lexical[:top_k]
            )
            titles = retrieval.document_titles(
                cur, [h.document_id for h in hits]
            )
            citations = [
                Citation(
                    index=i,
                    document_external_id=titles.get(hit.document_id, ("", ""))[0],
                    document_title=titles.get(hit.document_id, ("", ""))[1],
                    chunk_ordinal=hit.ordinal,
                    content=hit.content,
                    score=hit.score,
                )
                for i, hit in enumerate(hits, start=1)
            ]
            citation_hits = hits
    else:
        citation_hits = []

    answer = get_generator().generate(body.query, citations)
    latency_ms = int((time.perf_counter() - started) * 1000)

    _record_usage(
        tenant_id,
        "/v1/query",
        query_class=str(decision.query_class),
        retrieval_used=decision.uses_retrieval,
        chunks_returned=len(citations),
        embed_calls=embed_calls,
        embed_tokens=projected_tokens,
        embed_tokens_saved=saved_tokens,
        latency_ms=latency_ms,
        status_code=200,
    )
    EMBED_TOKENS.inc(projected_tokens)
    EMBED_TOKENS_SAVED.inc(saved_tokens)

    return QueryResponse(
        answer=answer,
        generator=get_generator().name,
        routing=RoutingOut(
            query_class=str(decision.query_class),
            reason=decision.reason,
            embed_tokens=projected_tokens,
            embed_tokens_saved=saved_tokens,
        ),
        citations=[
            CitationOut(
                index=citation.index,
                document_id=hit.document_id,
                document_external_id=citation.document_external_id,
                document_title=citation.document_title,
                chunk_ordinal=citation.chunk_ordinal,
                content=citation.content,
                score=citation.score,
                matched_by=hit.arms,
            )
            for citation, hit in zip(citations, citation_hits, strict=True)
        ],
        latency_ms=latency_ms,
    )


@app.get("/v1/usage", response_model=UsageResponse)
def usage(
    window_seconds: int = Query(default=3600, ge=1, le=30 * 24 * 3600),
    principal: Principal = Depends(require_principal),
) -> UsageResponse:
    tenant_id = principal.tenant_id

    with tenant_transaction(tenant_id) as cur:
        touch_last_used(cur, principal.api_key_id)
        tenant_quota = quota_mod.load_quota(cur, tenant_id)
        current = quota_mod.current_usage(cur, tenant_quota)

        cur.execute(
            """
            SELECT coalesce(query_class, 'none'),
                   count(*)::int,
                   coalesce(sum(embed_tokens), 0)::int,
                   coalesce(sum(embed_tokens_saved), 0)::int,
                   coalesce(sum(chunks_returned), 0)::int
              FROM usage_events
             WHERE occurred_at > now() - make_interval(secs => %s)
             GROUP BY 1
             ORDER BY 1
            """,
            (window_seconds,),
        )
        rows = cur.fetchall()

    by_class = [
        UsageByClass(
            query_class=row[0],
            requests=row[1],
            embed_tokens=row[2],
            embed_tokens_saved=row[3],
            chunks_returned=row[4],
        )
        for row in rows
    ]
    spent = sum(c.embed_tokens for c in by_class)
    saved = sum(c.embed_tokens_saved for c in by_class)
    counterfactual = spent + saved

    return UsageResponse(
        tenant_id=tenant_id,
        window_seconds=window_seconds,
        requests=sum(c.requests for c in by_class),
        embed_tokens=spent,
        embed_tokens_saved=saved,
        embed_tokens_avoided_pct=(
            round(100.0 * saved / counterfactual, 2) if counterfactual else 0.0
        ),
        by_class=by_class,
        quota_window_seconds=tenant_quota.window_seconds,
        quota_requests_per_window=tenant_quota.max_requests,
        quota_embed_tokens_per_window=tenant_quota.max_embed_tokens,
        quota_requests_used=current.requests,
        quota_embed_tokens_used=current.embed_tokens,
    )
