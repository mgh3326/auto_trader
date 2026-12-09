"""Settled-bar assembly for the KR signals (hk 8600). No database."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from app.services.kr_signals import pipeline, rules
from app.services.kr_signals.definitions import DEFINITIONS_V1, HIGH52, VOL

pytestmark = pytest.mark.unit

KST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 7)
PRIOR = date(2026, 12, 4)


def _universe(symbol: str = "005930", **kw: object) -> NS:
    return NS(
        symbol=symbol,
        exchange="KOSPI",
        krx_trading_suspended=kw.get("suspended", False),
        delist_date=kw.get("delist_date"),
    )


def _bar(
    session: date,
    ingested: datetime,
    *,
    symbol: str = "005930",
    close: str = "100",
    volume: str = "1000",
) -> NS:
    return NS(
        symbol=symbol,
        time=datetime.combine(session, datetime.min.time(), tzinfo=KST),
        open=close,
        high=close,
        low=close,
        close=close,
        volume=volume,
        first_received_at=ingested,
        ingested_at=ingested,
    )


def _official(
    session: date,
    received: datetime,
    *,
    symbol: str = "005930",
    close: str = "100",
    volume: str | None = "1000",
    opening: str = "100",
    high: str | None = None,
    low: str | None = None,
) -> NS:
    return NS(
        symbol=symbol,
        session_date=session,
        close_price=close,
        open_price=opening,
        high_price=high or str(max(Decimal(opening), Decimal(close))),
        low_price=low or str(min(Decimal(opening), Decimal(close))),
        volume=volume,
        first_received_at=received,
    )


def _kst(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=KST) + timedelta(
        hours=hour, minutes=minute
    )


def _assemble(bars, officials=(), universe=None):
    inputs, stats = pipeline.assemble_universe(
        universe or [_universe()], bars, officials, DAY
    )
    return inputs[0].bars, stats


def test_a_bar_written_after_its_session_is_settled() -> None:
    bars, stats = _assemble([_bar(DAY, _kst(DAY + timedelta(days=1), 7, 10))])
    assert bars[DAY].settled
    assert stats["settled_via_official"] == 0


def test_a_bar_written_on_its_own_session_day_is_unsettled() -> None:
    bars, _ = _assemble([_bar(PRIOR, _kst(PRIOR, 20, 25))])
    assert not bars[PRIOR].settled


def test_a_same_day_bar_is_settled_when_the_official_row_agrees() -> None:
    received = _kst(PRIOR + timedelta(days=1), 8, 40)
    bars, stats = _assemble(
        [_bar(PRIOR, _kst(PRIOR, 20, 25))], [_official(PRIOR, received)]
    )
    assert bars[PRIOR].settled
    assert bars[PRIOR].close_source == "kr_candles_1d"  # the stored values are kept
    assert stats["settled_via_official"] == 1
    assert bars[PRIOR].ingested_at == received


def test_a_same_day_bar_stays_unsettled_when_the_official_row_disagrees() -> None:
    received = _kst(PRIOR + timedelta(days=1), 8, 40)
    bars, stats = _assemble(
        [_bar(PRIOR, _kst(PRIOR, 20, 25), close="100")],
        [_official(PRIOR, received, close="99")],
    )
    assert not bars[PRIOR].settled
    assert stats["settled_via_official"] == 0


def test_an_official_row_received_on_the_session_day_is_no_evidence() -> None:
    same_day = _kst(PRIOR, 20, 30)
    bars, stats = _assemble(
        [_bar(PRIOR, _kst(PRIOR, 20, 25))], [_official(PRIOR, same_day)]
    )
    assert not bars[PRIOR].settled
    assert stats["official_rows"] == 0


def test_the_official_close_replaces_the_stored_close_of_the_signal_session() -> None:
    received = _kst(DAY + timedelta(days=1), 8, 40)
    stored = _bar(DAY, _kst(DAY + timedelta(days=1), 7, 10), close="100")
    bars, stats = _assemble([stored], [_official(DAY, received, close="104")])
    bar = bars[DAY]
    assert bar.close == Decimal("104")
    assert bar.close_source == "krx_official_daily"
    assert bar.high == Decimal("104")  # widened to include the official close
    assert bar.low == Decimal("100")
    assert bar.settled
    assert bar.ingested_at == received
    assert stats["official_close_replaced"] == 1


@pytest.mark.parametrize("stored_close", ["100", "101"])
def test_official_ohlc_removes_an_unconfirmed_stored_breakout(stored_close) -> None:
    received = _kst(DAY + timedelta(days=1), 8, 40)
    stored = _bar(DAY, received, close=stored_close)
    stored.open, stored.high, stored.low = "99", "102", "97"
    official = _official(DAY, received, close="100", opening="99", high="100", low="98")
    sessions = pipeline.session_window(DAY)
    prior = [_bar(day, received) for day in sessions[:-1]]
    inputs, _ = pipeline.assemble_universe(
        [_universe()], [*prior, stored], [official], DAY
    )
    bar = inputs[0].bars[DAY]
    assert (bar.open, bar.high, bar.low, bar.close) == (99, 100, 98, 100)
    assert bar.close_source == "krx_official_daily"
    assert (
        rules.evaluate_high52(inputs[0], sessions, DEFINITIONS_V1[HIGH52]).stage
        == "near"
    )


@pytest.mark.parametrize("official_high", [None, "98"])
def test_conflicting_official_close_with_invalid_ohlc_is_undeterminable(
    official_high,
) -> None:
    received = _kst(DAY + timedelta(days=1), 8, 40)
    sessions = pipeline.session_window(DAY)
    stored = [_bar(day, received) for day in sessions]
    stored[-1].open, stored[-1].low = "99", "98"
    official = _official(DAY, received, close="90", opening="99")
    official.high_price = official_high
    inputs, stats = pipeline.assemble_universe([_universe()], stored, [official], DAY)
    result = rules.compute_session(inputs, sessions, DEFINITIONS_V1)
    assert not result.events
    for signal, reasons in result.undeterminable.items():
        assert reasons["official_close_conflict"] == ["005930"]
        assert result.counts[signal]["undeterminable"]["official_close_conflict"] == 1
    assert stats["official_close_conflicts"] == 1


def test_a_split_adjusted_backfill_keeps_its_settled_price_basis() -> None:
    received = _kst(DAY + timedelta(days=1), 8, 40)
    stored = _bar(DAY, _kst(DAY + timedelta(days=1), 7, 10), close="50")
    bars, stats = _assemble(
        [stored], [_official(DAY, received, close="100", opening="100")]
    )
    assert bars[DAY].settled
    assert bars[DAY].close == Decimal("50")
    assert bars[DAY].high == Decimal("50")
    assert bars[DAY].close_source == "kr_candles_1d"
    assert stats["official_close_replaced"] == 0


@pytest.mark.parametrize(
    ("opening", "expected_high", "high52_stage", "vol_stage"),
    [("105", "112", None, "surge"), ("50", "106", "breakout", "breakout")],
)
def test_breakouts_compare_against_compatible_official_history(
    opening, expected_high, high52_stage, vol_stage
) -> None:
    received = _kst(DAY + timedelta(days=1), 8, 40)
    sessions = pipeline.session_window(DAY)
    stored = [_bar(day, received, close="106") for day in sessions]
    stored[-2] = _bar(PRIOR, received, close="105")
    stored[-1].volume = "2000"
    official = [
        _official(PRIOR, received, opening=opening, close="105", high="112"),
        _official(DAY, received, opening="106", close="106", high="107"),
    ]
    inputs, _ = pipeline.assemble_universe([_universe()], stored, official, DAY)
    high52 = rules.evaluate_high52(inputs[0], sessions, DEFINITIONS_V1[HIGH52])
    vol = rules.evaluate_vol(inputs[0], sessions, DEFINITIONS_V1[VOL])
    assert high52.stage == high52_stage
    assert vol.stage == vol_stage
    assert vol.values is not None
    assert vol.values["prior_high"] == expected_high


@pytest.mark.parametrize("bar_day", [PRIOR, DAY])
def test_an_official_close_cannot_settle_a_different_same_day_bar(bar_day) -> None:
    received = _kst(bar_day + timedelta(days=1), 8, 40)
    stored = _bar(bar_day, _kst(bar_day, 20, 25), close="100")
    bars, stats = _assemble([stored], [_official(bar_day, received, close="104")])
    assert not bars[bar_day].settled
    assert bars[bar_day].high == Decimal("100")
    assert stats["official_close_replaced"] == 0


def test_delisting_and_suspension_are_carried_to_the_input() -> None:
    inputs, _ = pipeline.assemble_universe(
        [
            _universe("000001", delist_date=date(2026, 12, 1)),
            _universe("000002", delist_date=date(2026, 12, 20)),
            _universe("000003", suspended=True),
        ],
        [],
        [],
        DAY,
    )
    assert [(i.delisted, i.suspended) for i in inputs] == [
        (True, False),
        (False, False),
        (False, True),
    ]


def test_coverage_counts_settled_bars_of_the_expected_symbols_only() -> None:
    universe = [
        _universe("000001"),
        _universe("000002"),
        _universe("000003", suspended=True),
    ]
    bars = [
        _bar(DAY, _kst(DAY + timedelta(days=1), 7, 10), symbol="000001"),
        _bar(DAY, _kst(DAY, 20, 25), symbol="000002"),  # same-day: unsettled
    ]
    inputs, _ = pipeline.assemble_universe(universe, bars, [], DAY)
    assert pipeline.coverage(inputs, DAY) == Decimal("0.5")
    assert pipeline.coverage([], DAY) is None


def test_backfilled_unless_the_session_is_the_latest_settled_one() -> None:
    assert not pipeline.is_backfilled(date(2026, 12, 8), date(2026, 12, 9))
    assert pipeline.is_backfilled(date(2026, 12, 7), date(2026, 12, 9))
    # Monday morning: the previous session is Friday.
    assert not pipeline.is_backfilled(date(2026, 12, 4), date(2026, 12, 7))


def test_the_session_window_covers_the_deepest_anchor() -> None:
    assert pipeline.required_sessions() == 255
    window = pipeline.session_window(date(2026, 12, 7))
    assert len(window) == 255
    assert window[-1] == date(2026, 12, 7)
    assert window[0] <= date(2025, 12, 7)
