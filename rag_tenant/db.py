"""Connection pooling and the tenant-scoped transaction.

The single most important function in this module is `tenant_transaction`.
Every read or write the API performs on tenant data goes through it, and it
does exactly two things that matter:

1.  It opens an explicit transaction.
2.  Inside that transaction it calls `set_config('app.tenant_id', ..., true)`.

The third argument to `set_config` is `is_local`. It makes the setting live
until the transaction ends and then revert -- it is the function form of
`SET LOCAL`, and unlike `SET LOCAL` it accepts a bound parameter, so the tenant
id is never interpolated into SQL text.

Transaction scoping is what makes this safe under connection pooling. A plain
`SET` would persist on the physical connection after it returned to the pool,
and the next checkout -- a different tenant -- would inherit it. That is a real
and quiet cross-tenant read. With `is_local => true` the setting is gone by the
time the connection is reusable, and a connection that somehow issues a query
outside a tenant transaction sees `app.tenant_id` unset, which the policies in
migration 004 translate to zero rows.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import psycopg
from psycopg_pool import ConnectionPool

from .config import get_settings

log = logging.getLogger(__name__)

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    """Return the process-wide pool, opening it on first use."""
    global _pool
    if _pool is None:
        settings = get_settings()
        _pool = ConnectionPool(
            conninfo=settings.database_url,
            min_size=settings.pool_min_size,
            max_size=settings.pool_max_size,
            open=True,
            # Reset is belt-and-braces: transaction-scoped settings already
            # revert on commit or rollback. It costs one round trip and closes
            # the door on any session state a future change might introduce.
            reset=_reset_connection,
            name="rag_tenant",
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def _reset_connection(conn: psycopg.Connection) -> None:
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("RESET ALL")
    conn.commit()


@contextmanager
def tenant_transaction(tenant_id: UUID | str) -> Iterator[psycopg.Cursor]:
    """Yield a cursor bound to one tenant for the life of one transaction.

    The caller gets a cursor, not a connection, so there is no obvious handle
    to reach around the transaction with.
    """
    pool = get_pool()
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.tenant_id', %s, true)",
                    (str(tenant_id),),
                )
                yield cur


@contextmanager
def untenanted_transaction() -> Iterator[psycopg.Cursor]:
    """A transaction on the application role with no tenant set.

    Used only for API key resolution, which necessarily happens before a tenant
    is known and which reads nothing but the SECURITY DEFINER function in
    migration 006. Any tenant table queried from here returns zero rows.
    """
    pool = get_pool()
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                yield cur


@contextmanager
def admin_connection(autocommit: bool = True) -> Iterator[psycopg.Connection]:
    """Connect as the migration superuser.

    Superusers bypass RLS. This exists for migrations and tenant provisioning
    and must never be reachable from a request handler.
    """
    settings = get_settings()
    conn = psycopg.connect(settings.admin_database_url, autocommit=autocommit)
    try:
        yield conn
    finally:
        conn.close()


def fetch_all(cur: psycopg.Cursor, sql: str, params: Any = None) -> list[tuple]:
    cur.execute(sql, params)
    return cur.fetchall()
