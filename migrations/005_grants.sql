-- 005: privileges.
--
-- RLS decides *which rows*. Grants decide *which verbs*. They are independent
-- checks and both are needed: a policy cannot stop rag_app from deleting rows
-- it is allowed to see, so rag_app simply is not granted DELETE.
--
-- The application never needs to create a tenant or mint an API key at
-- runtime; those are provisioning operations performed by the migration
-- superuser through `python -m rag_tenant.cli`. Withholding INSERT on
-- `tenants` and `api_keys` means a compromised application process cannot
-- issue itself a credential for a tenant that does not exist yet.

GRANT SELECT ON tenants  TO rag_app;

GRANT SELECT ON api_keys TO rag_app;
-- Column-level grant: the request path stamps last_used_at and nothing else.
GRANT UPDATE (last_used_at) ON api_keys TO rag_app;

GRANT SELECT, INSERT, UPDATE ON documents    TO rag_app;
GRANT SELECT, INSERT, UPDATE ON chunks       TO rag_app;
GRANT SELECT, INSERT         ON usage_events TO rag_app;

-- No DELETE anywhere, and no TRUNCATE (TRUNCATE ignores RLS entirely, which
-- would make it a one-statement cross-tenant data-loss primitive).
