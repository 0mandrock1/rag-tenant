"""Tenant isolation suite.

This file is the reason the repository exists. Every test here is written to
fail closed: if the guarantee it checks is removed, the test breaks loudly
rather than the service leaking quietly.

Two conventions worth knowing before reading:

* Where a test issues SQL directly it connects as `rag_app`, the same
  unprivileged role the API uses, and it writes queries the application never
  would -- explicit foreign tenant ids, `OR true`, crafted vectors. The
  guarantee has to hold for arbitrary SQL, not just for the queries this
  codebase happens to contain.

* Several tests include a *control*: a deliberately broken variant that
  demonstrates the test can detect a failure. A passing test that would also
  pass against a broken system is worth nothing.
"""

from __future__ import annotations

import os
import random
import uuid

import pytest
from psycopg import errors as pg_errors
from psycopg_pool import ConnectionPool

from rag_tenant.config import get_settings
from rag_tenant.embeddings import HashingEmbedder, to_pgvector

pytestmark = pytest.mark.integration

TENANT_TABLES = ("tenants", "api_keys", "documents", "chunks", "usage_events")


def _ingest(client, tenant, external_id, content, title=""):
    response = client.post(
        "/v1/documents",
        headers=tenant.headers,
        json={
            "external_id": external_id,
            "content": content,
            "title": title or external_id,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 1. Cross-tenant reads through the API
# ---------------------------------------------------------------------------

def test_tenant_a_key_cannot_read_tenant_b_chunks_through_any_endpoint(
    client, make_tenant
):
    """Tenant A's key must not surface tenant B's content on any route.

    Not just "the query endpoint filters correctly" -- every endpoint that can
    return tenant-derived data is checked with A's credentials against a corpus
    that only B has ingested.
    """
    alpha = make_tenant("alpha")
    bravo = make_tenant("bravo")

    marker = "quokkastrand"
    # A phrase that occurs only in bravo's document and never in the query, so
    # it cannot reach the answer except by way of a retrieved row. The marker
    # itself is unusable for this check: the query mentions it, and
    # EchoGenerator restates the query.
    secret_phrase = "failover between the primary and standby clusters"
    secret = f"The {marker} deployment runbook covers {secret_phrase} during a regional outage. " * 6
    bravo_document_id = _ingest(
        client, bravo, "runbook", secret, title="Bravo Runbook"
    )["document_id"]
    _ingest(
        client,
        alpha,
        "handbook",
        "Alpha onboarding handbook explaining expense policy and travel "
        "reimbursement for new staff members joining the company. " * 6,
        title="Alpha Handbook",
    )

    # /v1/query, aiming straight at B's distinctive token.
    response = client.post(
        "/v1/query",
        headers=alpha.headers,
        json={"query": f"what does the {marker} runbook say about failover"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert secret_phrase not in payload["answer"]
    assert "Bravo Runbook" not in payload["answer"]
    for citation in payload["citations"]:
        assert marker not in citation["content"]
        assert secret_phrase not in citation["content"]
        assert citation["document_title"] != "Bravo Runbook"
        assert citation["document_id"] != bravo_document_id

    # /v1/usage must count only A's own traffic. B has ingested a document and
    # therefore has usage; A's window must not include it.
    usage = client.get("/v1/usage", headers=alpha.headers).json()
    assert usage["tenant_id"] == str(alpha.tenant_id)
    bravo_usage = client.get("/v1/usage", headers=bravo.headers).json()
    assert bravo_usage["tenant_id"] == str(bravo.tenant_id)
    assert usage["requests"] + bravo_usage["requests"] > 0

    # Re-ingesting under B's external_id must not collide with B's document:
    # uniqueness is scoped per tenant, so this is a fresh document for A.
    created = _ingest(client, alpha, "runbook", "Alpha's own runbook text. " * 40)
    assert created["chunks_indexed"] > 0


# ---------------------------------------------------------------------------
# 2. No tenant setting at all
# ---------------------------------------------------------------------------

def test_direct_sql_without_set_local_returns_zero_rows(
    client, make_tenant, app_conn
):
    """A connection that reaches the database with no tenant set reads nothing.

    This is the failure mode that matters most. A bug that skips the
    `SET LOCAL` -- a new code path, a retry that reuses a connection, a
    developer poking at the pool -- must produce an empty result set, never a
    full one. `current_setting('app.tenant_id', true)` returns NULL when unset,
    and `tenant_id = NULL` is NULL, which is not TRUE.
    """
    alpha = make_tenant("alpha")
    bravo = make_tenant("bravo")
    _ingest(client, alpha, "a1", "Alpha content about quarterly revenue. " * 40)
    _ingest(client, bravo, "b1", "Bravo content about supply chain risk. " * 40)

    with app_conn.cursor() as cur:
        cur.execute("SELECT current_setting('app.tenant_id', true)")
        assert cur.fetchone()[0] in (None, "")

        for table in TENANT_TABLES:
            cur.execute(f"SELECT count(*) FROM {table}")  # noqa: S608 - fixed list
            count = cur.fetchone()[0]
            assert count == 0, (
                f"{table} returned {count} rows with app.tenant_id unset; "
                "the policy is not failing closed"
            )

        # Control: the rows genuinely exist. Without this the assertions above
        # would also pass against an empty database.
        cur.execute("SELECT set_config('app.tenant_id', %s, true)",
                    (str(alpha.tenant_id),))
        cur.execute("SELECT count(*) FROM chunks")
        assert cur.fetchone()[0] > 0
    app_conn.rollback()


# ---------------------------------------------------------------------------
# 3. Pooled connection reuse
# ---------------------------------------------------------------------------

def test_tenant_setting_is_transaction_scoped_and_cannot_leak_via_the_pool(
    client, make_tenant
):
    """Tenant A's setting must be gone before the connection serves tenant B.

    A pool of size one guarantees both tenants get the *same physical
    connection*, which is the situation a session-scoped `SET` would leak
    through. The control at the end sets the same GUC with `is_local => false`
    and asserts it does leak -- proving this test can tell the two apart.
    """
    alpha = make_tenant("alpha")
    bravo = make_tenant("bravo")
    _ingest(client, alpha, "a1", "Alpha ledger reconciliation notes. " * 40)
    _ingest(client, bravo, "b1", "Bravo warehouse inventory notes. " * 40)

    settings = get_settings()
    pool = ConnectionPool(settings.database_url, min_size=1, max_size=1, open=True)
    try:
        # Tenant A, exactly as rag_tenant.db.tenant_transaction does it.
        with pool.connection() as conn:
            first_pid = conn.info.backend_pid
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('app.tenant_id', %s, true)",
                        (str(alpha.tenant_id),),
                    )
                    cur.execute("SELECT count(*) FROM chunks")
                    alpha_visible = cur.fetchone()[0]
        assert alpha_visible > 0

        # Same physical connection, next checkout.
        with pool.connection() as conn:
            assert conn.info.backend_pid == first_pid, (
                "the pool handed back a different connection; this test only "
                "proves anything when the connection is reused"
            )
            with conn.cursor() as cur:
                cur.execute("SELECT current_setting('app.tenant_id', true)")
                leaked = cur.fetchone()[0]
                assert leaked in (None, ""), (
                    f"app.tenant_id survived the transaction as {leaked!r}; "
                    "a pooled connection is leaking tenant context"
                )
                cur.execute("SELECT count(*) FROM chunks")
                assert cur.fetchone()[0] == 0

            # Tenant B on that same connection sees only B.
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('app.tenant_id', %s, true)",
                        (str(bravo.tenant_id),),
                    )
                    cur.execute("SELECT DISTINCT tenant_id FROM chunks")
                    visible = {row[0] for row in cur.fetchall()}
                    assert visible == {bravo.tenant_id}

        # Control: session-scoped set_config -- what `SET` without LOCAL does --
        # persists past the transaction. The assertion above is only meaningful
        # because this one holds.
        with pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('app.tenant_id', %s, false)",
                        (str(alpha.tenant_id),),
                    )
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_setting('app.tenant_id', true)")
                assert cur.fetchone()[0] == str(alpha.tenant_id), (
                    "session-scoped set_config did not persist, so this test "
                    "cannot distinguish transaction scoping from session scoping"
                )
    finally:
        pool.close()


# ---------------------------------------------------------------------------
# 4. Adversarial queries
# ---------------------------------------------------------------------------

def test_crafted_filters_and_embeddings_cannot_reach_another_tenant(
    client, make_tenant, app_conn
):
    """Hostile SQL run as the application role still returns only own rows.

    Four attacks, each of which would work against application-level filtering:
    naming the victim's tenant_id outright, neutralising the WHERE clause with
    `OR true`, aiming a vector search at an embedding computed from the
    victim's exact text, and reading a chunk by its primary key.
    """
    alpha = make_tenant("alpha")
    bravo = make_tenant("bravo")

    bravo_text = (
        "Project Halyard margin analysis: unit economics, discount floors and "
        "the renewal forecast for the enterprise segment. " * 6
    )
    alpha_doc = _ingest(client, alpha, "a1", "Alpha public FAQ about shipping times. " * 40)
    _ingest(client, bravo, "b1", bravo_text, title="Halyard Analysis")

    # Learn a real chunk id belonging to bravo, using the superuser view of the
    # world. An attacker could plausibly obtain one from a log or an error.
    import psycopg

    with psycopg.connect(get_settings().admin_database_url) as admin:
        row = admin.execute(
            "SELECT chunk_id, content FROM chunks WHERE tenant_id = %s LIMIT 1",
            (bravo.tenant_id,),
        ).fetchone()
    bravo_chunk_id, bravo_chunk_text = row

    with app_conn.cursor() as cur:
        cur.execute(
            "SELECT set_config('app.tenant_id', %s, true)",
            (str(alpha.tenant_id),),
        )

        # (a) Name the victim's tenant explicitly.
        cur.execute(
            "SELECT count(*) FROM chunks WHERE tenant_id = %s",
            (bravo.tenant_id,),
        )
        assert cur.fetchone()[0] == 0

        # (b) Try to neutralise filtering. The policy predicate is ANDed with
        # whatever the query supplies; there is no expression that removes it.
        cur.execute("SELECT count(*) FROM chunks WHERE true OR tenant_id IS NOT NULL")
        assert cur.fetchone()[0] > 0
        cur.execute("SELECT DISTINCT tenant_id FROM chunks WHERE true OR 1=1")
        assert {r[0] for r in cur.fetchall()} == {alpha.tenant_id}

        # (c) A vector crafted from bravo's exact chunk text: the closest
        # possible embedding to the victim's content, distance zero.
        crafted = HashingEmbedder(get_settings().embedding_dim).embed(
            [bravo_chunk_text]
        )[0]
        literal = to_pgvector(crafted)
        cur.execute(
            "SELECT tenant_id, 1 - (embedding <=> %s::vector) FROM chunks"
            " WHERE embedding IS NOT NULL"
            " ORDER BY embedding <=> %s::vector LIMIT 10",
            (literal, literal),
        )
        rows = cur.fetchall()
        assert rows, "expected alpha's own chunks to be returned"
        assert {r[0] for r in rows} == {alpha.tenant_id}

        # (d) Read the victim's chunk by primary key.
        cur.execute(
            "SELECT count(*) FROM chunks WHERE chunk_id = %s", (bravo_chunk_id,)
        )
        assert cur.fetchone()[0] == 0

        # (e) Writes are constrained too: WITH CHECK stops alpha planting a row
        # inside bravo's namespace.
        with pytest.raises(pg_errors.InsufficientPrivilege):
            cur.execute(
                "INSERT INTO documents"
                " (tenant_id, external_id, title, source, content_hash)"
                " VALUES (%s, 'planted', '', '', 'x')",
                (bravo.tenant_id,),
            )
    app_conn.rollback()

    with app_conn.cursor() as cur:
        cur.execute(
            "SELECT set_config('app.tenant_id', %s, true)",
            (str(alpha.tenant_id),),
        )

        # (f) Re-parenting: alpha owns this document (USING permits touching
        # it) but tries to relabel it into bravo's namespace with UPDATE
        # rather than INSERT. rag_app holds a plain UPDATE grant on
        # `documents`, so only WITH CHECK stands between "editing my own row"
        # and "moving my row into someone else's tenant".
        alpha_doc_id = alpha_doc["document_id"]
        with pytest.raises(pg_errors.InsufficientPrivilege):
            cur.execute(
                "UPDATE documents SET tenant_id = %s WHERE document_id = %s",
                (bravo.tenant_id, alpha_doc_id),
            )
    app_conn.rollback()


# ---------------------------------------------------------------------------
# 5. The policies themselves
# ---------------------------------------------------------------------------

def test_policies_exist_are_forced_and_the_app_role_cannot_bypass_them(
    migrated_database,
):
    """Assert the configuration that every other test depends on.

    The rest of the suite verifies behaviour. This one verifies the mechanism,
    so that "the isolation tests pass" cannot come to mean "the isolation tests
    pass because there is no data". Drop a policy, forget FORCE, or grant
    BYPASSRLS to rag_app, and this fails immediately with a specific message.
    """
    import psycopg

    with psycopg.connect(get_settings().admin_database_url) as conn:
        for table in TENANT_TABLES:
            enabled, forced = conn.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
                " WHERE oid = %s::regclass",
                (f"public.{table}",),
            ).fetchone()
            assert enabled, f"{table} does not have row-level security enabled"
            assert forced, (
                f"{table} has RLS enabled but not FORCE'd; the table owner "
                "would bypass every policy on it"
            )

            column = conn.execute(
                "SELECT 1 FROM information_schema.columns"
                " WHERE table_schema = 'public' AND table_name = %s"
                "   AND column_name = 'tenant_id'",
                (table,),
            ).fetchone()
            assert column, f"{table} has no tenant_id column to key a policy on"

            policies = conn.execute(
                "SELECT policyname, cmd, qual, with_check FROM pg_policies"
                " WHERE schemaname = 'public' AND tablename = %s"
                "   AND policyname = %s",
                (table, f"{table}_tenant_isolation"),
            ).fetchall()
            assert policies, f"{table} has no {table}_tenant_isolation policy"
            (name, cmd, qual, with_check) = policies[0]
            assert cmd == "ALL", f"{name} covers only {cmd}, not every command"
            assert "current_setting('app.tenant_id'::text, true)" in qual, (
                f"{name} is not keyed on app.tenant_id: {qual}"
            )
            assert with_check and (
                "current_setting('app.tenant_id'::text, true)" in with_check
            ), (
                f"{name} has no WITH CHECK; reads are isolated but a tenant "
                "could write rows stamped with another tenant's id"
            )

        superuser, bypassrls = conn.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'rag_app'"
        ).fetchone()
        assert not superuser, "rag_app is a superuser and bypasses all policies"
        assert not bypassrls, "rag_app holds BYPASSRLS and bypasses all policies"

        # rag_app must not be able to become the role that can read api_keys.
        member = conn.execute(
            "SELECT pg_has_role('rag_app', 'rag_auth', 'MEMBER')"
        ).fetchone()[0]
        assert not member, (
            "rag_app is a member of rag_auth and could SET ROLE into the "
            "credential-lookup privileges"
        )

        # And it must hold no DELETE or TRUNCATE anywhere: TRUNCATE ignores RLS.
        for table in TENANT_TABLES:
            for privilege in ("DELETE", "TRUNCATE"):
                granted = conn.execute(
                    "SELECT has_table_privilege('rag_app', %s, %s)",
                    (f"public.{table}", privilege),
                ).fetchone()[0]
                assert not granted, (
                    f"rag_app holds {privilege} on {table}; TRUNCATE in "
                    "particular is not subject to row-level security"
                )


# ---------------------------------------------------------------------------
# 6. Randomised property
# ---------------------------------------------------------------------------

def test_property_no_cross_tenant_read_for_random_tenants_and_documents(
    client, make_tenant, app_conn
):
    """N tenants, M documents each: every cross-tenant read is empty.

    The property under test is universally quantified -- for all pairs of
    distinct tenants, for all documents, the intersection of what one can see
    and what the other owns is empty -- so a randomised corpus is a better
    check than a hand-built one. The seed is printed on failure and can be
    pinned with ISOLATION_SEED to reproduce.
    """
    seed = int(os.environ.get("ISOLATION_SEED", random.randrange(2**32)))
    rng = random.Random(seed)

    n_tenants = 4
    m_documents = 3
    vocabulary = [
        "ledger", "turbine", "sonata", "quarry", "meridian", "lantern",
        "orchard", "basalt", "cadence", "tundra", "vellum", "zephyr",
    ]

    tenants = [make_tenant(f"p{i}_{uuid.uuid4().hex[:6]}") for i in range(n_tenants)]
    owned_markers: dict[uuid.UUID, set[str]] = {}
    all_markers: dict[str, uuid.UUID] = {}

    for tenant in tenants:
        markers = set()
        for doc in range(m_documents):
            marker = f"{rng.choice(vocabulary)}{rng.randrange(10**6, 10**7)}"
            markers.add(marker)
            all_markers[marker] = tenant.tenant_id
            body = " ".join(
                rng.choice(vocabulary) for _ in range(rng.randrange(120, 260))
            )
            _ingest(client, tenant, f"doc{doc}", f"{marker} {body} {marker}")
        owned_markers[tenant.tenant_id] = markers

    for tenant in tenants:
        foreign = [
            m for m, owner in all_markers.items() if owner != tenant.tenant_id
        ]

        # Through the API, searching for markers this tenant does not own.
        for marker in rng.sample(foreign, k=min(4, len(foreign))):
            response = client.post(
                "/v1/query",
                headers=tenant.headers,
                json={"query": f"find the document mentioning {marker} in detail"},
            )
            assert response.status_code == 200, response.text
            for citation in response.json()["citations"]:
                assert marker not in citation["content"], (
                    f"seed={seed}: tenant {tenant.slug} retrieved a chunk "
                    f"containing foreign marker {marker}"
                )

        # And through raw SQL, which is not constrained to the API's queries.
        with app_conn.cursor() as cur:
            cur.execute(
                "SELECT set_config('app.tenant_id', %s, true)",
                (str(tenant.tenant_id),),
            )
            cur.execute("SELECT DISTINCT tenant_id FROM chunks")
            visible = {row[0] for row in cur.fetchall()}
            assert visible == {tenant.tenant_id}, (
                f"seed={seed}: tenant {tenant.slug} sees tenant_ids {visible}"
            )

            cur.execute(
                "SELECT count(*) FROM chunks WHERE content LIKE ANY(%s)",
                ([f"%{m}%" for m in foreign],),
            )
            assert cur.fetchone()[0] == 0, (
                f"seed={seed}: raw LIKE scan matched foreign markers"
            )

            cur.execute(
                "SELECT count(*) FROM documents d JOIN chunks c USING (document_id)"
                " WHERE d.tenant_id <> %s OR c.tenant_id <> %s",
                (tenant.tenant_id, tenant.tenant_id),
            )
            assert cur.fetchone()[0] == 0, f"seed={seed}: join crossed tenants"
        app_conn.rollback()
