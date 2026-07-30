"""Test fixtures.

Unit tests import nothing that touches a socket. Everything database-backed is
marked `integration` and skips with a clear message when no Postgres is
reachable, so `pytest -m "not integration"` is a complete, fast, offline suite.

The embedding backend is forced to `hash` for the whole test session. The
isolation suite is about row visibility, and it must not be able to fail
because a model download was slow. It also makes test 4 -- the crafted
adversarial embedding -- constructible: an attacker who knows the mapping can
aim a vector precisely at another tenant's content, which is a strictly harder
test than a random vector.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

import pytest

os.environ.setdefault("EMBEDDING_BACKEND", "hash")
os.environ.setdefault(
    "DATABASE_URL",
    os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql://rag_app:rag_app_password@localhost:5442/rag_tenant",
    ),
)
os.environ.setdefault(
    "ADMIN_DATABASE_URL",
    os.environ.get(
        "TEST_ADMIN_DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5442/rag_tenant",
    ),
)

TENANT_TABLES = ("usage_events", "chunks", "documents", "api_keys", "tenants")


@dataclass(frozen=True)
class TenantFixture:
    slug: str
    tenant_id: uuid.UUID
    api_key: str
    api_key_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}


def _database_available() -> tuple[bool, str]:
    try:
        import psycopg

        from rag_tenant.config import get_settings

        with psycopg.connect(
            get_settings().admin_database_url, connect_timeout=3
        ) as conn:
            conn.execute("SELECT 1")
        return True, ""
    except Exception as exc:  # pragma: no cover - environment dependent
        return False, str(exc)


@pytest.fixture(scope="session")
def migrated_database():
    ok, error = _database_available()
    if not ok:
        pytest.skip(
            "no Postgres reachable for integration tests "
            f"({error.strip().splitlines()[0] if error else 'unknown'}). "
            "Start it with `docker compose up -d postgres`."
        )

    from rag_tenant.migrate import migrate

    migrate()
    return True


@pytest.fixture()
def admin_conn(migrated_database):
    import psycopg

    from rag_tenant.config import get_settings

    conn = psycopg.connect(get_settings().admin_database_url, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _clean_database(request):
    """Clear tenant data between integration tests.

    Runs as the superuser: the application role holds no DELETE or TRUNCATE
    grant, which is exactly the property migration 005 asserts, so the test
    harness cannot reuse the application's credentials for cleanup.

    `DELETE FROM tenants` rather than `TRUNCATE`. Every other tenant table
    references `tenants` with ON DELETE CASCADE, so one statement clears the
    lot, and DELETE takes row locks where TRUNCATE takes an AccessExclusiveLock
    -- which deadlocks against a pooled connection that is still reading. The
    data volume in these tests makes the performance difference irrelevant.
    """
    if "integration" not in request.keywords:
        yield
        return

    request.getfixturevalue("migrated_database")
    import psycopg

    from rag_tenant.config import get_settings
    from rag_tenant.db import close_pool

    def clear():
        with psycopg.connect(
            get_settings().admin_database_url, autocommit=True
        ) as conn:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute("DELETE FROM tenants")

    clear()
    yield
    # Release application connections before clearing, so nothing is mid-read.
    close_pool()
    clear()


@pytest.fixture()
def make_tenant(admin_conn):
    """Create a tenant with one API key and return the credentials."""

    from rag_tenant.security import generate_api_key

    def _make(slug: str | None = None, **quota) -> TenantFixture:
        slug = slug or f"t{uuid.uuid4().hex[:10]}"
        columns = ["slug", "name"]
        values = [slug, slug]
        for key, value in quota.items():
            columns.append(key)
            values.append(value)
        placeholders = ", ".join(["%s"] * len(values))
        with admin_conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO tenants ({', '.join(columns)})"
                f" VALUES ({placeholders}) RETURNING tenant_id",
                values,
            )
            (tenant_id,) = cur.fetchone()
            full_key, prefix, key_hash = generate_api_key()
            cur.execute(
                "INSERT INTO api_keys (tenant_id, key_hash, key_prefix, name)"
                " VALUES (%s, %s, %s, %s) RETURNING api_key_id",
                (tenant_id, key_hash, prefix, "test"),
            )
            (api_key_id,) = cur.fetchone()
        return TenantFixture(slug, tenant_id, full_key, api_key_id)

    return _make


@pytest.fixture()
def client(migrated_database):
    from fastapi.testclient import TestClient

    from rag_tenant.api import app
    from rag_tenant.db import close_pool

    close_pool()
    with TestClient(app) as test_client:
        yield test_client
    close_pool()


@pytest.fixture()
def app_conn(migrated_database):
    """A raw connection as the unprivileged application role.

    Used by the isolation suite to issue SQL that the API would never issue,
    which is the point: the guarantee has to hold for arbitrary queries, not
    just the ones this codebase happens to write.
    """
    import psycopg

    from rag_tenant.config import get_settings

    conn = psycopg.connect(get_settings().database_url)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()
