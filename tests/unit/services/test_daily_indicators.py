"""Settled daily projections and their legacy calculation parity."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.mcp_server.tooling.market_data_indicators import _compute_indicators
from app.services.daily_indicators import (
    build_daily_indicators,
    project_indicators,
    read_daily_indicators,
)
from app.services.kr_signals import rules
from app.services.kr_signals.definitions import DEFINITIONS_V1, HIGH52, VOL

pytestmark = pytest.mark.unit


@pytest.fixture
def history():
    bars = []
    for index in range(255):
        close = 100 + index / 5 + index % 7
        volume = 1000 + index
        bars.append(
            {
                "open": close,
                "close": close,
                "high": close + 1,
                "low": close - 1,
                "volume": volume,
                "value": close * volume,
            }
        )
    return bars


@pytest.mark.parametrize("scale", [1, 1000], ids=["us", "kr"])
def test_unrounded_wilder_values_preserve_mcp_output(history, scale):
    for bar in history:
        for field in ("open", "close", "high", "low", "value"):
            bar[field] *= scale
    values = project_indicators(history)
    legacy = _compute_indicators(pd.DataFrame(history[-250:]), ["rsi", "sma", "atr"])
    assert values["close"] == Decimal(str(history[-1]["close"]))
    assert round(float(values["rsi14"]), 2) == legacy["rsi"]["14"]
    assert values["rsi14"] != Decimal(str(legacy["rsi"]["14"]))
    assert float(values["atr14"]) == legacy["atr"]["14"]
    for period in (20, 60, 120, 200):
        assert float(values[f"sma{period}"]) == pytest.approx(
            legacy["sma"][str(period)]
        )


def test_materialized_kr_high_and_volume_match_signal_rules(history):
    sessions = [date(2025, 1, 1) + timedelta(days=i) for i in range(len(history))]
    bars = {
        day: rules.Bar(
            session=day,
            **{k: Decimal(str(v)) for k, v in bar.items() if k != "value"},
        )
        for day, bar in zip(sessions, history, strict=True)
    }
    inp = rules.SymbolInput("005930", bars)
    high = rules.evaluate_high52(inp, sessions, DEFINITIONS_V1[HIGH52]).values
    volume = rules.evaluate_vol(inp, sessions, DEFINITIONS_V1[VOL]).values
    assert high is not None and volume is not None
    values = project_indicators(history)
    assert values["high52"] == Decimal(high["high_window"])
    assert values["days_since_high52"] == high["days_since_high"]
    assert values["volume_ratio20"].quantize(Decimal("0.0001")) == Decimal(
        volume["ratio"]
    )


def test_storage_preserves_decimals_before_signal_output_rounding(history):
    from app.services.daily_indicators import project_settled_indicators

    day = date(2026, 12, 10)
    records = _observations("kr", day, history)
    for record in records[-21:-1]:
        record["volume"] = "100000"
    records[-1]["volume"] = "179999"
    records[-1]["close"] = "152.800000000000000001"
    stored = project_settled_indicators("kr", "005930", day, records)
    assert stored["close"] == Decimal("152.800000000000000001")
    assert stored["volume_ratio20"] == Decimal("1.79999")
    assert stored["volume_ratio20"] < Decimal("1.8")


def test_short_history_records_missing_reasons(history):
    values = project_indicators(history[:1])
    for key in (
        "rsi14",
        "atr14",
        "high52",
        "return_1w",
        "median_turnover20",
        "volume_ratio20",
    ):
        assert values[key] is None
        assert values["missing_reasons"][key] == "insufficient_history"


@pytest.mark.asyncio
async def test_pit_read_rejects_same_day_kr_and_binds_strict_cutoff():
    db = AsyncMock()
    db.execute.return_value.mappings = MagicMock(return_value=[{"symbol": "005930"}])
    known = datetime(2026, 12, 11, 11, 0, tzinfo=UTC)
    assert (
        await read_daily_indicators(db, "kr", ["005930"], date(2026, 12, 11), known)
        == []
    )
    db.execute.assert_not_awaited()
    assert await read_daily_indicators(
        db, "kr", ["005930"], date(2026, 12, 10), known
    ) == [{"symbol": "005930"}]
    statement, bindings = db.execute.await_args.args
    assert "computed_at < :known_at" in str(statement)
    assert bindings["known_at"] == known


@pytest.mark.asyncio
async def test_builder_only_inserts_new_versions_and_dry_run_stays_read_only(history):
    db = AsyncMock()
    source = MagicMock()
    source.mappings.return_value = [
        {
            "symbol": "AAPL",
            "venue": "NASD",
            "bars": _observations("us", date(2026, 12, 10), history),
            "first_input_at": datetime(2025, 12, 10, tzinfo=UTC),
            "input_receipts": {},
            "latest_ingested_at": datetime(2026, 12, 10, 22, tzinfo=UTC),
            "input_fingerprint": "fingerprint",
        }
    ]
    db.execute.return_value = source
    day = date(2026, 12, 10)
    now = datetime(2026, 12, 11, 1, tzinfo=UTC)
    assert await build_daily_indicators(db, "us", day, now=now, dry_run=True) == 1
    db.execute.assert_awaited_once()
    assert "WHERE NOT EXISTS" in str(db.execute.await_args.args[0])
    db.reset_mock()
    assert await build_daily_indicators(db, "us", day, now=now) == 1
    insert, rows = db.execute.await_args.args
    assert "ON CONFLICT" in str(insert) and "DO NOTHING" in str(insert)
    assert rows[0]["input_fingerprint"] == "fingerprint"
    assert rows[0]["close"] == Decimal(str(history[-1]["close"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", [0, 3])
async def test_official_collector_builds_after_reconciliation_commit(
    monkeypatch, corrected
):
    from types import SimpleNamespace

    from app.services import daily_indicators
    from app.services.daily_candles.repository import DailyCandlesRepository
    from scripts.collect_krx_official_daily import _reconcile_daily_candles

    db = AsyncMock()
    day = date(2026, 12, 10)
    events = []

    async def reconcile(self, *, start, end):
        assert start == end == day
        events.append("reconcile")
        return SimpleNamespace(
            corrected=corrected, left_unverified=2, corrected_symbols=("005930",)
        )

    async def commit():
        events.append("commit")

    async def build(session, market, session_date, *, symbols):
        assert (session, market, session_date) == (db, "kr", day)
        assert symbols == ("005930",)
        events.append("build")
        return 4

    monkeypatch.setattr(DailyCandlesRepository, "reconcile_kr_with_official", reconcile)
    monkeypatch.setattr(daily_indicators, "refresh_daily_indicators", build)
    db.commit.side_effect = commit
    assert await _reconcile_daily_candles(db, day) == {
        "corrected": corrected,
        "left_unverified": 2,
        "daily_indicators_inserted": 4 if corrected else 0,
    }
    assert events == ["reconcile", "commit"] + (
        ["build", "commit"] if corrected else []
    )


def _observations(market, session, history):
    from app.services.market_events.session_calendar import trading_sessions_in_range

    dates = trading_sessions_in_range(market, session - timedelta(days=430), session)[
        -len(history) :
    ]
    return [
        {
            **bar,
            "time": f"{day}T00:00:00+00:00",
            "ingested_at": f"{day + timedelta(days=1)}T00:00:00+00:00",
            "first_received_at": None,
        }
        for day, bar in zip(dates, history, strict=True)
    ]


def test_kr_gap_refuses_shared_windows(history):
    from app.services import daily_indicators as service

    day = date(2026, 12, 10)
    records = _observations("kr", day, history)
    records.pop(-10)
    project = getattr(service, "project_settled_indicators", None)
    values = (
        project("kr", "005930", day, records)
        if project
        else service.project_indicators(records)
    )
    for field in ("high52", "low52", "days_since_high52", "volume_ratio20"):
        assert values[field] is None
        assert values["missing_reasons"][field] == "missing_session_bar"


def test_us_early_close_requires_post_close_observation(history):
    from app.services import daily_indicators as service

    day = date(2026, 11, 27)  # XNYS Thanksgiving Friday closes at 18:00 UTC.
    records = _observations("us", day, history)
    records[-1]["ingested_at"] = "2026-11-27T17:59:59+00:00"
    project = getattr(service, "project_settled_indicators", None)
    values = (
        project("us", "AAPL", day, records)
        if project
        else service.project_indicators(records)
    )
    for field in ("close", "rsi14", "atr14", "sma20", "volume_ratio20"):
        assert values[field] is None
        assert values["missing_reasons"][field] == "unsettled_bar"
    if project:
        records[-1]["ingested_at"] = "2026-11-27T18:00:00+00:00"
        assert project("us", "AAPL", day, records)["close"] == Decimal(
            str(history[-1]["close"])
        )


def test_kr_same_day_receipt_is_unsettled(history):
    from app.services.daily_indicators import project_settled_indicators

    day = date(2026, 12, 10)
    records = _observations("kr", day, history)
    records[-1]["ingested_at"] = "2026-12-10T11:00:00+00:00"
    values = project_settled_indicators("kr", "005930", day, records)
    for field in ("close", "high52", "volume_ratio20"):
        assert values[field] is None
        assert values["missing_reasons"][field] == "unsettled_bar"


@pytest.mark.asyncio
@pytest.mark.parametrize("market,symbol", [("kr", "005930"), ("us", "AAPL")])
async def test_refresh_rebuilds_trading_horizon_without_existing_snapshot(
    monkeypatch, market, symbol
):
    from app.services import daily_indicators as service

    db = AsyncMock()
    newest = date(2026, 12, 10)
    now = datetime(2026, 12, 11, 2, tzinfo=UTC)
    horizon = (
        service.trading_sessions_in_range(
            market,
            now.astimezone(service.MARKETS[market][1]).date()
            - timedelta(days=service.KR_OFFICIAL_RECONCILE_DAYS),
            newest,
        )
        if market == "kr"
        else service.settled_sessions(
            market, service.DAILY_CANDLE_SYNC_BARS_US, now=now
        )
    )
    result = [(day, symbol) for day in horizon]
    db.execute.return_value = result
    build = AsyncMock(return_value=0)
    monkeypatch.setattr(service, "build_daily_indicators", build)
    await service.refresh_daily_indicators(
        db, market, newest, symbols=[symbol], now=now
    )
    days = [call.args[2] for call in build.await_args_list]
    assert date(2026, 12, 8) in days
    assert days == sorted(set(days))
    assert days[-1] == newest
    db.execute.assert_awaited_once()
    assert db.execute.await_args.args[1]["symbols"] == [symbol]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_refresh_reads_windows_only_for_probe_matches(monkeypatch, changed):
    from app.services import daily_indicators as service

    day = date(2026, 12, 10)
    now = datetime(2026, 12, 11, 2, tzinfo=UTC)
    db = AsyncMock()
    db.execute.return_value = [(day, "AAPL")] if changed else []
    build = AsyncMock(return_value=1)
    monkeypatch.setattr(service, "build_daily_indicators", build)

    assert await service.refresh_daily_indicators(db, "us", day, now=now) == int(
        changed
    )
    db.execute.assert_awaited_once()
    if changed:
        build.assert_awaited_once_with(db, "us", day, symbols=["AAPL"], now=now)
    else:
        build.assert_not_awaited()


def test_migration_refuses_populated_downgrade_before_drop(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261211_hk8738_daily_indicators.py"
    )
    spec = importlib.util.spec_from_file_location("hk8738_downgrade_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    issued = []
    monkeypatch.setattr(module.op, "execute", issued.append)
    module.downgrade()
    assert "ACCESS EXCLUSIVE" in issued[0]
    assert "RAISE EXCEPTION" in issued[1]
    assert "DROP TABLE" in issued[2]


def test_us_liquidity_does_not_substitute_for_missing_exchange_session(history):
    from app.services.daily_indicators import project_settled_indicators

    day = date(2026, 12, 10)
    records = _observations("us", day, history)
    records.pop(-10)
    values = project_settled_indicators("us", "AAPL", day, records)
    for field in ("volume_ratio20", "median_turnover20"):
        assert values[field] is None
        assert values["missing_reasons"][field] == "missing_session_bar"


@pytest.mark.parametrize("market", ["kr", "us"])
def test_calendar_grid_rejects_gap_across_all_affected_fields(history, market):
    from app.services.daily_indicators import project_settled_indicators

    day = date(2026, 12, 10)
    records = _observations(market, day, history)
    records.pop(-4)
    values = project_settled_indicators(market, "005930", day, records)
    for field in (
        "median_turnover20",
        "high52",
        "low52",
        "days_since_high52",
        "volume_ratio20",
        "rsi14",
        "atr14",
        "sma20",
        "return_1w",
    ):
        assert values[field] is None
        assert values["missing_reasons"][field] == "missing_session_bar"
    assert values["close"] == Decimal(str(records[-1]["close"]))


@pytest.mark.parametrize("source", ["candle", "official"])
def test_nonfinite_kr_input_marks_window_invalid(history, source):
    from app.services.daily_indicators import project_settled_indicators

    day = date(2026, 12, 10)
    records = _observations("kr", day, history)
    if source == "candle":
        records[-4]["close"] = "NaN"
    else:
        records[-4]["official"] = {
            "open_price": None,
            "high_price": None,
            "low_price": None,
            "close_price": "NaN",
            "volume": None,
            "received_epoch": 1796900000,
            "first_received_at": "2026-12-11T00:00:00+00:00",
            "session_date": records[-4]["time"][:10],
            "symbol": "005930",
        }
    result = project_settled_indicators("kr", "005930", day, records)
    for field in ("high52", "rsi14", "median_turnover20", "volume_ratio20"):
        assert result[field] is None
        assert result["missing_reasons"][field] == "invalid_bar"
    assert result["close"] == Decimal(str(history[-1]["close"]))


@pytest.mark.asyncio
async def test_fingerprint_uses_explicit_official_epoch_and_calendar(monkeypatch):
    from app.services import daily_indicators as service

    db = AsyncMock()
    db.execute.return_value.mappings = MagicMock(return_value=[])
    day = date(2026, 12, 10)
    now = datetime(2026, 12, 11, tzinfo=UTC)
    assert (
        await service.build_daily_indicators(db, "kr", day, now=now, dry_run=True) == 0
    )
    stmt, params = db.execute.await_args.args
    assert "extract(epoch FROM o.first_received_at)" in str(stmt)
    assert "to_jsonb(o)" not in str(stmt)
    assert params["sessions"][-1] == day


def test_numeric_migration_leaves_v1_storage_intact(monkeypatch):
    from pathlib import Path
    from runpy import run_path

    migration = run_path(
        str(
            Path(__file__).resolve().parents[3]
            / "alembic/versions/20261211_hk8739_indicator_numeric.py"
        )
    )
    execute = MagicMock()
    monkeypatch.setattr(migration["op"], "execute", execute)
    migration["upgrade"]()
    upgrade = "\n".join(call.args[0] for call in execute.call_args_list)
    execute.reset_mock()
    migration["downgrade"]()
    downgrade = "\n".join(call.args[0] for call in execute.call_args_list)
    assert "ADD COLUMN atr14_numeric numeric" in upgrade
    assert "DROP COLUMN atr14_numeric" in downgrade
    assert "ALTER COLUMN" not in upgrade + downgrade


@pytest.mark.asyncio
async def test_optional_indicator_lookup_rolls_back_savepoint_on_query_error(
    monkeypatch,
):
    from contextlib import asynccontextmanager

    from sqlalchemy.exc import OperationalError

    from app.services import daily_indicators as service

    rolling_back = []
    db = MagicMock()

    @asynccontextmanager
    async def savepoint():
        try:
            yield
        except OperationalError:
            rolling_back.append(True)
            raise

    db.begin_nested.side_effect = savepoint
    read = AsyncMock(
        side_effect=OperationalError("SELECT", {}, RuntimeError("timeout"))
    )
    monkeypatch.setattr(service, "read_daily_indicators", read)
    day = date(2026, 12, 10)
    now = datetime(2026, 12, 11, tzinfo=UTC)
    assert (
        await service.read_optional_daily_indicators(db, "kr", ["005930"], day, now)
        == []
    )
    assert rolling_back == [True]
    read.assert_awaited_once_with(db, "kr", ["005930"], day, now)
    db.rollback.assert_not_called()
