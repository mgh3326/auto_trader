"""hk 7788: keep the Factortrail reader role's PostgreSQL ACL explicit."""

import re
from pathlib import Path

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261201_hk7788_ft_reader"
ROLE = "at_factortrail_reader"
TABLES = {
    "review.candidate_scoring_runs",
    "research.kr_candles_1m",
    "research.us_candles_1m",
    "public.crypto_candles_1m",
    "public.market_events",
    "public.market_event_values",
    "public.kr_symbol_universe",
    "public.us_symbol_universe",
    "public.upbit_symbol_universe",
}
ALLOWED_TABLES = TABLES | {
    "public.crypto_instruments",
}
HK9610_TABLES = {
    "review.mock_strategy_orders",
    "review.zone_ladder_mock_candidates",
    "public.krx_official_daily_market_completions",
}
IDENTITY_COLUMNS = "SELECT (id, venue, venue_symbol) ON TABLE public.crypto_instruments"


def test_revision_chains_after_current_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == "20261201_hk7786_scoring_holdings"
    assert migration.revision == REVISION


def test_upgrade_grants_only_select_on_the_explicit_table_list(monkeypatch) -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)

    assert (
        f"CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE"
        in upgrade
    )
    assert "NOREPLICATION NOBYPASSRLS" in upgrade
    assert (
        "GRANT USAGE ON SCHEMA public, research, review TO at_factortrail_reader;"
        in upgrade
    )
    assert "to_regclass('review.candidate_scoring_runs')" in upgrade
    assert (
        "RAISE WARNING 'Factortrail reader grants skipped: at_factortrail_reader is absent'"
        in upgrade
    )

    grants = set(re.findall(r"GRANT (.+?) TO at_factortrail_reader;", upgrade))
    revokes = set(re.findall(r"REVOKE (.+?) FROM at_factortrail_reader;", downgrade))
    assert grants == {
        "USAGE ON SCHEMA public, research, review",
        *(f"SELECT ON TABLE {table}" for table in TABLES),
        IDENTITY_COLUMNS,
    }
    assert revokes == grants


def test_role_bootstrap_and_new_table_list_are_fail_closed() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    source = (
        migration.__doc__ + "\n" + Path(migration.__file__).read_text(encoding="utf-8")
    )
    assert "current_user = 'at_migration_owner'" in source
    assert "RAISE EXCEPTION 'Missing Factortrail reader object" in source
    assert not re.search(
        r"GRANT\s+(?:ALL|INSERT|UPDATE|DELETE|TRUNCATE|REFERENCES|TRIGGER)\b", source
    )
    hk9610 = directory.get_revision("20261221_hk9610_mock_grants").module
    assert set(migration.ALLOWED_TABLES) == ALLOWED_TABLES
    assert set(migration.ALLOWED_TABLES) | set(hk9610.TABLES) == (
        ALLOWED_TABLES | HK9610_TABLES
    )
    assert set(hk9610.TABLES) == HK9610_TABLES


def test_split_runner_skips_absent_role_and_existing_roles_are_checked() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    upgrade = offline_sql(migration)
    runbook = Path("docs/runbooks/factortrail-postgres-reader.md").read_text(
        encoding="utf-8"
    )

    assert (
        "RAISE WARNING 'Factortrail reader grants skipped: at_factortrail_reader is absent'"
        in upgrade
    )
    assert (
        "Bootstrap at_factortrail_reader before running this migration" not in upgrade
    )
    assert "NOLOGIN NOINHERIT" in upgrade
    assert (
        "RAISE WARNING 'Factortrail reader grants skipped: factortrail_board_login is absent'"
        in upgrade
    )
    assert (
        "Provision factortrail_board_login before applying Factortrail reader grants"
        not in upgrade
    )
    assert "rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb" in upgrade
    assert "must not inherit another role" in upgrade
    assert "may only be inherited by factortrail_board_login" in upgrade
    assert (
        "factortrail_board_login must inherit no role except at_factortrail_reader"
        in upgrade
    )
    assert (
        "has_any_column_privilege('at_factortrail_reader', c.oid, 'UPDATE')" in upgrade
    )
    assert (
        "has_sequence_privilege('factortrail_board_login', c.oid, 'USAGE')" in upgrade
    )
    assert "has_schema_privilege('factortrail_board_login', n.oid, 'CREATE')" in upgrade
    assert "has SELECT outside the approved table list" in upgrade
    assert "crypto identity SELECT exceeds the approved columns" in upgrade
    assert "GRANT CONNECT ON DATABASE auto_trader TO factortrail_board_login" in runbook
    assert "20261201_hk7786_scoring_holdings:20261201_hk7788_ft_reader" in runbook
