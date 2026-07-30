"""Operator CLI: migrate, provision tenants, mint and revoke keys.

Everything here connects as the migration superuser, which bypasses RLS. That
is deliberate and it is the boundary: provisioning is an operator action taken
out of band, not something the request path can do. The API role holds no
INSERT grant on `tenants` or `api_keys` (migration 005), so even a full
compromise of the application process cannot mint a credential.

    python -m rag_tenant.cli migrate
    python -m rag_tenant.cli create-tenant acme --name "Acme Corp"
    python -m rag_tenant.cli create-key acme --name ci
    python -m rag_tenant.cli list-tenants
    python -m rag_tenant.cli revoke-key <api_key_id>
"""

from __future__ import annotations

import argparse
import logging
import sys

from .db import admin_connection
from .migrate import migrate
from .security import generate_api_key


def _cmd_migrate(args: argparse.Namespace) -> int:
    applied = migrate()
    if applied:
        print(f"applied {len(applied)} migration(s): {', '.join(applied)}")
    else:
        print("schema is up to date")
    return 0


def _cmd_create_tenant(args: argparse.Namespace) -> int:
    with admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (slug, name) VALUES (%s, %s)"
                " ON CONFLICT (slug) DO NOTHING RETURNING tenant_id",
                (args.slug, args.name or args.slug),
            )
            row = cur.fetchone()
            if row is None:
                print(f"tenant {args.slug!r} already exists", file=sys.stderr)
                return 1
            print(f"tenant {args.slug} -> {row[0]}")
    return 0


def _cmd_create_key(args: argparse.Namespace) -> int:
    full_key, prefix, key_hash = generate_api_key()
    with admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id FROM tenants WHERE slug = %s", (args.slug,)
            )
            row = cur.fetchone()
            if row is None:
                print(f"no such tenant: {args.slug!r}", file=sys.stderr)
                return 1
            cur.execute(
                "INSERT INTO api_keys (tenant_id, key_hash, key_prefix, name)"
                " VALUES (%s, %s, %s, %s) RETURNING api_key_id",
                (row[0], key_hash, prefix, args.name or ""),
            )
            (api_key_id,) = cur.fetchone()
    print(f"api_key_id: {api_key_id}")
    print(f"key:        {full_key}")
    print("This key is shown once and is not recoverable.", file=sys.stderr)
    return 0


def _cmd_list_tenants(args: argparse.Namespace) -> int:
    with admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT t.slug, t.tenant_id, count(k.api_key_id) FILTER"
                " (WHERE k.revoked_at IS NULL), t.created_at"
                "  FROM tenants t LEFT JOIN api_keys k USING (tenant_id)"
                " GROUP BY t.slug, t.tenant_id, t.created_at ORDER BY t.slug"
            )
            for slug, tenant_id, keys, created in cur.fetchall():
                print(f"{slug:20s} {tenant_id}  keys={keys}  {created:%Y-%m-%d}")
    return 0


def _cmd_revoke_key(args: argparse.Namespace) -> int:
    with admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE api_keys SET revoked_at = now()"
                " WHERE api_key_id = %s AND revoked_at IS NULL",
                (args.api_key_id,),
            )
            if cur.rowcount == 0:
                print("no such active key", file=sys.stderr)
                return 1
    print("revoked")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rag_tenant.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply pending migrations").set_defaults(
        func=_cmd_migrate
    )

    p = sub.add_parser("create-tenant", help="create a tenant")
    p.add_argument("slug")
    p.add_argument("--name", default="")
    p.set_defaults(func=_cmd_create_tenant)

    p = sub.add_parser("create-key", help="mint an API key for a tenant")
    p.add_argument("slug")
    p.add_argument("--name", default="")
    p.set_defaults(func=_cmd_create_key)

    sub.add_parser("list-tenants", help="list tenants").set_defaults(
        func=_cmd_list_tenants
    )

    p = sub.add_parser("revoke-key", help="revoke an API key")
    p.add_argument("api_key_id")
    p.set_defaults(func=_cmd_revoke_key)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
