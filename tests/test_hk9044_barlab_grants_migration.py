"""hk 9044: keep barlab writer and reader grants explicit and conditional."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261215_hk9044_barlab_grants"
PREVIOUS = "20261214_hk9039_barlab_swingread"
WRITER = "at_barlab_writer"
READER = "at_barlab_reader"
WRITER_LOGIN = "barlab_writer_login"
READER_LOGIN = "barlab_reader_login"
TABLES = (
    "public.daily_indicators",
    "public.kr_screener_runs",
    "public.kr_screener_rows",
    "public.kr_grade_runs",
    "public.kr_grade_rows",
)
EXPECTED_GRANTS = {
    *(f"SELECT, INSERT ON TABLE {table}" for table in TABLES),
    *(f"SELECT ON TABLE {table}" for table in TABLES[1:]),
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def _offline_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def test_revision_follows_the_previous_head_and_keeps_one_line() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.revision == REVISION
    assert len(REVISION) <= 32
    assert migration.down_revision == PREVIOUS
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_upgrade_grants_only_the_explicit_writer_and_reader_privileges() -> None:
    upgrade = offline_sql(_migration())
    grants = re.findall(r"\bGRANT\s+(.+?)\s+TO\s+(\w+);", upgrade)

    assert {(privilege, role) for privilege, role in grants} == {
        *((f"SELECT, INSERT ON TABLE {table}", WRITER) for table in TABLES),
        *((f"SELECT ON TABLE {table}", READER) for table in TABLES[1:]),
    }
    assert len(grants) == len(EXPECTED_GRANTS)
    for forbidden in (
        "ALL TABLES IN SCHEMA",
        "ALTER DEFAULT PRIVILEGES",
        "CREATE ROLE",
        "SEQUENCE",
        "UPDATE",
        "DELETE",
    ):
        assert forbidden not in upgrade


def test_downgrade_revokes_exactly_the_grants() -> None:
    downgrade = _offline_downgrade(_migration())
    assert set(re.findall(rf"REVOKE (.+?) FROM {WRITER};", downgrade)) == {
        f"SELECT, INSERT ON TABLE {table}" for table in TABLES
    }
    assert set(re.findall(rf"REVOKE (.+?) FROM {READER};", downgrade)) == {
        f"SELECT ON TABLE {table}" for table in TABLES[1:]
    }
    assert not re.search(r"\bGRANT\b", downgrade)


def test_writer_and_reader_grants_require_both_roles_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())
    for role, login, warning in (
        (WRITER, WRITER_LOGIN, "barlab writer public grants skipped"),
        (READER, READER_LOGIN, "barlab reader public grants skipped"),
    ):
        both_roles = re.search(
            rf"IF EXISTS \(\s*SELECT 1 FROM pg_catalog\.pg_roles WHERE rolname = '{role}'"
            rf"\s*\) AND EXISTS \(\s*SELECT 1 FROM pg_catalog\.pg_roles "
            rf"WHERE rolname = '{login}'\s*\) THEN",
            upgrade,
        )
        assert both_roles
        assert f"RAISE WARNING '{warning}: group or login is absent';" in upgrade
    assert "must be a NOLOGIN NOINHERIT unprivileged group" in upgrade
    for table in TABLES:
        assert f"pg_catalog.to_regclass('{table}')" in upgrade
        assert f"RAISE EXCEPTION 'Missing barlab grant object {table}';" in upgrade


def test_runbook_and_contract_name_the_five_relations() -> None:
    runbook = Path("docs/runbooks/barlab-postgres-writer.md").read_text(
        encoding="utf-8"
    )
    contract = Path(
        "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")
    assert f"20261214_hk9039_barlab_swingread:{REVISION}" in runbook
    assert REVISION in contract
    for table in TABLES:
        assert table in runbook
        assert f"`{table}`" in contract
