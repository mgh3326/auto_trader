"""hk 8203: the Factortrail board reader may SELECT the movers and daily closes."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261202_hk8203_mover_grants"
PREVIOUS = "20261202_hk8063_reduce_intent"
ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLES = {
    "public.invest_momentum_event_snapshots",
    "public.invest_momentum_event_runs",
    "public.kr_candles_1d",
    "public.krx_official_daily",
    "public.us_candles_1d",
    "public.symbol_sectors",
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def test_revision_chains_after_the_current_head() -> None:
    migration = ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION


def test_upgrade_grants_exactly_select_on_the_six_tables() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)

    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", upgrade))
    assert grants == {f"SELECT ON TABLE {table}" for table in TABLES}
    assert "USAGE" not in " ".join(grants)
    assert "GRANT USAGE" not in upgrade


def test_downgrade_revokes_exactly_the_same_grants() -> None:
    migration = _migration()
    downgrade_sql = offline_sql_downgrade(migration)

    revokes = set(re.findall(rf"REVOKE (.+?) FROM {ROLE};", downgrade_sql))
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", offline_sql(migration)))
    assert revokes == grants


def test_grants_are_conditional_on_the_group_and_the_login() -> None:
    upgrade = offline_sql(_migration())

    assert f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'" in upgrade
    assert (
        f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'" in upgrade
    )
    assert (
        "RAISE WARNING 'Factortrail mover grants skipped: group or login is absent'"
        in upgrade
    )
    assert "current_user = 'at_migration_owner'" in upgrade
    assert "RAISE EXCEPTION 'Missing Factortrail reader object" in upgrade


def test_source_has_no_write_sequence_schema_or_future_table_grants() -> None:
    source = Path(_migration().__file__).read_text(encoding="utf-8")

    assert not re.search(
        r"GRANT\s+(?:ALL|INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER|USAGE)\b",
        source,
    )
    assert "ALL TABLES IN SCHEMA" not in source
    assert "SEQUENCE" not in source
    assert "ON SCHEMA" not in source


def offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original
