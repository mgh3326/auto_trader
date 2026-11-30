import re

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import (
    AUCTION_REVISION,
    AUCTION_TABLE,
    ROOT,
    SNAPSHOT,
    WRITER_REVISION,
    build_snapshot,
    offline_sql,
    render_snapshot,
)

pytestmark = pytest.mark.unit


def test_market_data_schema_snapshot_is_current():
    assert SNAPSHOT.read_text(encoding="utf-8") == render_snapshot(), (
        "Regenerate with uv run python -m scripts.export_market_data_schema"
    )


def test_market_data_permission_scope_and_downgrade(monkeypatch):
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(WRITER_REVISION).module
    snapshot = build_snapshot()

    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)

    assert "CREATE ROLE at_marketdata_writer NOLOGIN" in upgrade
    assert "CREATE ROLE" not in downgrade
    assert "DROP ROLE" not in downgrade

    grants = set(re.findall(r"GRANT (.+?) TO at_marketdata_writer;", upgrade))
    revokes = set(re.findall(r"REVOKE (.+?) FROM at_marketdata_writer;", downgrade))
    assert grants == revokes
    daily_revisions = {
        f"public.{market}_candles_1d_revisions" for market in ("crypto", "kr", "us")
    }
    assert grants == {
        "USAGE ON SCHEMA public, research",
        *(
            f"SELECT, INSERT ON TABLE {table}"
            for table in snapshot.keys() - daily_revisions - {AUCTION_TABLE}
        ),
        *(f"SELECT ON TABLE {table}" for table in daily_revisions),
        "SELECT, INSERT ON TABLE public.crypto_instruments",
        "USAGE ON SEQUENCE public.crypto_instruments_id_seq",
        "SELECT ON TABLE public.operator_watchlist_current",
        "SELECT ON TABLE public.kr_symbol_universe",
        "SELECT ON TABLE public.upbit_symbol_universe",
        "SELECT ON TABLE public.us_symbol_universe",
    }


def test_us_minute_venue_check_accepts_kis_day():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    expand = directory.get_revision("20261127_hk7037_us_kis_day")
    validate = directory.get_revision("20261127_hk7037_us_kis_day_val")
    assert validate.down_revision == expand.revision
    assert (
        "CHECK (venue IN ('NASD', 'NYSE', 'AMEX', 'TOSS_INTEGRATED', 'KIS_DAY'))"
        in offline_sql(expand.module)
    )
    assert "VALIDATE CONSTRAINT ck_research_us_candles_1m_venue" in offline_sql(
        validate.module
    )


def test_missing_role_without_bootstrap_privilege_reports_skipped_grants():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(WRITER_REVISION).module
    assert (
        "RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent'"
        in offline_sql(migration)
    )


def test_auction_revision_grants_writer_and_repeats_the_skip_warning():
    """hk 7488's grant replay cannot reach the auction table (hk 7543)."""
    directory = ScriptDirectory(str(ROOT / "alembic"))
    writer = directory.get_revision(WRITER_REVISION).module
    assert AUCTION_TABLE not in writer.INSERTABLE_CHART_TABLES
    upgrade = offline_sql(directory.get_revision(AUCTION_REVISION).module)
    assert (
        f"GRANT SELECT, INSERT ON TABLE {AUCTION_TABLE} TO at_marketdata_writer;"
        in upgrade
    )
    assert (
        "RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent'"
        in upgrade
    )
