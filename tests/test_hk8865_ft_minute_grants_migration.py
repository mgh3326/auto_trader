"""hk 8865: keep Factortrail public minute grants explicit and conditional."""

import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261214_hk8865_ft_minute_grants"
PREVIOUS = "20261214_hk8857_writer_rcpt"
ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLES = {
    "public.kr_candles_1m",
    "public.us_candles_1m",
    "public.kr_candles_1m_evidence",
    "public.us_candles_1m_evidence",
    "public.kr_candles_5m",
    "public.kr_candles_15m",
    "public.kr_candles_30m",
    "public.kr_candles_1h",
    "public.us_candles_5m",
    "public.us_candles_15m",
    "public.us_candles_30m",
    "public.us_candles_1h",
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


def test_revision_follows_current_alembic_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_upgrade_grants_exactly_select_on_the_explicit_minute_relations() -> None:
    upgrade = offline_sql(_migration())

    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", upgrade))
    assert grants == {f"SELECT ON TABLE {table}" for table in TABLES}
    assert len(TABLES) == 12
    assert "GRANT USAGE" not in upgrade
    assert "ALL TABLES IN SCHEMA" not in upgrade


def test_downgrade_revokes_exactly_the_same_relations() -> None:
    migration = _migration()
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", offline_sql(migration)))
    revokes = set(
        re.findall(rf"REVOKE (.+?) FROM {ROLE};", _offline_downgrade(migration))
    )
    assert grants == {f"SELECT ON TABLE {table}" for table in TABLES}
    assert revokes == grants


def test_grants_require_both_factortrail_roles_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())

    assert f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'" in upgrade
    assert (
        f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'" in upgrade
    )
    assert (
        "RAISE WARNING 'Factortrail minute grants skipped: group or login is absent'"
        in upgrade
    )
    assert "pg_catalog.to_regclass('public.kr_candles_1m')" in upgrade
    assert "pg_catalog.to_regclass('public.us_candles_1h')" in upgrade
    assert "current_user = 'at_migration_owner'" in upgrade
    assert "RAISE EXCEPTION 'Missing Factortrail reader object" in upgrade
