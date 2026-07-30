"""Per-tenant rate and embedding-token quota.

Counters are derived from `usage_events` rather than kept in Redis or in
process memory. Three reasons, in order of weight:

1.  `usage_events` is under the same RLS policy as everything else, so the
    quota read for tenant A physically cannot see tenant B's traffic. A shared
    Redis keyspace would put tenant separation back into application code --
    into a key prefix -- which is the pattern this repository exists to argue
    against.
2.  It is one fewer service to run, and the box has 3 GB of RAM.
3.  The numbers behind a 429 and the numbers on `GET /v1/usage` are then the
    same numbers, and cannot drift.

The cost is a small aggregate query per request. The index
`usage_events (tenant_id, occurred_at DESC)` keeps it to a bounded index scan
over one window. At a scale where that stops being true, the honest fix is a
counter cache, not a different security model.

Refused requests are recorded but do not themselves consume quota
(`status_code < 400` in the aggregate). Otherwise a client that kept retrying
would keep pushing its own recovery further away, and a burst of 429s would
extend the penalty long past the window the operator configured.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import psycopg


@dataclass(frozen=True)
class TenantQuota:
    window_seconds: int
    max_requests: int
    max_embed_tokens: int


@dataclass(frozen=True)
class QuotaUsage:
    requests: int
    embed_tokens: int
    # Seconds until the oldest event in the window expires; None if the window
    # is empty.
    seconds_until_relief: int | None


@dataclass(frozen=True)
class QuotaVerdict:
    allowed: bool
    retry_after: int
    detail: str
    limit_name: str = ""


def load_quota(cur: psycopg.Cursor, tenant_id: UUID) -> TenantQuota:
    """Read the tenant's own limits.

    Note the absence of a `WHERE tenant_id = ...` clause. The policy supplies
    it. If the policy were dropped this query would return every tenant's row
    and the `fetchone` below would silently pick an arbitrary one -- which is
    precisely the failure `tests/test_isolation.py::test_policies_exist_and_are_forced`
    exists to catch before it can happen.
    """
    cur.execute(
        "SELECT quota_window_seconds, quota_requests_per_window,"
        "       quota_embed_tokens_per_window"
        "  FROM tenants"
    )
    row = cur.fetchone()
    if row is None:
        raise LookupError(f"no visible tenant row for {tenant_id}")
    return TenantQuota(*row)


def current_usage(cur: psycopg.Cursor, quota: TenantQuota) -> QuotaUsage:
    cur.execute(
        """
        SELECT count(*)::int,
               coalesce(sum(embed_tokens), 0)::int,
               min(occurred_at)
          FROM usage_events
         WHERE occurred_at > now() - make_interval(secs => %s)
           AND status_code < 400
        """,
        (quota.window_seconds,),
    )
    requests, embed_tokens, oldest = cur.fetchone()

    relief = None
    if oldest is not None:
        cur.execute(
            "SELECT greatest(0, ceil(extract(epoch from"
            " (%s + make_interval(secs => %s)) - now())))::int",
            (oldest, quota.window_seconds),
        )
        (relief,) = cur.fetchone()
    return QuotaUsage(requests, embed_tokens, relief)


def check(
    cur: psycopg.Cursor,
    tenant_id: UUID,
    projected_embed_tokens: int,
) -> tuple[QuotaVerdict, TenantQuota, QuotaUsage]:
    """Decide whether a request may proceed.

    `projected_embed_tokens` is what this request would spend if it ran, so a
    request is refused before the embedding is computed rather than after.
    """
    quota = load_quota(cur, tenant_id)
    usage = current_usage(cur, quota)
    retry_after = usage.seconds_until_relief or quota.window_seconds

    if usage.requests >= quota.max_requests:
        return (
            QuotaVerdict(
                allowed=False,
                retry_after=retry_after,
                detail=(
                    f"request quota exhausted: {usage.requests}/"
                    f"{quota.max_requests} in the last "
                    f"{quota.window_seconds}s"
                ),
                limit_name="requests",
            ),
            quota,
            usage,
        )

    projected = usage.embed_tokens + projected_embed_tokens
    if projected_embed_tokens > 0 and projected > quota.max_embed_tokens:
        return (
            QuotaVerdict(
                allowed=False,
                retry_after=retry_after,
                detail=(
                    f"embedding token quota exhausted: {usage.embed_tokens}"
                    f"+{projected_embed_tokens} would exceed "
                    f"{quota.max_embed_tokens} in the last "
                    f"{quota.window_seconds}s"
                ),
                limit_name="embed_tokens",
            ),
            quota,
            usage,
        )

    return QuotaVerdict(allowed=True, retry_after=0, detail=""), quota, usage
