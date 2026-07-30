-- 001: extensions.
--
-- pgvector supplies the `vector` type and the HNSW index used for dense
-- retrieval. Full-text search needs no extension: `tsvector` is core Postgres.

CREATE EXTENSION IF NOT EXISTS vector;
