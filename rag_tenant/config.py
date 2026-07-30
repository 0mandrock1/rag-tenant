"""Runtime configuration.

Two database URLs, on purpose. `database_url` is the unprivileged role the API
serves traffic as; `admin_database_url` is the superuser that runs migrations
and provisions tenants. Nothing in the request path may use the latter.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- database ---------------------------------------------------------
    database_url: str = (
        "postgresql://rag_app:rag_app_password@localhost:5442/rag_tenant"
    )
    admin_database_url: str = (
        "postgresql://postgres:postgres@localhost:5442/rag_tenant"
    )
    app_role_password: str = "rag_app_password"
    pool_min_size: int = 1
    pool_max_size: int = 8

    # --- embeddings -------------------------------------------------------
    # "fastembed" downloads an ONNX model on first use (~130 MB, CPU only).
    # "hash" is a deterministic offline stand-in with the same dimensionality,
    # used by CI so the isolation suite never depends on a model download.
    embedding_backend: str = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_dim: int = 384
    # Where fastembed keeps the downloaded ONNX model. Empty uses its default.
    embedding_cache_dir: str = ""
    # onnxruntime sizes its thread pool from the number of CPUs it can *see*,
    # which inside a container is the host's core count, not the cgroup quota.
    # Left alone, each uvicorn worker spawns a full-width pool and they thrash
    # against each other. One intra-op thread per worker, with worker count
    # matched to the CPU allocation, measured far better than the default on a
    # 2 vCPU box. See the load-test note in the README.
    embedding_threads: int = 1

    # --- chunking ---------------------------------------------------------
    chunk_size_tokens: int = 220
    chunk_overlap_tokens: int = 40

    # --- retrieval --------------------------------------------------------
    retrieval_top_k: int = 5
    # Candidates pulled from each retrieval arm before fusion.
    retrieval_candidates: int = 20

    # --- generation -------------------------------------------------------
    # Empty means no Anthropic client is constructed and EchoGenerator is used.
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"

    # --- quota ------------------------------------------------------------
    # Per-tenant defaults; the tenants table can override either per tenant.
    default_quota_window_seconds: int = 60
    default_quota_requests: int = 120
    default_quota_embed_tokens: int = 20000


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
