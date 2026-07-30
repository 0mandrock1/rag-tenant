-- 003: tables.
--
-- Every tenant-scoped table carries a `tenant_id` column with exactly that
-- name, including `tenants` itself (its primary key is named `tenant_id`
-- rather than `id`). That uniformity is not cosmetic: it lets every policy in
-- 004 use a byte-identical predicate, which in turn lets the test suite assert
-- on the predicate text.

CREATE TABLE IF NOT EXISTS tenants (
    tenant_id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug                            text        NOT NULL UNIQUE,
    name                            text        NOT NULL,
    -- Retrieval quota, enforced per rolling window. See rag_tenant/quota.py.
    quota_window_seconds            integer     NOT NULL DEFAULT 60,
    quota_requests_per_window       integer     NOT NULL DEFAULT 120,
    quota_embed_tokens_per_window   integer     NOT NULL DEFAULT 20000,
    created_at                      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
    api_key_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid        NOT NULL REFERENCES tenants (tenant_id) ON DELETE CASCADE,
    -- SHA-256 of the presented key, hex encoded. The key itself is 32 bytes of
    -- CSPRNG output, so it has no guessable structure and needs no password
    -- KDF; a single SHA-256 leaves nothing to brute force. Storing a slow hash
    -- here would only add latency to every request.
    key_hash     text        NOT NULL UNIQUE,
    -- Non-secret leading fragment, for showing the operator which key is which.
    key_prefix   text        NOT NULL,
    name         text        NOT NULL DEFAULT '',
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz,
    revoked_at   timestamptz
);

CREATE INDEX IF NOT EXISTS api_keys_tenant_idx ON api_keys (tenant_id);

CREATE TABLE IF NOT EXISTS documents (
    document_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid        NOT NULL REFERENCES tenants (tenant_id) ON DELETE CASCADE,
    external_id  text        NOT NULL,
    title        text        NOT NULL DEFAULT '',
    source       text        NOT NULL DEFAULT '',
    content_hash text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    -- Uniqueness is per tenant, never global: two tenants may legitimately use
    -- the same external identifier for unrelated documents.
    UNIQUE (tenant_id, external_id)
);

CREATE INDEX IF NOT EXISTS documents_tenant_idx ON documents (tenant_id);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid        NOT NULL REFERENCES tenants (tenant_id) ON DELETE CASCADE,
    document_id uuid        NOT NULL REFERENCES documents (document_id) ON DELETE CASCADE,
    ordinal     integer     NOT NULL,
    content     text        NOT NULL,
    token_count integer     NOT NULL DEFAULT 0,
    embedding   vector(384),
    tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, content)) STORED,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (document_id, ordinal)
);

CREATE INDEX IF NOT EXISTS chunks_tenant_idx ON chunks (tenant_id);
CREATE INDEX IF NOT EXISTS chunks_tsv_idx ON chunks USING gin (tsv);

-- HNSW over cosine distance. The index is not a security boundary: RLS is
-- applied after the index scan produces candidate rows, so a cross-tenant
-- neighbour can be *visited* but never returned. Recall for a tenant with few
-- rows in a large shared index is the reason `chunks_tenant_idx` also exists
-- -- the planner will prefer the plain index scan when a tenant is small.
CREATE INDEX IF NOT EXISTS chunks_embedding_idx
    ON chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS usage_events (
    usage_event_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid        NOT NULL REFERENCES tenants (tenant_id) ON DELETE CASCADE,
    occurred_at     timestamptz NOT NULL DEFAULT now(),
    route           text        NOT NULL,
    query_class     text,
    retrieval_used  boolean     NOT NULL DEFAULT false,
    chunks_returned integer     NOT NULL DEFAULT 0,
    embed_calls     integer     NOT NULL DEFAULT 0,
    embed_tokens    integer     NOT NULL DEFAULT 0,
    -- Tokens the router declined to embed: what a naive always-embed pipeline
    -- would have spent on this request.
    embed_tokens_saved integer  NOT NULL DEFAULT 0,
    latency_ms      integer     NOT NULL DEFAULT 0,
    status_code     integer     NOT NULL DEFAULT 200
);

CREATE INDEX IF NOT EXISTS usage_events_tenant_time_idx
    ON usage_events (tenant_id, occurred_at DESC);
