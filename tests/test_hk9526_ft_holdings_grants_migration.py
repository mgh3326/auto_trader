"""hk 9526: the Factortrail reader may SELECT holdings snapshots."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9526_ft_holdings_grants"
PREVIOUS = "20261217_hk9273_noretention"
ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLE = "review.candidate_scoring_holdings"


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


def test_revision_follows_current_head_and_is_the_only_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    assert directory.get_heads() == [REVISION]


def test_upgrade_grants_only_select_on_holdings_snapshot() -> None:
    upgrade = offline_sql(_migration())
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", upgrade))
    assert grants == {f"SELECT ON TABLE {TABLE}"}
    assert "GRANT USAGE" not in upgrade
    assert "ALL TABLES IN SCHEMA" not in upgrade


def test_downgrade_revokes_the_same_select_grant() -> None:
    migration = _migration()
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", offline_sql(migration)))
    revokes = set(
        re.findall(rf"REVOKE (.+?) FROM {ROLE};", _offline_downgrade(migration))
    )
    assert grants == {f"SELECT ON TABLE {TABLE}"}
    assert revokes == grants


def test_grant_requires_both_roles_and_warns_when_missing() -> None:
    upgrade = offline_sql(_migration())
    assert f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'" in upgrade
    assert (
        f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'" in upgrade
    )
    assert (
        "RAISE WARNING 'Factortrail holdings grants skipped: group or login is absent'"
        in upgrade
    )
    assert f"pg_catalog.to_regclass('{TABLE}')" in upgrade


def test_source_has_no_other_privilege_scope() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")
    assert not re.search(
        r"GRANT\s+(?:ALL|INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|USAGE)\b",
        source,
    )
    assert "ALL TABLES IN SCHEMA" not in source
    assert "SEQUENCE" not in source
    assert "ON SCHEMA" not in source
