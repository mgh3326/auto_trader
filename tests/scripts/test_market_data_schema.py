import re

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import (
    AUCTION_REVISION,
    AUCTION_TABLE,
    MARKET_EVENTS_TABLE,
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
            for table in snapshot.keys()
            - daily_revisions
            - {AUCTION_TABLE, MARKET_EVENTS_TABLE}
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


def test_market_events_writer_grants_and_downgrade(monkeypatch):
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision("20261201_hk7715_market_events").module
    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)

    role_guard = (
        "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer'"
    )
    assert re.search(
        r"has_any_column_privilege\(\s*'at_marketdata_writer', 'public.market_events', 'UPDATE'",
        upgrade,
    )
    assert re.search(
        r"has_table_privilege\(\s*'at_marketdata_writer', 'public.market_events', 'DELETE'",
        upgrade,
    )
    assert (
        "RAISE EXCEPTION 'at_marketdata_writer already has UPDATE or DELETE" in upgrade
    )
    expected = {
        "SELECT, INSERT ON TABLE public.market_events",
        "USAGE ON SEQUENCE public.market_events_id_seq",
    }
    for sql, verb, direction in (
        (upgrade, "GRANT", "TO"),
        (downgrade, "REVOKE", "FROM"),
    ):
        assert sql.index(role_guard) < sql.index(verb) < sql.rindex("END IF;")
        assert (
            set(re.findall(rf"{verb} (.+?) {direction} at_marketdata_writer;", sql))
            == expected
        )
    assert (
        "RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent'"
        in upgrade
    )


def test_upbit_minute_holdings_snapshot_grant_is_table_scoped(monkeypatch):
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision("20261204_hk8394_mdata_holdings").module
    upgrade = offline_sql(migration)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)

    schema_grant = "GRANT USAGE ON SCHEMA review TO at_marketdata_writer;"
    table_grant = (
        "GRANT SELECT ON TABLE review.account_value_snapshots TO at_marketdata_writer;"
    )
    schema_revoke = "REVOKE USAGE ON SCHEMA review FROM at_marketdata_writer;"
    table_revoke = "REVOKE SELECT ON TABLE review.account_value_snapshots FROM at_marketdata_writer;"
    assert upgrade.count(schema_grant) == 1
    assert upgrade.count(table_grant) == 1
    assert downgrade.count(schema_revoke) == 1
    assert downgrade.count(table_revoke) == 1
    role_guard = "rolname = 'at_marketdata_writer'"
    assert role_guard in upgrade
    assert (
        upgrade.index(role_guard)
        < upgrade.index(schema_grant)
        < upgrade.index(table_grant)
    )
    assert downgrade.index(role_guard) < min(
        downgrade.index(table_revoke), downgrade.index(schema_revoke)
    )
    assert (
        "RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent'"
        in upgrade
    )
    assert "CREATE ROLE" not in upgrade
    assert "ALTER DEFAULT PRIVILEGES" not in upgrade


def test_market_events_export_contains_dart_columns():
    table = build_snapshot()[MARKET_EVENTS_TABLE]
    columns = table["columns"]
    for name in ("source", "category", "market"):
        assert columns[name] == {"type": "text", "nullable": False}
    for name in (
        "source_event_id",
        "symbol",
        "group_key",
        "source_url",
        "published_precision",
        "published_offset",
    ):
        assert columns[name] == {"type": "text", "nullable": True}
    assert columns["published_date"] == {"type": "date", "nullable": True}
    assert columns["raw_payload_json"] == {"type": "jsonb", "nullable": True}
    for name in ("first_received_at", "published_at"):
        assert columns[name] == {"type": "timestamp with time zone", "nullable": True}
    assert {"kind": "primary_key", "columns": ["id"]} in table["keys"]


@pytest.mark.parametrize(
    ("market", "partition", "day"),
    [("kr", "venue", "session_date_kst"), ("us", "exchange", "session_date")],
)
def test_operational_minute_cutover_preserves_keys_and_receipts(market, partition, day):
    from scripts.export_market_data_schema import PUBLIC_MINUTES_REVISION

    directory = ScriptDirectory(str(ROOT / "alembic"))
    sql = offline_sql(directory.get_revision(PUBLIC_MINUTES_REVISION).module)
    minute = f"{market}_candles_1m"
    public = f"public.{minute}"
    snapshot = build_snapshot()[public]
    for column in (
        "value",
        day,
        "session_segment",
        "source",
        "retrieved_at",
        "batch_id",
        "receipt_ohlcv",
    ):
        assert snapshot["columns"][column]["nullable"]
    assert {"kind": "unique", "columns": ["time", "symbol", partition]} in snapshot[
        "keys"
    ]
    assert f"CREATE INDEX ix_{minute}_session_symbol ON {public} ({day}, symbol)" in sql
    assert (
        f"CREATE INDEX ix_{minute}_source_batch ON {public} (source, batch_id)" in sql
    )
    assert f"CREATE INDEX ix_{minute}_retrieved_at ON {public} (retrieved_at)" in sql
    assert f"GRANT SELECT, INSERT ON {public} TO at_app" in sql
    assert "WHERE rolname = 'at_app'" in sql
    bridge = f"AFTER INSERT ON research.{minute}"
    copy = (
        f"FROM research.{minute}\n"
        "                WHERE time_utc >= CURRENT_TIMESTAMP - INTERVAL '90 days'"
    )
    assert sql.index(bridge) < sql.index(copy)
    assert f"ON CONFLICT (time, symbol, {partition}) DO UPDATE SET" in sql
    assert f"CREATE VIEW {public}_evidence AS" in sql
    assert (
        f"CREATE TRIGGER guard_{minute}_update BEFORE INSERT OR UPDATE ON {public}"
        in sql
    )
    assert "IF TG_OP = 'INSERT' THEN" in sql
    assert "IF NEW.batch_id IS NULL AND (" in sql
    assert "NEW.time + INTERVAL '1 minute' > statement_timestamp()" in sql
    assert "OR NEW.retrieved_at IS NOT NULL" in sql
    assert "OR NEW.receipt_ohlcv IS NOT NULL" in sql
    assert "NEW.close := (NEW.receipt_ohlcv ->> 3)::numeric;" in sql
    assert f"GRANT SELECT ON {public}_evidence TO at_app;" in sql
    assert (
        f"GRANT UPDATE ({day}, session_segment, source, retrieved_at, batch_id, receipt_ohlcv)"
        f"\n                        ON {public} TO at_app;" in sql
    )
    assert "NEW.value)" in sql and "OLD.value)" in sql
    assert "RETURN NULL;" in sql
    assert "LEAST((SELECT max(time)" not in sql
    segments = {
        "kr": "'KRX_REGULAR', 'KRX_AFTER', 'NXT_PRE', 'NXT_OVERLAP', 'NXT_POST', 'UNKNOWN'",
        "us": "'US_PRE', 'US_REGULAR', 'US_POST', 'US_DAY', 'UNKNOWN'",
    }
    sources = {
        "kr": "'KIWOOM', 'KIS', 'TOSS', 'UNKNOWN'",
        "us": "'KIS', 'TOSS', 'YAHOO', 'UNKNOWN'",
    }
    assert (
        f"ALTER TABLE {public} ADD CHECK (session_segment IN ({segments[market]}));"
        in sql
    )
    assert f"ALTER TABLE {public} ADD CHECK (source IN ({sources[market]}));" in sql
    assert f"NEW.{day}" in sql
    assert "NEW.retrieved_at, NEW.batch_id" in sql
    assert (
        "CHECK (exchange IN ('NASD', 'NYSE', 'AMEX', 'TOSS_INTEGRATED', 'KIS_DAY'))"
        in sql
    )
    assert "DROP MATERIALIZED VIEW" not in sql
    assert "remove_retention_policy" not in sql


def test_app_uses_only_public_equity_minute_tables():
    forbidden = re.compile(r"research\.(?:kr|us|\{market\})_candles_1m\b")
    assert [
        str(path.relative_to(ROOT))
        for path in (ROOT / "app").rglob("*.py")
        if forbidden.search(path.read_text(encoding="utf-8"))
    ] == []


def test_rollback_reconciles_both_equity_receipt_views():
    sql = (ROOT / "scripts/sql/hk8715_rollback_minutes.sql").read_text()
    for market in ("kr", "us"):
        assert f"INSERT INTO research.{market}_candles_1m" in sql
        assert f"FROM public.{market}_candles_1m_evidence" in sql
    assert sql.count("ON CONFLICT (time_utc, symbol, venue) DO UPDATE SET") == 2
    assert sql.count("retrieved_at IS NOT NULL") == 4
    assert (
        sql.count("p.value IS NOT NULL AND r.value IS NOT NULL AND p.value <> r.value")
        == 2
    )
    assert sql.count("r.retrieved_at <= p.retrieved_at") == 2
    assert "Application rollback requires the minute guard owner" in sql
    limit = "SET LOCAL timescaledb.max_tuples_decompressed_per_dml_transaction = 0;"
    assert (
        sql.index("BEGIN;")
        < sql.index(limit)
        < sql.index("UPDATE public.kr_candles_1m")
    )
    assert (
        sql.index(limit)
        < sql.index("UPDATE public.us_candles_1m")
        < sql.index("COMMIT;")
    )
    assert "Research and public receipts disagree; application rollback blocked" in sql
    assert sql.endswith("COMMIT;\n")
