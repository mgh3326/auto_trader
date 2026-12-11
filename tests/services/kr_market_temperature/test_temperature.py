from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import kr_market_temperature as temperature
from app.services.daily_indicators import project_indicators

DAY = date(2026, 12, 8)
SESSIONS = [
    DAY - timedelta(days=i)
    for i in range(380, -1, -1)
    if (DAY - timedelta(days=i)).weekday() < 5
]


def bar(close=100, high=100, *, settled=True):
    return temperature.Bar(Decimal(close), Decimal(high), settled)


def test_component_shares_and_denominators():
    base = dict.fromkeys(SESSIONS, bar())
    positive = {**base, SESSIONS[-2]: bar(99), DAY: bar(105, 110)}
    negative = {**base, DAY: bar(90)}
    recent_listing = {DAY: bar(100)}
    values, counts = temperature.calculate_temperature(
        {"up": positive, "down": negative, "listing": recent_listing}, SESSIONS
    )
    assert values == dict.fromkeys(temperature.COMPONENTS, 50) | {
        "overheat_minus_oversold": 0
    }
    for count in counts.values():
        assert count == {"checked": 2, "excluded": {"insufficient_history": 1}}


def test_short_history_excludes_only_components_that_need_longer_windows():
    series = dict.fromkeys(SESSIONS[-20:], bar())
    values, counts = temperature.calculate_temperature(
        {"stock": series | {DAY: bar(90)}}, SESSIONS
    )
    assert values == {
        "long_trend": None,
        "short_trend": 0,
        "rising_share": 0,
        "near_high": None,
        "overheat_minus_oversold": -100,
    }
    assert counts["near_high"]["excluded"] == {"insufficient_history": 1}


@pytest.mark.parametrize(
    "component,missing,override,reason",
    [
        ("rising_share", DAY, None, "missing_session_bar"),
        ("rising_share", DAY, bar(settled=False), "unsettled_bar"),
        ("rising_share", SESSIONS[-2], bar(settled=False), "unsettled_bar"),
        ("rising_share", SESSIONS[-2], None, "missing_history_bar"),
        ("long_trend", SESSIONS[-10], bar("NaN"), "invalid_price"),
        ("near_high", SESSIONS[-7], bar(high=0), "invalid_price"),
        ("overheat_minus_oversold", None, None, "undefined_rsi"),
    ],
)
def test_exclusion_reason(component, missing, override, reason):
    series = dict.fromkeys(SESSIONS, bar())
    if missing is not None:
        if override is None:
            del series[missing]
        else:
            series[missing] = override
    values, counts = temperature.calculate_temperature({"stock": series}, SESSIONS)
    assert values[component] is None
    assert counts[component] == {"checked": 0, "excluded": {reason: 1}}


def test_ties_and_near_high_inclusive_boundary():
    series = dict.fromkeys(SESSIONS, bar(95, 100))
    values, _ = temperature.calculate_temperature({"stock": series}, SESSIONS)
    assert values == {
        "long_trend": 0,
        "short_trend": 0,
        "rising_share": 0,
        "near_high": 100,
        "overheat_minus_oversold": None,
    }


def test_rsi_inclusive_thresholds_and_net_points(monkeypatch):
    series = dict.fromkeys(SESSIONS, bar())
    for last_rsi, expected in [(70, 100), (30, -100), (50, 0)]:
        observed = []

        def rsi(closes, observed=observed, last_rsi=last_rsi):
            observed.append(len(closes))
            return temperature.pd.Series([last_rsi])

        monkeypatch.setattr(temperature, "calculate_rsi_series", rsi)
        values, _ = temperature.calculate_temperature({"stock": series}, SESSIONS)
        assert values["overheat_minus_oversold"] == expected
        assert observed == [250]


def test_stored_rsi_preserves_components_and_exclusion_counts(monkeypatch):
    prices = [bar(100 + i % 7) for i in range(len(SESSIONS))]
    universe = {"stock": dict(zip(SESSIONS, prices, strict=True))}
    stored = project_indicators([{"close": item.close} for item in prices])
    expected = temperature.calculate_temperature(universe, SESSIONS)
    original = temperature.calculate_rsi_series
    calls = []

    def calculate(close):
        calls.append(len(close))
        return original(close)

    monkeypatch.setattr(temperature, "calculate_rsi_series", calculate)
    assert (
        temperature.calculate_temperature(universe, SESSIONS, {"stock": stored})
        == expected
    )
    assert calls == []
    revised = {"stock": universe["stock"] | {DAY: bar(1010)}}
    assert temperature.calculate_temperature(revised, SESSIONS, {"stock": stored}) == (
        temperature.calculate_temperature(revised, SESSIONS)
    )
    assert calls == [250, 250]


def test_composite_v1():
    values = dict(
        zip(temperature.COMPONENTS, (18.6, 72.4, 77.8, 4.9, 4.4), strict=True)
    )
    assert temperature.composite(values) == pytest.approx(45.62)
    assert temperature.composite(values | {"short_trend": None}) is None


@pytest.mark.asyncio
async def test_snapshot_uses_single_timestamp_and_excludes_same_day_receipt(
    monkeypatch,
):
    monkeypatch.setattr(temperature, "trading_sessions_in_range", lambda *_: SESSIONS)
    basis = datetime(2026, 12, 9, 2, tzinfo=UTC)
    prior = SESSIONS[-2]

    def row(symbol, session, close, ingested_at):
        return SimpleNamespace(
            symbol=symbol,
            time=datetime.combine(session, datetime.min.time(), tzinfo=UTC),
            close=Decimal(close),
            high=Decimal(close),
            ingested_at=ingested_at,
            first_received_at=None,
            input_basis_at=basis,
        )

    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=[
                row("up", prior, 90, basis),
                row("up", DAY, 100, basis),
                row("unsettled", DAY, 100, datetime(2026, 12, 8, 2, tzinfo=UTC)),
                SimpleNamespace(symbol="missing", time=None, input_basis_at=basis),
            ]
        )
    )
    read_indicators = AsyncMock(return_value=[])
    monkeypatch.setattr(temperature, "read_optional_daily_indicators", read_indicators)
    result = await temperature.build_snapshot(db, DAY, backfilled=True)
    read_indicators.assert_awaited_once_with(db, "kr", ["up"], DAY, basis)
    assert result is not None
    assert result["input_basis_at"] == basis
    assert result["backfilled"]
    assert result["rising_share"] == 100
    assert result["counts"]["rising_share"] == {
        "checked": 1,
        "excluded": {"unsettled_bar": 1, "missing_session_bar": 1},
    }
    db.execute.assert_awaited_once()
    sql = str(db.execute.call_args.args[0])
    assert "c.venue = 'KRX'" in sql
    assert "o.first_received_at <= statement_timestamp()" in sql
    assert "COALESCE(o.close_price, c.close)" in sql
    assert "c.open = o.open_price" in sql
    assert "o.high_price > 0 AND o.low_price > 0 AND o.close_price > 0" in sql


def test_strictly_rising_window_is_overheated():
    series = {session: bar(100 + i) for i, session in enumerate(SESSIONS[-15:])}
    values, counts = temperature.calculate_temperature({"stock": series}, SESSIONS)
    assert values["overheat_minus_oversold"] == 100
    assert counts["overheat_minus_oversold"] == {"checked": 1, "excluded": {}}
