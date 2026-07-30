"""Static checks on the migration files.

These run without a database, and they exist because the properties they check
are the ones a reviewer would otherwise have to take on trust.
"""

from __future__ import annotations

import re

import pytest

from rag_tenant.migrate import MIGRATIONS_DIR, checksum, discover

TENANT_TABLES = ("tenants", "api_keys", "documents", "chunks", "usage_events")


def test_migrations_are_numbered_contiguously_from_one():
    files = discover()
    assert files, "no migrations found"
    versions = [int(p.name[:3]) for p in files]
    assert versions == list(range(1, len(versions) + 1))


def test_checksums_are_stable_and_distinct():
    files = discover()
    digests = {checksum(p) for p in files}
    assert len(digests) == len(files)
    assert checksum(files[0]) == checksum(files[0])


def test_bad_filenames_are_rejected(tmp_path):
    (tmp_path / "notanumber.sql").write_text("SELECT 1;")
    with pytest.raises(ValueError, match="does not match"):
        discover(tmp_path)


def test_duplicate_versions_are_rejected(tmp_path):
    (tmp_path / "001_a.sql").write_text("SELECT 1;")
    (tmp_path / "001_b.sql").write_text("SELECT 2;")
    with pytest.raises(ValueError, match="duplicate"):
        discover(tmp_path)


def test_every_tenant_table_is_forced_and_has_a_policy():
    rls = (MIGRATIONS_DIR / "004_rls.sql").read_text()
    for table in TENANT_TABLES:
        assert re.search(
            rf"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", rls
        ), f"{table} is never ENABLEd"
        assert re.search(
            rf"ALTER TABLE {table} FORCE\s+ROW LEVEL SECURITY", rls
        ), f"{table} is never FORCE'd"
        assert f"CREATE POLICY {table}_tenant_isolation" in rls


def test_policies_are_keyed_on_the_expected_setting():
    """Every policy body must carry the predicate, in both USING and WITH CHECK.

    Counted over the CREATE POLICY statements only, so that prose in the file's
    header comment cannot make the count come out right by accident.
    """
    rls = (MIGRATIONS_DIR / "004_rls.sql").read_text()
    predicate = (
        "tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid"
    )
    statements = [
        "CREATE POLICY" + s
        for s in rls.split("CREATE POLICY")[1:]
    ]
    assert len(statements) == len(TENANT_TABLES)
    for statement in statements:
        body = statement.split(";")[0]
        assert body.count(predicate) == 2, (
            f"expected the predicate in both USING and WITH CHECK:\n{body}"
        )


def test_the_application_role_is_never_granted_bypassrls_or_superuser():
    roles = (MIGRATIONS_DIR / "002_roles.sql").read_text()
    assert "NOBYPASSRLS" in roles
    assert "NOSUPERUSER" in roles
    assert not re.search(r"\bALTER ROLE rag_app[^;]*\bBYPASSRLS\b", roles)
    assert not re.search(r"\bALTER ROLE rag_app[^;]*[^O]SUPERUSER\b", roles)


def test_the_application_role_is_granted_no_delete_or_truncate():
    grants = (MIGRATIONS_DIR / "005_grants.sql").read_text()
    statements = [
        s for s in grants.split(";") if s.strip().upper().startswith("GRANT")
    ]
    for statement in statements:
        head = statement.upper().split(" ON ")[0]
        assert "DELETE" not in head, statement
        assert "TRUNCATE" not in head, statement


def test_no_python_source_filters_by_tenant_id():
    """Isolation must not be duplicated in application code.

    A redundant `WHERE tenant_id = ...` in a query would mask a dropped policy,
    turning a loud test failure into a silent dependency on application
    correctness. The only places tenant_id may appear in a WHERE clause are the
    tests themselves, which use it to attack the policy on purpose.

    Only executable string literals are scanned. Docstrings and comments
    discuss this rule at length and must not trip it.
    """
    import ast
    from pathlib import Path

    package = Path(__file__).resolve().parent.parent / "rag_tenant"
    pattern = re.compile(r"(?is)\bWHERE\b.{0,400}?\btenant_id\s*=")
    offenders = []

    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text())
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(
                node,
                ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
            )
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
            ):
                match = pattern.search(node.value)
                if match:
                    offenders.append(
                        f"{path.name}:{node.lineno}: {match.group(0)}"
                    )

    assert not offenders, (
        "application code filters by tenant_id; RLS should be the only "
        "enforcement point:\n" + "\n".join(offenders)
    )
