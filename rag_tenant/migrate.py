"""Migration runner.

Plain numbered `.sql` files, applied in filename order, recorded in
`schema_migrations` with a checksum so an edited-after-the-fact migration is a
hard error rather than a silent drift.

There is no ORM here and that is deliberate. An ORM that generates
`WHERE tenant_id = ?` for you is the failure mode this project argues against:
it puts the isolation guarantee in application code, where a missing filter is
a data breach and a forgotten filter in one query out of four hundred is
invisible in review. The schema below has no tenant filtering in any Python
query. Isolation lives in migration 004 or it does not exist, and
`tests/test_isolation.py` fails loudly if it does not.
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from psycopg import sql

from .config import get_settings
from .db import admin_connection

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_NAME_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     text PRIMARY KEY,
    filename    text        NOT NULL,
    checksum    text        NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
)
"""


def discover(directory: Path | None = None) -> list[Path]:
    """Return migration files sorted by their numeric prefix."""
    directory = directory or MIGRATIONS_DIR
    files = []
    for path in sorted(directory.glob("*.sql")):
        if not _NAME_RE.match(path.name):
            raise ValueError(
                f"migration {path.name!r} does not match NNN_lower_snake.sql"
            )
        files.append(path)

    versions = [p.name[:3] for p in files]
    duplicates = {v for v in versions if versions.count(v) > 1}
    if duplicates:
        raise ValueError(f"duplicate migration versions: {sorted(duplicates)}")
    return files


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def migrate(directory: Path | None = None) -> list[str]:
    """Apply pending migrations. Returns the versions applied this run."""
    settings = get_settings()
    files = discover(directory)
    applied: list[str] = []

    with admin_connection(autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(_BOOTSTRAP)
            cur.execute("SELECT version, checksum FROM schema_migrations")
            seen = dict(cur.fetchall())
        conn.commit()

        for path in files:
            version = path.name[:3]
            digest = checksum(path)

            if version in seen:
                if seen[version] != digest:
                    raise RuntimeError(
                        f"migration {path.name} changed after being applied "
                        f"(recorded {seen[version][:12]}, now {digest[:12]}). "
                        "Add a new migration instead of editing history."
                    )
                continue

            log.info("applying migration %s", path.name)
            # Each migration is one transaction: it either lands whole or not
            # at all, and a failure cannot leave RLS half enabled.
            with conn.cursor() as cur:
                cur.execute(path.read_text())
                cur.execute(
                    "INSERT INTO schema_migrations (version, filename, checksum)"
                    " VALUES (%s, %s, %s)",
                    (version, path.name, digest),
                )
            conn.commit()
            applied.append(version)

        # The role's authority is declared in SQL (migration 002); its secret is
        # injected here, so no password is ever committed to the repository.
        # ALTER ROLE will not take a bound parameter for the password, so the
        # literal is composed with psycopg's SQL builder, which quotes it
        # server-side rather than by string formatting.
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("ALTER ROLE rag_app WITH PASSWORD {}").format(
                    sql.Literal(settings.app_role_password)
                )
            )
        conn.commit()

    return applied
