-- 002: roles.
--
-- Three roles, and the split between them is the entire security argument of
-- this service.
--
--   postgres (or whichever role runs migrations)
--       Superuser. Owns the schema, runs migrations, provisions tenants.
--       Superusers bypass row-level security unconditionally -- that is a
--       Postgres rule, not a configuration choice -- so this role must never
--       be used to serve API traffic.
--
--   rag_app
--       The role the API process connects as. NOSUPERUSER and NOBYPASSRLS.
--       Both are load-bearing: RLS is only skipped for superusers, for roles
--       with the BYPASSRLS attribute, and for a table's owner when the table
--       is not FORCE'd. rag_app is none of those three, so every statement it
--       issues is rewritten by the planner to include the policy predicate.
--       There is no way for this role to opt out.
--
--   rag_auth
--       NOLOGIN. Exists only to own the SECURITY DEFINER function that
--       resolves an API key hash to a tenant. That lookup is the one query in
--       the system that must run before a tenant is known, so it cannot be
--       constrained by a tenant predicate; instead it is constrained by being
--       the only thing this role can do. rag_app is deliberately not a member
--       of rag_auth, so rag_app cannot assume it with SET ROLE.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_app') THEN
        CREATE ROLE rag_app LOGIN;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_auth') THEN
        CREATE ROLE rag_auth NOLOGIN;
    END IF;
END
$$;

-- Asserted every migration run, not just on creation, so that a role edited by
-- hand out of band is corrected the next time migrations are applied.
ALTER ROLE rag_app  NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
ALTER ROLE rag_auth NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION NOLOGIN;

-- The application has no business creating objects.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO rag_app, rag_auth;
