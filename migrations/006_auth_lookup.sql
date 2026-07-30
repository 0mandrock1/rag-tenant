-- 006: the API key lookup, and the one hole that has to exist.
--
-- Authentication is circular: to apply a tenant policy you need a tenant, and
-- to learn the tenant you must read `api_keys`. Something has to read that
-- table before `app.tenant_id` is set.
--
-- Rather than granting the application a general escape hatch, the exception
-- is narrowed to a single function:
--
--   * `auth.resolve_api_key` is SECURITY DEFINER and owned by `rag_auth`, so
--     it executes with current_user = rag_auth.
--   * A policy on `api_keys` scoped `TO rag_auth` makes that role -- and only
--     that role -- able to match a row by hash.
--   * `rag_auth` is NOLOGIN and is not granted to `rag_app`, so the
--     application cannot `SET ROLE` into it. The only way to reach rag_auth's
--     privileges is to call this function, which takes a key hash and returns
--     a tenant id: it cannot enumerate, cannot filter, cannot project the
--     hash back out.
--
-- The caller must already possess the key. The function therefore leaks
-- nothing that the caller did not already have.
--
-- `SET search_path` is pinned because a SECURITY DEFINER function with a
-- caller-controlled search_path is a privilege-escalation bug.

CREATE SCHEMA IF NOT EXISTS auth;

DROP POLICY IF EXISTS api_keys_auth_lookup ON api_keys;
CREATE POLICY api_keys_auth_lookup ON api_keys
    FOR SELECT
    TO rag_auth
    USING (true);

GRANT SELECT ON api_keys TO rag_auth;

CREATE OR REPLACE FUNCTION auth.resolve_api_key(p_key_hash text)
    RETURNS TABLE (tenant_id uuid, api_key_id uuid)
    LANGUAGE sql
    STABLE
    SECURITY DEFINER
    SET search_path = public, pg_temp
AS $$
    SELECT k.tenant_id, k.api_key_id
    FROM public.api_keys k
    WHERE k.key_hash = p_key_hash
      AND k.revoked_at IS NULL
$$;

ALTER FUNCTION auth.resolve_api_key(text) OWNER TO rag_auth;

REVOKE ALL ON FUNCTION auth.resolve_api_key(text) FROM PUBLIC;
GRANT USAGE ON SCHEMA auth TO rag_app;
GRANT EXECUTE ON FUNCTION auth.resolve_api_key(text) TO rag_app;
