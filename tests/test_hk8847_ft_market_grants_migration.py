"""hk 8847: the Factortrail board reader may SELECT the market-context tables."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261213_hk8847_ft_market_grants"
PREVIOUS = "20261212_hk8793_binance_demo"
ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"
TABLES = {
    "public.crypto_insight_snapshots",
    "public.kr_market_investor_net",
    "public.kr_market_investor_net_revisions",
    "public.kr_market_investor_intraday",
    "public.kr_program_trading_observations",
    "public.kr_short_selling_daily",
    "public.kr_securities_lending_daily",
    "public.kr_credit_trades_daily",
    "public.investor_flow_snapshots",
    "public.kofia_market_funds_daily",
    "public.kofia_credit_balance_daily",
    "public.kofia_securities_lending_daily",
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def test_revision_chains_after_the_current_head() -> None:
    migration = ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION


def test_the_revision_is_in_the_single_alembic_line() -> None:
    # Later migrations may extend the chain; it must stay one line through this one.
    directory = ScriptDirectory(str(ROOT / "alembic"))
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_upgrade_grants_exactly_select_on_the_twelve_tables() -> None:
    upgrade = offline_sql(_migration())

    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", upgrade))
    assert grants == {f"SELECT ON TABLE {table}" for table in TABLES}
    assert len(TABLES) == 12
    assert "USAGE" not in " ".join(grants)
    assert "GRANT USAGE" not in upgrade


def test_downgrade_revokes_exactly_the_same_grants() -> None:
    migration = _migration()
    revokes = set(
        re.findall(rf"REVOKE (.+?) FROM {ROLE};", offline_sql_downgrade(migration))
    )
    grants = set(re.findall(rf"GRANT (.+?) TO {ROLE};", offline_sql(migration)))
    assert revokes == grants


def test_grants_are_conditional_on_the_group_and_the_login() -> None:
    upgrade = offline_sql(_migration())

    assert f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'" in upgrade
    assert (
        f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'" in upgrade
    )
    assert (
        "RAISE WARNING 'Factortrail market grants skipped: group or login is absent'"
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
