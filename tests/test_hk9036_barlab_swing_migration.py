"""hk 9036: keep the barlab swing-table grants explicit, insert-only and conditional."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261214_hk9036_barlab_swing"
PREVIOUS = "20261214_hk9031_barlab_rating"
ROLE = "at_barlab_writer"
TABLES = (
    "public.kr_swing_signals",
    "public.kr_swing_outcomes",
    "public.kr_swing_entries",
    "public.kr_swing_sessions",
)
SEQUENCES = (
    "public.kr_swing_signals_id_seq",
    "public.kr_swing_outcomes_id_seq",
)
EXPECTED_GRANTS = {
    *(f"SELECT, INSERT ON TABLE {table}" for table in TABLES),
    *(f"USAGE, SELECT ON SEQUENCE {sequence}" for sequence in SEQUENCES),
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
    assert migration.down_revision == PREVIOUS
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_upgrade_grants_only_select_insert_on_the_explicit_list() -> None:
    upgrade = offline_sql(_migration())

    grants = re.findall(r"\bGRANT\s+(.+?)\s+TO\s+(\w+);", upgrade)
    assert {grantee for _, grantee in grants} == {ROLE}
    assert {privilege for privilege, _ in grants} == EXPECTED_GRANTS
    assert len(grants) == len(EXPECTED_GRANTS)
    for forbidden in (
        "ALL TABLES IN SCHEMA",
        "ALTER DEFAULT PRIVILEGES",
        "CREATE ROLE",
        "USAGE ON SCHEMA",
    ):
        assert forbidden not in upgrade
    assert not re.search(
        r"GRANT\s+(?:ALL|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|CREATE)\b",
        upgrade,
    )


def test_downgrade_revokes_exactly_what_upgrade_grants() -> None:
    downgrade = _offline_downgrade(_migration())

    assert set(re.findall(rf"REVOKE (.+?) FROM {ROLE};", downgrade)) == EXPECTED_GRANTS
    assert not re.search(r"\bGRANT\b", downgrade)
    assert "DROP ROLE" not in downgrade
    assert "pg_auth_members" not in downgrade


def test_grants_require_the_group_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())

    group_gate = re.search(
        rf"IF EXISTS \(\s*SELECT 1 FROM pg_catalog\.pg_roles "
        rf"WHERE rolname = '{ROLE}'\s*\) THEN",
        upgrade,
    )
    assert group_gate
    skip = "RAISE WARNING 'barlab swing writer grants skipped: group is absent';"
    assert skip in upgrade
    assert (
        group_gate.end() < upgrade.index("GRANT SELECT, INSERT") < upgrade.index(skip)
    )
    assert "must be a NOLOGIN NOINHERIT unprivileged group" in upgrade
    assert "current_user = 'at_migration_owner'" in upgrade
    for name in (*TABLES, *SEQUENCES):
        assert f"pg_catalog.to_regclass('{name}')" in upgrade
        assert f"RAISE EXCEPTION 'Missing barlab writer object {name}';" in upgrade


def test_runbook_names_the_swing_tables_and_the_revision_range() -> None:
    runbook = Path("docs/runbooks/barlab-postgres-writer.md").read_text(
        encoding="utf-8"
    )

    assert f"{PREVIOUS}:{REVISION}" in runbook
    for table in (*TABLES, *SEQUENCES):
        assert f"public.{table.split('.')[-1]}" in runbook
