-- 004: row-level security.
--
-- This file is the product. Everything else in the repository is a consumer of
-- what is declared here.
--
-- Each tenant-scoped table gets:
--
--   ENABLE ROW LEVEL SECURITY
--       Turns policies on for every role except superusers, roles holding
--       BYPASSRLS, and the table's owner.
--
--   FORCE ROW LEVEL SECURITY
--       Removes the owner exemption. Without FORCE, anything running as the
--       schema owner would silently see every tenant's rows -- which is
--       exactly the kind of quiet failure this design exists to prevent.
--
--   One permissive policy covering ALL commands, whose predicate is:
--
--       tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
--
--       `current_setting(..., true)` returns NULL rather than raising when the
--       setting is absent, and `nullif(..., '')` maps the empty string to NULL
--       as well. `tenant_id = NULL` evaluates to NULL, which is not TRUE, so a
--       connection that reaches the database without a tenant set reads zero
--       rows. The failure mode is an empty result, never a full table.
--
--       The same expression is used as WITH CHECK, so a tenant cannot write a
--       row stamped with somebody else's tenant_id either. Read isolation
--       without write isolation would let one tenant plant rows in another's
--       namespace.
--
-- The predicate is written out in full on every table rather than wrapped in a
-- helper function. A helper would read better but would hide the expression
-- behind an identifier in `pg_policies.qual`, and tests/test_isolation.py
-- asserts on that text.

-- tenants ---------------------------------------------------------------
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants FORCE  ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tenants_tenant_isolation ON tenants;
CREATE POLICY tenants_tenant_isolation ON tenants
    FOR ALL
    USING      (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);

-- api_keys --------------------------------------------------------------
ALTER TABLE api_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE api_keys FORCE  ROW LEVEL SECURITY;

DROP POLICY IF EXISTS api_keys_tenant_isolation ON api_keys;
CREATE POLICY api_keys_tenant_isolation ON api_keys
    FOR ALL
    USING      (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);

-- documents -------------------------------------------------------------
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents FORCE  ROW LEVEL SECURITY;

DROP POLICY IF EXISTS documents_tenant_isolation ON documents;
CREATE POLICY documents_tenant_isolation ON documents
    FOR ALL
    USING      (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);

-- chunks ----------------------------------------------------------------
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks FORCE  ROW LEVEL SECURITY;

DROP POLICY IF EXISTS chunks_tenant_isolation ON chunks;
CREATE POLICY chunks_tenant_isolation ON chunks
    FOR ALL
    USING      (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);

-- usage_events ----------------------------------------------------------
ALTER TABLE usage_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE usage_events FORCE  ROW LEVEL SECURITY;

DROP POLICY IF EXISTS usage_events_tenant_isolation ON usage_events;
CREATE POLICY usage_events_tenant_isolation ON usage_events
    FOR ALL
    USING      (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
