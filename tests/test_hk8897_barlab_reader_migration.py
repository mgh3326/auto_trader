"""hk 8897: keep the barlab reader grants explicit, read-only and conditional."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261213_hk8897_barlab_reader"
PREVIOUS = "20261213_hk8874_minute_src"
ROLE = "at_barlab_reader"
LOGIN_ROLE = "barlab_reader_login"
TABLES = set(
    """
    public.kr_candles_1m_evidence public.us_candles_1m_evidence
    public.kr_candles_1d public.us_candles_1d public.crypto_candles_1d
    public.kr_candles_1d_revisions public.us_candles_1d_revisions
    public.crypto_candles_1d_revisions public.krx_official_daily
    public.krx_official_daily_market_completions public.kr_candles_1m
    public.us_candles_1m public.crypto_candles_1m public.crypto_instruments
    public.kr_symbol_universe public.us_symbol_universe
    public.upbit_symbol_universe public.symbol_sectors public.market_events
    public.market_event_values public.market_event_revisions
    public.kr_market_investor_net public.kr_market_investor_net_revisions
    public.kr_market_investor_intraday public.investor_flow_snapshots
    public.kr_short_selling_daily public.kr_securities_lending_daily
    public.kr_credit_trades_daily public.kr_program_trading_observations
    public.invest_momentum_event_snapshots public.daily_indicators
    public.kr_market_temperature public.technical_rating
    review.candidate_scoring_runs public.level_plan_batches public.level_plans
    research.kr_rsi_5m research.toss_investor_ranking_snapshots
    research.toss_investor_ranking_rows research.toss_sector_ranking_snapshots
    research.toss_sector_ranking_rows
    """.split()
)
EXPECTED_GRANTS = {
    "USAGE ON SCHEMA public, research, review",
    *(f"SELECT ON TABLE {table}" for table in TABLES),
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


def test_revision_follows_the_previous_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_upgrade_grants_only_usage_and_select_on_the_explicit_list() -> None:
    upgrade = offline_sql(_migration())

    assert len(TABLES) == 41
    grants = re.findall(r"\bGRANT\s+(.+?)\s+TO\s+(\w+);", upgrade)
    assert {grantee for _, grantee in grants} == {ROLE}
    assert {privilege for privilege, _ in grants} == EXPECTED_GRANTS
    assert len(grants) == len(EXPECTED_GRANTS)
    for forbidden in (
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
    skip = "RAISE WARNING 'barlab reader grants skipped: group or login is absent';"
    assert skip in upgrade
    first_grant = upgrade.index("GRANT USAGE")
    assert both_roles.end() < first_grant < upgrade.index(skip)
    assert "must be a NOLOGIN NOINHERIT unprivileged group" in upgrade
    assert "current_user = 'at_migration_owner'" in upgrade
    for table in TABLES:
        assert f"pg_catalog.to_regclass('{table}')" in upgrade
        assert f"RAISE EXCEPTION 'Missing barlab reader object {table}';" in upgrade


def test_runbook_pins_the_replay_range_and_admin_steps() -> None:
    runbook = Path("docs/runbooks/barlab-postgres-reader.md").read_text(
        encoding="utf-8"
    )

    assert f"{PREVIOUS}:{REVISION}" in runbook
    assert f"GRANT CONNECT ON DATABASE auto_trader TO {LOGIN_ROLE};" in runbook
    assert "WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;" in runbook
    assert "scram-sha-256" in runbook
    for table in TABLES:
        assert f"('{table}')" in runbook
