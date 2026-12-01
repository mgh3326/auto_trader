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


def test_revision_chains_after_current_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == "20261201_hk7715_market_events"
    assert migration.revision == REVISION


def test_upgrade_grants_only_select_on_the_explicit_table_list(monkeypatch) -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)

    assert f"CREATE ROLE {ROLE} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE" in upgrade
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
