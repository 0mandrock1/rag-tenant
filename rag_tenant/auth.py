"""Bearer token authentication.

The only stage of a request that runs without a tenant context. It resolves a
presented key to a tenant id through `auth.resolve_api_key` (migration 006) and
hands that id to everything downstream, which then runs inside
`tenant_transaction`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from fastapi import Header, HTTPException, status

from .db import untenanted_transaction
from .metrics import AUTH_FAILURES
from .security import hash_api_key, parse_bearer

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    tenant_id: UUID
    api_key_id: UUID


def resolve(credential: str) -> Principal | None:
    key_hash = hash_api_key(credential)
    with untenanted_transaction() as cur:
        cur.execute(
            "SELECT tenant_id, api_key_id FROM auth.resolve_api_key(%s)",
            (key_hash,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return Principal(tenant_id=row[0], api_key_id=row[1])


def require_principal(
    authorization: str | None = Header(default=None),
) -> Principal:
    credential = parse_bearer(authorization)
    if credential is None:
        AUTH_FAILURES.labels(reason="missing_or_malformed").inc()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="expected an 'Authorization: Bearer <api key>' header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    principal = resolve(credential)
    if principal is None:
        # No distinction between "unknown key" and "revoked key" in the
        # response: both are 401 with identical text, so the endpoint cannot be
        # used to probe which keys once existed.
        AUTH_FAILURES.labels(reason="unknown_key").inc()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def touch_last_used(cur, api_key_id: UUID) -> None:
    """Stamp `last_used_at` from inside the tenant transaction.

    rag_app holds a column-level UPDATE grant on this one column, and the RLS
    policy still applies, so a key belonging to another tenant cannot be
    touched even with a valid key id.
    """
    cur.execute(
        "UPDATE api_keys SET last_used_at = now() WHERE api_key_id = %s",
        (api_key_id,),
    )
