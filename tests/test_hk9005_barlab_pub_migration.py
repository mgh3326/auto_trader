"""hk 9005: keep the barlab public-table grants explicit, read-only and conditional."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261214_hk9005_barlab_pub"
PREVIOUS = "20261214_hk8998_cov_grant"
ROLE = "at_barlab_reader"
LOGIN_ROLE = "barlab_reader_login"
TABLES = {
    "public.toss_investor_ranking_snapshots",
    "public.toss_investor_ranking_rows",
    "public.toss_sector_ranking_snapshots",
    "public.toss_sector_ranking_rows",
    "public.kr_signal_definitions",
    "public.kr_signal_runs",
    "public.kr_signal_events",
}
EXPECTED_GRANTS = {f"SELECT ON TABLE {table}" for table in TABLES}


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


def test_revision_follows_the_previous_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_upgrade_grants_only_select_on_the_seven_public_relations() -> None:
    upgrade = offline_sql(_migration())

    assert len(TABLES) == 7
    grants = re.findall(r"\bGRANT\s+(.+?)\s+TO\s+(\w+);", upgrade)
    assert {grantee for _, grantee in grants} == {ROLE}
    assert {privilege for privilege, _ in grants} == EXPECTED_GRANTS
    assert len(grants) == len(EXPECTED_GRANTS)
    for forbidden in (
        "USAGE ON SCHEMA",
        "ALL TABLES IN SCHEMA",
        "ALTER DEFAULT PRIVILEGES",
        "CREATE ROLE",
        "SEQUENCE",
    ):
        assert forbidden not in upgrade
    assert not re.search(
        r"GRANT\s+(?:ALL|INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|CREATE)\b",
        upgrade,
    )


def test_downgrade_revokes_exactly_what_upgrade_grants() -> None:
    downgrade = _offline_downgrade(_migration())

    assert set(re.findall(rf"REVOKE (.+?) FROM {ROLE};", downgrade)) == EXPECTED_GRANTS
    assert not re.search(r"\bGRANT\b", downgrade)


def test_grants_require_both_roles_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())
    both_roles = re.search(
        rf"IF EXISTS \(\s*SELECT 1 FROM pg_catalog\.pg_roles WHERE rolname = '{ROLE}'"
        rf"\s*\) AND EXISTS \(\s*SELECT 1 FROM pg_catalog\.pg_roles "
        rf"WHERE rolname = '{LOGIN_ROLE}'\s*\) THEN",
        upgrade,
    )

    assert both_roles
    skip = (
        "RAISE WARNING 'barlab reader public grants skipped: group or login is absent';"
    )
    assert skip in upgrade
    first_grant = upgrade.index("GRANT SELECT")
    assert both_roles.end() < first_grant < upgrade.index(skip)
    assert "must be a NOLOGIN NOINHERIT unprivileged group" in upgrade
    assert "current_user = 'at_migration_owner'" in upgrade
    for table in TABLES:
        assert f"pg_catalog.to_regclass('{table}')" in upgrade
        assert f"RAISE EXCEPTION 'Missing barlab reader object {table}';" in upgrade


def test_runbook_and_contract_name_the_seven_relations() -> None:
    runbook = Path("docs/runbooks/barlab-postgres-reader.md").read_text(
        encoding="utf-8"
    )
    contract = Path(
        "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")

    assert f"{PREVIOUS}:{REVISION}" in runbook
    for table in TABLES:
        assert f"('{table}')" in runbook
        assert f"`{table}`" in contract
    assert REVISION in contract
