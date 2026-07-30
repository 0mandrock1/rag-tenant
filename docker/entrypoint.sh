#!/bin/sh
# Apply migrations, then start whatever CMD asked for.
#
# Migrations run as the superuser and are idempotent: already-applied versions
# are skipped by checksum, so restarting the container is safe. They must run
# before uvicorn because migration 002 is what creates the rag_app role the
# application authenticates as.
set -eu

echo "rag-tenant: applying migrations"
python -m rag_tenant.cli migrate

exec "$@"
