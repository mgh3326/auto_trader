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
def test_materialized_math_matches_mcp(history, scale):
    for bar in history:
        for field in ("open", "close", "high", "low", "value"):
            bar[field] *= scale
    values = project_indicators(history)
    legacy = _compute_indicators(pd.DataFrame(history[-250:]), ["rsi", "sma", "atr"])
    assert values["close"] == history[-1]["close"]
    assert values["rsi14"] == legacy["rsi"]["14"]
    assert values["atr14"] == legacy["atr"]["14"]
    for period in (20, 60, 120, 200):
        assert values[f"sma{period}"] == legacy["sma"][str(period)]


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
    assert values["high52"] == float(high["high_window"])
    assert values["days_since_high52"] == high["days_since_high"]
    assert values["volume_ratio20"] == float(volume["ratio"])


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
            "bars": history,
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
    assert rows[0]["close"] == history[-1]["close"]


@pytest.mark.asyncio
async def test_official_collector_builds_after_reconciliation_commit(monkeypatch):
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
        return SimpleNamespace(corrected=3, left_unverified=2)

    async def commit():
        events.append("commit")

    async def build(session, market, session_date):
        assert (session, market, session_date) == (db, "kr", day)
        events.append("build")
        return 4

    monkeypatch.setattr(DailyCandlesRepository, "reconcile_kr_with_official", reconcile)
    monkeypatch.setattr(daily_indicators, "build_daily_indicators", build)
    db.commit.side_effect = commit
    assert await _reconcile_daily_candles(db, day) == {
        "corrected": 3,
        "left_unverified": 2,
        "daily_indicators_inserted": 4,
    }
    assert events == ["reconcile", "commit", "build", "commit"]
