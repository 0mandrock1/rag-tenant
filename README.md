# rag-tenant

A multi-tenant retrieval-augmented generation service where tenant isolation is
enforced by Postgres row-level security rather than by application code.

The claim this repository is built to support is narrow and testable: **if a
future change drops a policy, misconfigures a role, or forgets a filter, the
test suite fails rather than the service leaking.** Isolation is not something
the Python is trusted to get right on every query. There is no
`WHERE tenant_id = ...` anywhere in `rag_tenant/`, and a unit test asserts that
there never is.

The headline artifact is [`tests/test_isolation.py`](tests/test_isolation.py).
The API is the supporting cast.

---

## Contents

- [The argument](#the-argument)
- [Quick start](#quick-start)
- [How isolation is enforced](#how-isolation-is-enforced)
- [Threat model](#threat-model)
- [Isolation guarantees, and their limits](#isolation-guarantees-and-their-limits)
- [The isolation test suite](#the-isolation-test-suite)
- [API](#api)
- [Retrieval router](#retrieval-router)
- [Load test](#load-test)
- [Repository layout](#repository-layout)
- [Design notes](#design-notes)

---

## The argument

The usual way to build a multi-tenant RAG service is to put `tenant_id` in the
`WHERE` clause of every query, or to let an ORM do it through a scoped session.
This works until it does not. The failure mode is a single query that forgets,
in a codebase with four hundred of them, and the symptom is one customer
reading another customer's documents. Nothing crashes. Nothing is logged. Code
review is the only control, and code review is a control that degrades under
deadline.

The alternative is to move the constraint into the database, where it applies
to every statement the application can issue, including the ones nobody
reviewed and the ones that do not exist yet:

- Tenant-scoped tables carry `tenant_id` and have `ENABLE ROW LEVEL SECURITY`
  with `FORCE`.
- Each has one policy, keyed on `current_setting('app.tenant_id', true)`,
  covering `ALL` commands with both `USING` and `WITH CHECK`.
- The application connects as a role that is not a superuser and does not hold
  `BYPASSRLS`. This is the whole point: RLS is skipped only for superusers, for
  roles with `BYPASSRLS`, and for a table's owner when the table is not
  `FORCE`d. The application role is none of the three, so the policy predicate
  is appended to every statement it issues by the query rewriter. There is no
  application-level way to opt out.
- Each request sets `app.tenant_id` transaction-locally inside an explicit
  transaction, so a pooled connection cannot carry one tenant's setting into
  the next tenant's request.
- A request that somehow reaches the database with no setting reads **zero
  rows**, not all of them.

Because the application does no filtering of its own, dropping a policy does
not degrade quietly. It breaks the tests immediately, which is
[demonstrated below](#the-tests-actually-fail).

---

## Quick start

Requires Docker with Compose. The stack uses its own project name and a
non-default host port (5442), so it will not collide with an existing Postgres.

```bash
cp .env.example .env
docker compose up -d --build

curl -s localhost:8080/healthz
# {"status":"ok"}
```

Migrations are applied by the API container's entrypoint before uvicorn starts.

Provision a tenant and mint a key. Both are operator actions, deliberately
unavailable to the running service:

```bash
docker compose exec api python -m rag_tenant.cli create-tenant acme --name "Acme Corp"
docker compose exec api python -m rag_tenant.cli create-key acme --name demo
# api_key_id: 6b1e...
# key:        rt_fLBHpkxD_...
```

Index a document and ask a question:

```bash
export KEY=rt_...

curl -s -X POST localhost:8080/v1/documents \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"external_id":"runbook","title":"Failover Runbook",
       "content":"When the primary database cluster becomes unreachable, the
       on-call engineer promotes the standby replica in the secondary region.
       Promotion fences the old primary first to avoid a split brain."}'

curl -s -X POST localhost:8080/v1/query \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query":"how does the on-call engineer promote a standby replica"}'
```

```json
{
  "answer": "Answering '...' from 1 retrieved passage(s):\n[1] Failover Runbook (chunk 0): ...",
  "generator": "echo",
  "routing": {
    "query_class": "hybrid",
    "reason": "natural-language query with enough context to warrant dense retrieval fused with full-text",
    "embed_tokens": 14,
    "embed_tokens_saved": 0
  },
  "citations": [{"index": 1, "document_title": "Failover Runbook", "matched_by": ["lexical", "vector"], "...": "..."}],
  "latency_ms": 46
}
```

No LLM API key is required. The default generator is deterministic and
extractive; see [Answer generation](#answer-generation).

### Running the tests

```bash
pip install -r requirements-dev.txt

pytest -m "not integration"    # unit suite, no database needed
docker compose up -d postgres
pytest -m integration          # the isolation suite
```

> The integration suite clears every tenant in the database it is pointed at,
> between each test. Point it at a scratch database. `TEST_DATABASE_URL` and
> `TEST_ADMIN_DATABASE_URL` override the target.

---

## How isolation is enforced

### The role split

Three roles, defined in [`migrations/002_roles.sql`](migrations/002_roles.sql):

| Role | Logs in | Purpose | Why it is separate |
| --- | --- | --- | --- |
| `postgres` | yes | Migrations, tenant provisioning | Superuser, so it bypasses RLS unconditionally. Never serves API traffic. |
| `rag_app` | yes | Every API request | `NOSUPERUSER`, `NOBYPASSRLS`. Cannot escape a policy. Holds no `INSERT` on `tenants` or `api_keys`, and no `DELETE` or `TRUNCATE` anywhere. |
| `rag_auth` | no | Owns the API key lookup function | Exists so the one query that must run before a tenant is known is confined to a single `SECURITY DEFINER` function. `rag_app` is not a member and cannot `SET ROLE` into it. |

`rag_app`'s privileges are deliberately thin
([`005_grants.sql`](migrations/005_grants.sql)). RLS decides *which rows*;
grants decide *which verbs*. A policy cannot stop the application deleting rows
it is allowed to see, so the application is simply never granted `DELETE`.
`TRUNCATE` is withheld for a sharper reason: **`TRUNCATE` is not subject to
row-level security at all**, which would make it a one-statement cross-tenant
data-loss primitive.

### The policy

Every tenant-scoped table gets the same predicate, written out in full
([`004_rls.sql`](migrations/004_rls.sql)):

```sql
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks FORCE  ROW LEVEL SECURITY;

CREATE POLICY chunks_tenant_isolation ON chunks
    FOR ALL
    USING      (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
```

Three details carry weight:

- **`FORCE`** removes the table-owner exemption. Without it, anything running
  as the schema owner sees every tenant's rows.
- **The `true` in `current_setting`** makes a missing setting return `NULL`
  instead of raising, and `nullif(..., '')` maps the empty string to `NULL` as
  well. `tenant_id = NULL` evaluates to `NULL`, which is not `TRUE`, so the
  row is filtered out. **The failure mode is an empty result set, never a full
  table.**
- **`WITH CHECK`** applies the same predicate to writes. Read isolation without
  write isolation would let one tenant plant rows inside another's namespace.

The predicate is repeated on all five tables rather than wrapped in a helper
function. A helper would read better, but it would hide the expression behind
an identifier in `pg_policies.qual`, and the test suite asserts on that text.

### Per-request tenant binding

[`rag_tenant/db.py`](rag_tenant/db.py):

```python
with pool.connection() as conn:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),)
            )
            yield cur
```

The third argument to `set_config` is `is_local`. It is the function form of
`SET LOCAL`, with the advantage that it accepts a bound parameter, so the
tenant id never reaches the database as SQL text.

Transaction scoping is what makes this safe under pooling. A plain `SET` would
persist on the physical connection after it returned to the pool, and the next
checkout — a different tenant — would inherit it. That is a real, silent
cross-tenant read, and
`test_tenant_setting_is_transaction_scoped_and_cannot_leak_via_the_pool` exists
specifically to catch it, including a control that proves the test can tell
session scoping and transaction scoping apart.

The caller receives a cursor rather than a connection, so there is no obvious
handle with which to reach around the transaction.

### The one exception, and how it is contained

Authentication is circular: to apply a tenant policy you need a tenant, and to
learn the tenant you must read `api_keys`. Something has to read that table
before `app.tenant_id` is set.

Rather than granting the application a general escape hatch, the exception is
confined to one function
([`006_auth_lookup.sql`](migrations/006_auth_lookup.sql)):

```sql
CREATE POLICY api_keys_auth_lookup ON api_keys FOR SELECT TO rag_auth USING (true);

CREATE FUNCTION auth.resolve_api_key(p_key_hash text)
    RETURNS TABLE (tenant_id uuid, api_key_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = public, pg_temp
AS $$
    SELECT k.tenant_id, k.api_key_id FROM public.api_keys k
    WHERE k.key_hash = p_key_hash AND k.revoked_at IS NULL
$$;
```

`SECURITY DEFINER` makes the function run as its owner, `rag_auth`, and the
policy above admits exactly that role. `rag_auth` cannot log in and is not
granted to `rag_app`, so the only way to reach its privileges is to call this
function — which takes a key hash and returns a tenant id. It cannot enumerate,
cannot filter, and cannot project the hash back out. A caller must already
possess the key, so the function reveals nothing the caller did not already
have. `search_path` is pinned, because a `SECURITY DEFINER` function with a
caller-controlled `search_path` is a privilege-escalation bug.

---

## Threat model

**In scope.** These are the failures the design is built to survive.

| Threat | Control |
| --- | --- |
| A query is written without a tenant filter | RLS supplies the predicate; the application never writes one. |
| A new endpoint forgets to scope its reads | Same. Scoping is not a per-endpoint responsibility. |
| A pooled connection carries a previous tenant's context | `set_config(..., is_local => true)` inside an explicit transaction; the pool also issues `RESET ALL` on return. |
| A code path reaches the database with no tenant bound | Policy evaluates to `NULL`; zero rows returned. |
| A caller supplies another tenant's document, chunk or tenant id | The id is simply not visible; predicates are ANDed with the policy and no expression removes it. |
| A caller crafts an embedding to collide with another tenant's content | Vector search is filtered by RLS after the index scan. Distance zero to a foreign row still returns nothing. |
| A caller writes a row stamped with another tenant's id | `WITH CHECK` rejects it with `InsufficientPrivilege`. |
| A stolen API key | Scoped to one tenant and revocable; the key is stored only as a SHA-256 digest. |
| A compromised application process mints itself a credential | `rag_app` holds no `INSERT` on `tenants` or `api_keys`. Provisioning is an out-of-band operator action. |
| Cross-tenant data destruction | No `DELETE` grant; no `TRUNCATE` grant, which matters because `TRUNCATE` ignores RLS. |
| `/metrics` leaking tenant activity | No metric carries a tenant label. Per-tenant figures are on `GET /v1/usage`, behind a key and behind RLS. |

**Explicitly out of scope.** Stated plainly because a threat model that claims
everything is worthless.

- **A fully compromised application process.** `rag_app` is trusted to set
  `app.tenant_id` honestly. An attacker with arbitrary code execution inside
  the API process can set it to any tenant id. RLS defends against *bugs in
  query construction*, which is the common failure, not against an attacker who
  already owns the process. Containing that requires per-tenant credentials or
  a trusted proxy that issues the `SET`, and both were out of scope here.
- **Compromise of the migration superuser.** Superusers bypass RLS by
  definition. Protecting those credentials is an operational problem, not one
  this schema can solve.
- **Side channels.** Timing, index statistics, `EXPLAIN` costs and error
  message differences are not analysed. A determined attacker may be able to
  infer that *some* row exists without reading it.
- **Denial of service.** The per-tenant quota is a cost gate, not a defence.
  It bounds one tenant's spend; it does not stop a distributed flood.
- **Content-level leakage through a shared generator.** Not applicable to the
  default `EchoGenerator`, which is purely extractive. An LLM backend
  introduces prompt-injection and cross-request caching questions this
  repository does not address.
- **Encryption at rest, key rotation, audit log integrity.** Not implemented.

---

## Isolation guarantees, and their limits

What is actually guaranteed, in precise terms:

1. For any SQL statement issued by `rag_app` against `tenants`, `api_keys`,
   `documents`, `chunks` or `usage_events`, only rows whose `tenant_id` equals
   the current transaction's `app.tenant_id` are visible, and only such rows
   may be written. This holds for arbitrary SQL, not merely the queries in this
   codebase — the test suite verifies it with hand-written hostile queries.
2. If `app.tenant_id` is unset or empty, zero rows are visible.
3. The setting does not outlive its transaction, so connection reuse cannot
   carry it between tenants.
4. `rag_app` cannot escalate: not a superuser, no `BYPASSRLS`, not a member of
   `rag_auth`, no `CREATE` on `public`.

The limits, equally precisely:

- The guarantee is over **row visibility to the `rag_app` role**. It says
  nothing about what a superuser sees, and nothing about what the application
  process does with rows once it has legitimately read them.
- It depends on the application binding the *correct* tenant. RLS enforces
  "one tenant per transaction"; it cannot tell you the binding was the right
  one. That link — API key to tenant id — is application code, it is small, and
  it lives in [`rag_tenant/auth.py`](rag_tenant/auth.py).
- `api_keys` has a second policy admitting `rag_auth`. That is a real widening
  of the surface, bounded by the reasoning in
  [the section above](#the-one-exception-and-how-it-is-contained).
- Vector and full-text indexes are shared across tenants. Rows belonging to
  other tenants are *visited* during an index scan and then filtered. This is
  correct but has a consequence worth stating: recall for a small tenant in a
  large shared HNSW index can degrade, because the approximate search may
  return `ef_search` candidates that are mostly filtered away. A per-tenant
  partitioned index would fix the recall problem and is the obvious next step
  at scale; it is not a security fix, because security is already handled.
- The quota is derived from `usage_events` rather than a shared counter store,
  so it is exactly as isolated as everything else — but it is also
  approximate under concurrency, since two simultaneous requests can both read
  a count below the limit.

---

## The isolation test suite

Six named tests, each written to fail closed. Several carry a *control*: a
deliberately broken variant asserting that the test could detect a failure. A
test that would also pass against a broken system is worth nothing.

```
$ pytest tests/test_isolation.py -m integration -v
============================= test session starts ==============================
collecting ... collected 6 items

tests/test_isolation.py::test_tenant_a_key_cannot_read_tenant_b_chunks_through_any_endpoint PASSED [ 16%]
tests/test_isolation.py::test_direct_sql_without_set_local_returns_zero_rows PASSED [ 33%]
tests/test_isolation.py::test_tenant_setting_is_transaction_scoped_and_cannot_leak_via_the_pool PASSED [ 50%]
tests/test_isolation.py::test_crafted_filters_and_embeddings_cannot_reach_another_tenant PASSED [ 66%]
tests/test_isolation.py::test_policies_exist_are_forced_and_the_app_role_cannot_bypass_them PASSED [ 83%]
tests/test_isolation.py::test_property_no_cross_tenant_read_for_random_tenants_and_documents PASSED [100%]

============================== 6 passed in 3.25s ===============================
```

What each one does:

1. **`test_tenant_a_key_cannot_read_tenant_b_chunks_through_any_endpoint`** —
   tenant B ingests a document with a distinctive marker; tenant A queries for
   that marker through `/v1/query` and checks both the answer and every
   citation, then checks `/v1/usage` reports only its own traffic. It also
   confirms that A can reuse B's `external_id`, since document identity is
   scoped per tenant.

2. **`test_direct_sql_without_set_local_returns_zero_rows`** — opens a raw
   connection as `rag_app` with no tenant bound and counts all five tables.
   Every count must be zero. The control then binds a tenant on the same
   connection and asserts the rows do exist, so the test cannot pass merely
   because the database is empty.

3. **`test_tenant_setting_is_transaction_scoped_and_cannot_leak_via_the_pool`**
   — forces a pool of size one so both tenants provably get the same backend
   PID, runs tenant A's transaction, then asserts on the next checkout that
   `app.tenant_id` is gone and that a query returns nothing. The control repeats
   the sequence with `is_local => false` and asserts the setting *does* leak,
   proving the test distinguishes session scoping from transaction scoping.

4. **`test_crafted_filters_and_embeddings_cannot_reach_another_tenant`** — five
   attacks that would each work against application-level filtering: naming the
   victim's `tenant_id` outright; `WHERE true OR 1=1`; a vector computed from
   the victim's exact chunk text, which is the closest possible embedding to
   their content; reading a chunk by primary key; and an `INSERT` stamped with
   the victim's `tenant_id`, which must raise `InsufficientPrivilege`.

5. **`test_policies_exist_are_forced_and_the_app_role_cannot_bypass_them`** —
   asserts the mechanism rather than the behaviour, so that "the isolation
   tests pass" can never come to mean "the isolation tests pass because there
   is no data". It checks `relrowsecurity` and `relforcerowsecurity` on all
   five tables, that each has a `tenant_id` column, that each policy covers
   `ALL` with a `qual` and a `with_check` containing
   `current_setting('app.tenant_id'::text, true)`, that `rag_app` is neither
   superuser nor `BYPASSRLS` nor a member of `rag_auth`, and that it holds
   neither `DELETE` nor `TRUNCATE` on any tenant table.

6. **`test_property_no_cross_tenant_read_for_random_tenants_and_documents`** —
   four tenants, three documents each, randomised markers and bodies. Every
   tenant then searches for markers it does not own, through the API and
   through raw SQL (`DISTINCT tenant_id`, a `LIKE ANY` scan over foreign
   markers, and a join asserted to cross no tenant boundary). The seed is
   printed on failure and can be pinned with `ISOLATION_SEED`.

### The tests actually fail

Verified by mutating the live schema and re-running the suite:

| Mutation | Result |
| --- | --- |
| `DROP POLICY chunks_tenant_isolation ON chunks` | **6 of 6 failed** |
| `ALTER ROLE rag_app BYPASSRLS` | **6 of 6 failed** |
| `ALTER TABLE chunks NO FORCE ROW LEVEL SECURITY` | **1 of 6 failed**, with the explicit message `chunks has RLS enabled but not FORCE'd; the table owner would bypass every policy on it` |

Dropping the policy fails every test because a table with RLS enabled and no
policy denies by default — the deny direction. Granting `BYPASSRLS` fails every
test in the *leak* direction, which is the one that matters.

Removing `FORCE` is the interesting case, and the reason test 5 exists. Only one
test notices, because `rag_app` is not the owner of `chunks`: its behaviour is
unchanged, so every behavioural test still passes. The hole opens for anything
that reaches the database *as the owner* — a migration, a maintenance script, a
future service that reuses the admin credential — and no amount of black-box
testing from the application's perspective would reveal it. That is precisely
why one test asserts the mechanism rather than the behaviour.

The unit suite adds static guards that need no database: that migrations are
numbered contiguously, that every tenant table is `FORCE`d and has a policy,
that the predicate appears in both `USING` and `WITH CHECK` of every
`CREATE POLICY` statement, that no `GRANT` confers `DELETE` or `TRUNCATE`, and
that no executable string literal in `rag_tenant/` contains a
`WHERE ... tenant_id =` filter. The last one parses each module with `ast` and
skips docstrings, so the prose explaining the rule does not trip it.

---

## API

Authentication is `Authorization: Bearer <api key>` on every `/v1` route. The
key is SHA-256 hashed and resolved to a tenant through
`auth.resolve_api_key`. Unknown and revoked keys return an identical `401`, so
the endpoint cannot be used to probe which keys once existed.

| Route | Purpose |
| --- | --- |
| `POST /v1/documents` | Ingest: chunk, embed, index. `201` on success, `409` if the `external_id` exists with different content, `200` with `already_indexed: true` on an identical replay. |
| `POST /v1/query` | Route, retrieve, generate. Returns the answer, the routing decision and its rationale, and citations tagged with which retrieval arm matched. |
| `GET /v1/usage` | Per-tenant usage over a window: requests and embedding tokens by router class, tokens the router avoided, and current quota consumption. |
| `GET /healthz` | Liveness plus a real round trip *as `rag_app`*, so a role misconfiguration surfaces as unhealthy rather than on the first request. |
| `GET /metrics` | Prometheus exposition. No tenant labels, by design. |

Handlers are synchronous `def`, so Starlette runs them in its threadpool, which
matches the synchronous psycopg pool underneath. One rule is load-bearing
throughout: **no database connection is held while CPU work happens.** Embedding
takes far longer than any query here, so each handler authorises in one short
transaction, releases the connection, embeds, then persists in a second.

### Storage

`tenants`, `api_keys`, `documents`, `chunks`, `usage_events`. Chunks carry both
a `vector(384)` embedding, indexed with HNSW over cosine distance, and a
generated `tsvector` column indexed with GIN. Embeddings come from
`BAAI/bge-small-en-v1.5` through fastembed, which runs quantised ONNX on the
CPU. There is no torch in the dependency tree and there should not be: it is
over a gigabyte and buys nothing a 130 MB ONNX model does not already provide
on a 2 vCPU box.

### Answer generation

A `Generator` protocol with two implementations. `EchoGenerator` is the
default: deterministic, offline, and honestly extractive — it states what was
retrieved and quotes it with citations. That is what makes the isolation suite
able to assert on exact answer text, because the answer is a function of the
retrieved rows and nothing else. `AnthropicGenerator` is constructed only when
`ANTHROPIC_API_KEY` is set, so there is no code path where a missing key
becomes a runtime error mid-request.

---

## Retrieval router

Most RAG services embed every incoming query. That is waste that shows up on
the bill: `hi`, `what can you do?` and `ERR_CONN_REFUSED` do not need a
384-dimensional nearest-neighbour search, and two of them do not need retrieval
at all.

[`rag_tenant/router.py`](rag_tenant/router.py) sorts each query into one of
three classes using deterministic string inspection — no model, no network, no
added latency. Classifying with an LLM would cost more than the embedding it
saves.

| Class | Trigger | Rationale |
| --- | --- | --- |
| `no_retrieval` | Greetings and acknowledgements (stopwords permitted alongside), questions about the assistant, stopword-only input | Nothing in the corpus answers "hello there". No index touched, nothing embedded. |
| `lexical_only` | A quoted phrase; an identifier, error code, file name, version or commit SHA; or fewer than three content words | Full-text search is both cheaper **and better** here. Embeddings blur exact tokens, which is precisely the opposite of what someone searching for `ERR_CONN_REFUSED` wants. |
| `hybrid` | Everything else | Embed, run vector and full-text search, fuse with reciprocal rank fusion at `k = 60`. |

Fusing on rank rather than score sidesteps a calibration problem: `ts_rank_cd`
is unbounded and corpus-dependent while cosine similarity is in `[-1, 1]`, so
the two are not comparable as numbers.

The heuristics will misclassify, and the failure is bounded in one direction by
design: a query wrongly sent to `lexical_only` returns worse results, while one
wrongly sent to `hybrid` costs a fraction of a cent. Neither can return another
tenant's rows, because routing happens above the database and the database does
not care which arm asked.

### Quota

Per tenant, per rolling window (default 120 requests and 20,000 embedding
tokens per 60s, overridable per tenant). Exceeding either returns `429` with a
`Retry-After` header computed from when the oldest event in the window expires.
The embedding-token check is made against the *projected* cost, so a request is
refused before the model runs rather than after.

Counters are derived from `usage_events` rather than Redis, for three reasons
in order of weight: that table is under the same RLS policy as everything else,
so tenant A's quota read physically cannot see tenant B's traffic — whereas a
shared Redis keyspace would put tenant separation back into application code,
in a key prefix; it is one fewer service to run; and the numbers behind a `429`
are then the same numbers `GET /v1/usage` reports, and cannot drift.

Refused requests are recorded but do not themselves consume quota, so a client
that keeps retrying does not push its own recovery further away.

Every decision lands in `usage_events`, including the tokens *not* spent, so
the saving is measured rather than asserted:

`GET /v1/usage` after one of the load-test runs below:

```json
{
  "window_seconds": 3600,
  "requests": 1724,
  "embed_tokens": 37431,
  "embed_tokens_saved": 2696,
  "embed_tokens_avoided_pct": 6.72,
  "by_class": [
    {"query_class": "hybrid",       "requests": 837, "embed_tokens": 13145, "embed_tokens_saved": 0},
    {"query_class": "ingest",       "requests":  24, "embed_tokens": 24286, "embed_tokens_saved": 0},
    {"query_class": "lexical_only", "requests": 523, "embed_tokens": 0,     "embed_tokens_saved": 1852},
    {"query_class": "no_retrieval", "requests": 340, "embed_tokens": 0,     "embed_tokens_saved": 844}
  ]
}
```

Read honestly, that is a smaller win than the headline percentage suggests, in
an interesting way. **863 of 1,700 queries — 51% — skipped the embedding call
entirely**, but they account for only 2,696 tokens against the 13,145 actually
spent on queries: 17% of query embedding tokens. Skipped queries are short, so
counting tokens understates the benefit; the latency saving is the larger prize,
and unloaded a `no_retrieval` response is about 2.5x faster than a hybrid one.

The aggregate figure is lower still (6.7%) because ingest dominates token volume
and ingest is never routed. A router is a query-path optimisation and does
nothing for the corpus. Reporting the aggregate without that caveat would be the
kind of number that makes a dashboard look good and a bill stay the same.

---

## Load test

`POST /v1/query`, 20 concurrent users, 60 seconds, `wait_time` 0.1–0.5s,
task mix 5 hybrid : 3 `lexical_only` : 2 `no_retrieval`. Each request also
asserts the router returned the class the profile expected, so a run that
silently reclassified everything into the cheap path would fail rather than
report a flattering p95. Corpus: 24 documents seeded by
[`loadtest/seed.py`](loadtest/seed.py), `EchoGenerator` (no LLM latency),
`BAAI/bge-small-en-v1.5` on CPU, two uvicorn workers.

The API container is pinned to **2.0 CPUs and 1800 MB** with compose
`deploy.resources.limits`, matching the target deployment. Postgres runs in a
sibling container capped at 768 MB but *not* CPU-capped, which is right for
deployment — the database usually lives on its own host. Reproduce with
`make loadtest`.

**Single client, no concurrency** (20 requests each):

| Class | p50 | p95 |
| --- | --- | --- |
| `hybrid` | 42 ms | 47 ms |
| `lexical_only` | 19 ms | 22 ms |
| `no_retrieval` | 15 ms | 18 ms |

The ~23 ms gap between `hybrid` and `lexical_only` is the query embedding. That
is what the router is buying back.

**20 concurrent users:**

| Class | p50 | p95 | p99 | requests |
| --- | --- | --- | --- | --- |
| `hybrid` | 200 ms | 420 ms | 510 ms | 1220 |
| `lexical_only` | 140 ms | 350 ms | 420 ms | 733 |
| `no_retrieval` | 130 ms | 310 ms | 380 ms | 439 |
| **Aggregated** | **160 ms** | **390 ms** | 480 ms | 2392 |

40.1 req/s sustained, 2392 requests, 0 failures.

The service is queue-bound rather than operation-bound: 20 concurrent users
against 2 cores is a deep queue, and the roughly 4x gap between the unloaded p50
and the loaded one is that queue, not the model. The router's advantage survives
in both columns.

**Stricter variant.** Reporting "2 vCPU" while letting Postgres use cores the
target box does not have is generous. [`docker-compose.loadtest.yml`](docker-compose.loadtest.yml)
divides one 2.0 CPU budget between the two containers (API 1.5, Postgres 0.5):

| | p50 | p95 | Throughput |
| --- | --- | --- | --- |
| API 2.0 CPU, Postgres uncapped | 160 ms | 390 ms | 40.1 req/s |
| API 1.5 + Postgres 0.5 (2.0 total) | 320–410 ms | 680–780 ms | 27–30 req/s |

Both configurations: zero failures. Unloaded latency is unchanged between the
two, as expected — a single request never saturates either allocation.

The stricter row is given as a range because it is the figure that moved most
between repeats. Squeezing Postgres into half a core makes the run sensitive to
whatever else the host is doing, and repeated runs landed between 27.0 and 30.4
req/s. The primary row reproduced tightly by comparison: independent repeats
gave 40.1 and 40.2 req/s, with p50 160 ms and 150 ms.

**Caveats, which matter more than the numbers.** The measurement host was a
16-core workstation with the containers cgroup-capped, not a genuine 2 vCPU
VPS; throttling a large machine and running a small one are not the same thing
for memory bandwidth or cache behaviour. The load generator ran on the same host
outside the cap, and light unrelated load was present during some repeats, which
is the main reason the stricter row is quoted as a range rather than a point.
Treat these as the shape of the service under concurrency — queue-bound, with
the router's saving visible in both columns — rather than as a specification.

A repro attempt against a shared, already-loaded 2-core production host
(`nproc` = 2, `load average` ~7-8 from unrelated processes already running on
the box) gave zero failures and the same class ordering -- hybrid slowest,
`no_retrieval` fastest, router assertion never tripped -- but roughly half the
throughput and 2-3x the latency of the table above (aggregated p50 ~420-500
ms, ~20 req/s). That is host contention, not a code regression: the containers
were competing for the same two physical cores against everything else
already running on the box, which is not the idle/cgroup-capped workstation
the headline numbers came from. The figures above are left as-is rather than
replaced, since a noisy shared host is not a fair substitute for the original
measurement conditions.

### A finding worth recording

The first runs of this benchmark were three to four times slower than the
numbers above, and the cause was not the service. It was onnxruntime:
**it sizes its thread pool from the number of CPUs it can see, and inside a
container that is the host's core count, not the cgroup quota.** Two uvicorn
workers each spawned a host-width intra-op pool against a 2-CPU allocation and
spent their budget on context switching.

The symptom varied with how loaded the host was, which is what made it
confusing at first. On a busy host it appeared as latency: aggregated p50
1400 ms, p95 3300 ms at 10.2 req/s, with no failures and nothing in the logs.
On an idle host the same misconfiguration collapsed into refused and reset
connections instead, at 16.4 req/s. No crash, no restart, no OOM kill in either
case.

Pinning `threads=1` on the ONNX session, plus `OMP_NUM_THREADS=1` and its BLAS
equivalents in the image, with worker count matched to the CPU allocation:

| | Aggregated p50 | Aggregated p95 | Throughput |
| --- | --- | --- | --- |
| Default threading | 1400 ms | 3300 ms | 10.2–16.4 req/s |
| Threads pinned | 160 ms | 390 ms | 40.1 req/s |

`os.cpu_count()` still reports 16 inside the container. Anything that sizes a
pool from it — onnxruntime, OpenBLAS, a thread-pool executor — will make the
same mistake, and capping CPU is what makes the bug visible.

---

## Repository layout

```
migrations/          Numbered SQL. 004_rls.sql is the security boundary.
rag_tenant/
  api.py             FastAPI routes
  db.py              Pool and tenant_transaction
  auth.py            Bearer key to tenant
  router.py          Retrieval cost gate
  quota.py           Per-tenant rate and token limits
  retrieval.py       Lexical, vector, RRF fusion. No tenant filtering, on purpose.
  embeddings.py      fastembed (ONNX) and a deterministic offline backend
  generator.py       Generator protocol, EchoGenerator, AnthropicGenerator
  migrate.py         Migration runner
  cli.py             Operator commands, superuser only
tests/
  test_isolation.py  The headline suite
loadtest/            Locust profile
```

CI runs lint, the unit suite, and the full isolation suite against a
`pgvector/pgvector:pg16` service container.

---

## Design notes

Decisions where more than one answer was defensible. The simpler option was
taken and recorded.

- **Migrations run as a superuser; the app never does.** Superusers bypass RLS,
  which is exactly why migrations and provisioning are separated from request
  handling rather than sharing a connection string.
- **Role authority in SQL, role password from the environment.** Migration 002
  declares what `rag_app` may do; the runner issues `ALTER ROLE ... PASSWORD`
  afterwards using psycopg's SQL builder. No secret is committed.
- **No ORM.** An ORM that adds `WHERE tenant_id = ?` for you is the pattern
  this repository argues against. Plain SQL keeps the absence of a tenant
  filter visible and testable.
- **Re-ingesting a changed document returns `409` rather than replacing it.**
  Replacement means deleting chunks, and `rag_app` holds no `DELETE` grant.
  Keeping the grant off was worth more than in-place updates; ingest under a
  new `external_id`.
- **The isolation suite clears data with `DELETE FROM tenants`, not
  `TRUNCATE`.** Everything cascades from `tenants`, and `DELETE` takes row
  locks where `TRUNCATE` takes an `AccessExclusiveLock` that deadlocks against
  a pooled connection still reading.
- **Token counts are estimated at four characters per token.** Used for quota
  accounting and the "tokens saved" figure, both of which want a number that is
  stable across embedding backends rather than exact. It also keeps quota
  behaviour identical in CI, which uses the offline backend.
- **CI uses the deterministic hashing embedder.** The isolation suite tests row
  visibility and must not be able to fail because a model host was slow. It
  also makes the crafted-embedding attack in test 4 sharper: an attacker who
  knows the mapping can aim a vector exactly at the victim's content.
- **SHA-256 for API keys, not bcrypt or argon2.** Those exist for
  human-chosen secrets where the search space is small enough that the work
  factor is the defence. These keys are 32 bytes from `secrets.token_urlsafe`;
  there is nothing to grind, and a slow KDF would add latency to every request
  for no gain.
- **Quota from `usage_events`, not Redis.** Reasoning under
  [Quota](#quota). Accepts approximate enforcement under concurrency in
  exchange for keeping tenant separation in the database.
- **No tenant labels on Prometheus metrics.** `/metrics` is unauthenticated; a
  tenant label would turn a scrape endpoint into a side channel revealing which
  tenants exist and how busy they are.
- **Chunking is whitespace-based with overlap.** Chunk quality is not what this
  repository is about, and a cleverer splitter would add a dependency and a
  failure mode without changing the isolation story.
