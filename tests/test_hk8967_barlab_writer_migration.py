"""hk 8967: keep the barlab signal-table grants explicit and conditional."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261214_hk8967_barlab_writer"
PREVIOUS = "20261213_hk8716_research_public"
ROLE = "at_barlab_writer"
READER_ROLE = "at_barlab_reader"
READER_LOGIN = "barlab_reader_login"
TABLES = (
    "public.kr_signal_definitions",
    "public.kr_signal_runs",
    "public.kr_signal_events",
)
SEQUENCES = (
    "public.kr_signal_definitions_id_seq",
    "public.kr_signal_runs_id_seq",
    "public.kr_signal_events_id_seq",
)
EXPECTED_GRANTS = {
    "USAGE ON SCHEMA public",
    *(f"SELECT, INSERT ON TABLE {table}" for table in TABLES),
    *(f"USAGE, SELECT ON SEQUENCE {sequence}" for sequence in SEQUENCES),
}
EXPECTED_READER_GRANTS = {f"SELECT ON TABLE {table}" for table in TABLES}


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


def test_upgrade_grants_only_the_explicit_lists() -> None:
    upgrade = offline_sql(_migration())

    grants = re.findall(r"\bGRANT\s+(.+?)\s+TO\s+(\w+);", upgrade)
    by_role = {}
    for privilege, grantee in grants:
        by_role.setdefault(grantee, set()).add(privilege)
    assert set(by_role) == {ROLE, READER_ROLE}
    assert by_role[ROLE] == EXPECTED_GRANTS
    assert by_role[READER_ROLE] == EXPECTED_READER_GRANTS
    assert len(grants) == len(EXPECTED_GRANTS) + len(EXPECTED_READER_GRANTS)
    for forbidden in (
        "ALL TABLES IN SCHEMA",
        "ALTER DEFAULT PRIVILEGES",
        "CREATE ROLE",
    ):
        assert forbidden not in upgrade
    assert not re.search(
        r"GRANT\s+(?:ALL|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|CREATE)\b",
        upgrade,
    )


def test_downgrade_revokes_exactly_what_upgrade_grants() -> None:
    migration = _migration()
    downgrade = _offline_downgrade(migration)

    for role, expected in (
        (ROLE, EXPECTED_GRANTS),
        (READER_ROLE, EXPECTED_READER_GRANTS),
    ):
        assert set(re.findall(rf"REVOKE (.+?) FROM {role};", downgrade)) == expected
    assert not re.search(r"\bGRANT\b", downgrade)
    # The migration never creates or drops the admin-owned groups: the
    # production runner is NOCREATEROLE and holds no ADMIN OPTION on them, so a
    # DROP ROLE here would fail in production. Role removal is a runbook step.
    assert "DROP ROLE" not in downgrade
    assert "pg_auth_members" not in downgrade


def test_grants_require_their_roles_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())

    writer_gate = re.search(
        rf"IF EXISTS \(\s*SELECT 1 FROM pg_catalog\.pg_roles "
        rf"WHERE rolname = '{ROLE}'\s*\) THEN",
        upgrade,
    )
    assert writer_gate
    assert "RAISE WARNING 'barlab writer grants skipped: group is absent';" in upgrade
    assert writer_gate.end() < upgrade.index("GRANT USAGE")

    # The reader extension follows hk 8897: both group and login must exist.
    assert f"WHERE rolname = '{READER_ROLE}'" in upgrade
    assert f"WHERE rolname = '{READER_LOGIN}'" in upgrade
    assert (
        "RAISE WARNING 'barlab reader kr_signal grants skipped: "
        "group or login is absent';" in upgrade
    )
    reader_gate = re.search(
        rf"WHERE rolname = '{READER_ROLE}'\s*\) AND EXISTS \(\s*SELECT 1 "
        rf"FROM pg_catalog\.pg_roles WHERE rolname = '{READER_LOGIN}'",
        upgrade,
    )
    assert reader_gate
    first_reader_grant = upgrade.index(
        f"GRANT SELECT ON TABLE {TABLES[0]} TO {READER_ROLE};"
    )
    assert reader_gate.end() < first_reader_grant

    for role in (ROLE, READER_ROLE):
        assert f"'{role} must be a NOLOGIN NOINHERIT unprivileged group'" in upgrade
    assert "current_user = 'at_migration_owner'" in upgrade
    for name in (*TABLES, *SEQUENCES):
        assert f"pg_catalog.to_regclass('{name}')" in upgrade
    for label in ("barlab writer", "barlab reader"):
        for name in TABLES:
            assert f"RAISE EXCEPTION 'Missing {label} object {name}';" in upgrade
    for name in SEQUENCES:
        assert f"RAISE EXCEPTION 'Missing barlab writer object {name}';" in upgrade


def test_runbooks_pin_the_replay_range_and_admin_steps() -> None:
    writer_runbook = Path("docs/runbooks/barlab-postgres-writer.md").read_text(
        encoding="utf-8"
    )
    reader_runbook = Path("docs/runbooks/barlab-postgres-reader.md").read_text(
        encoding="utf-8"
    )

    assert f"{PREVIOUS}:{REVISION}" in writer_runbook
    assert (
        "GRANT CONNECT ON DATABASE auto_trader TO barlab_writer_login;"
        in writer_runbook
    )
    assert "WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;" in writer_runbook
    assert "scram-sha-256" in writer_runbook
    for table in TABLES:
        assert f"('{table}')" in writer_runbook
        assert f"('{table}')" in reader_runbook
    # The reader runbook's approved list grew by the three signal tables.
    assert "44 approved relations" in reader_runbook
