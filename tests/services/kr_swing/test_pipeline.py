"""KR swing pipeline tests with a fake session (no database). hk 8231."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.timezone import KST
from app.services.kr_swing import pipeline, rules
from app.services.market_events.session_calendar import next_trading_session

DAY = date(2026, 4, 14)  # a KRX session with no holiday in the calendar
RECEIVED = datetime(2026, 4, 15, 8, 30, tzinfo=KST).astimezone(UTC)


def _kst_midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=KST)


def _weekday_series(
    symbol: str, *, rising: bool, value: str = "5000000000"
) -> list[SimpleNamespace]:
    rows: list[SimpleNamespace] = []
    day = date(2025, 1, 1)
    index = 0
    while day <= DAY:
        if day.weekday() < 5:
            close = str(100 + index) if rising else "100"
            rows.append(
                SimpleNamespace(
                    symbol=symbol,
                    time=_kst_midnight(day),
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    value=value,
                    first_received_at=RECEIVED,
                )
            )
            index += 1
        day += timedelta(days=1)
    return rows


class _Rows:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self._rows


class _FakeSession:
    """Answers the three planning queries by the table each one names."""

    def __init__(self, universe, bars, official) -> None:
        self._universe = universe
        self._bars = bars
        self._official = official

    async def execute(self, statement, params=None):
        text = str(statement)
        if "kr_symbol_universe" in text:
            return _Rows([SimpleNamespace(symbol=s) for s in self._universe])
        if "krx_official_daily" in text:
            return _Rows(self._official)
        if "kr_candles_1d" in text:
            return _Rows(self._bars)
        raise AssertionError(f"unexpected statement: {text[:60]}")


def _bars_for(symbols_rising: dict[str, bool]) -> list[SimpleNamespace]:
    rows: list[SimpleNamespace] = []
    for symbol, rising in symbols_rising.items():
        rows.extend(_weekday_series(symbol, rising=rising))
    return rows


@pytest.mark.asyncio
async def test_plan_records_groups_control_and_display_flag() -> None:
    session = _FakeSession(
        universe=["000001", "000002", "267260"],
        bars=_bars_for({"000001": True, "000002": False, "267260": True}),
        official=[
            SimpleNamespace(
                symbol="000001",
                close_price="999",
                first_received_at=RECEIVED,
            )
        ],
    )
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))

    by_key = {(r.symbol, r.grp): r for r in plan.records}
    assert ("000001", "A") in by_key
    assert ("267260", "A") in by_key
    assert by_key[("267260", "A")].display_only is True
    assert by_key[("000001", "A")].display_only is False
    # Control is matched to the performance group A (one name, 000001), and
    # the display-only name never enters the pool.
    controls = [r.symbol for r in plan.records if r.grp == "C"]
    assert controls == ["000002"]
    # Official close wins and carries its own capture time.
    official_row = by_key[("000001", "A")]
    assert official_row.capture_source == "krx_official_daily"
    assert official_row.close == Decimal("999")
    assert by_key[("000002", "C")].capture_source == "kr_candles_1d"


@pytest.mark.asyncio
async def test_first_enterable_is_next_regular_open_in_kst() -> None:
    session = _FakeSession(
        universe=["000001"],
        bars=_bars_for({"000001": True}),
        official=[],
    )
    plan = await pipeline.plan_session(session, DAY, run_day=DAY + timedelta(days=1))
    nxt = next_trading_session("kr", DAY)
    assert nxt is not None
    expected = datetime.combine(nxt, rules.REGULAR_OPEN, tzinfo=KST)
    assert plan.records
    assert all(r.first_enterable_at == expected for r in plan.records)


@pytest.mark.asyncio
async def test_unsettled_session_is_refused_and_writes_nothing() -> None:
    session = _FakeSession(
        universe=["000001"], bars=_bars_for({"000001": True}), official=[]
    )
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(session, DAY, run_day=DAY)
    assert refused.value.code == "session_not_settled"


@pytest.mark.asyncio
async def test_non_session_date_is_refused() -> None:
    session = _FakeSession(universe=[], bars=[], official=[])
    with pytest.raises(pipeline.SwingRefused) as refused:
        await pipeline.plan_session(
            session, date(2026, 4, 11), run_day=date(2026, 4, 20)
        )
    assert refused.value.code == "not_a_session"


def test_forward_bars_stop_at_run_date_and_at_a_gap() -> None:
    series = []
    day = DAY
    for _ in range(40):
        day = next_trading_session("kr", day)
        assert day is not None
        series.append((day, pipeline._Loaded(_bar(day), RECEIVED)))
    run_day = series[9][0]
    forward = pipeline._forward_bars(series, DAY, run_day)
    assert len(forward) == 9  # sessions strictly before the run date

    gapped = [item for item in series if item[0] != series[2][0]]
    forward_gap = pipeline._forward_bars(gapped, DAY, date(2026, 12, 31))
    assert len(forward_gap) == 2  # stops before the missing third session


def _bar(day: date) -> rules.Bar:
    value = Decimal("100")
    return rules.Bar(
        session=day,
        open=value,
        high=value,
        low=value,
        close=value,
        value=Decimal("5000000000"),
    )
