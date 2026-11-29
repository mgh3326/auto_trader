"""Vectorized ORB outcomes vs the Decimal reference engine (hk 7262).

``symbol_outcomes`` must reproduce ``orb_replay.rules.evaluate_day`` for N in
{1, 2} on every complete/incomplete day shape, plus the first-5 volume fields
and the 09:45 early-exit gross.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from research.orb_replay.rules import ET, Bar, evaluate_day
from research.orb_rvol import outcomes as oc

DAY0 = date(2024, 1, 2)  # a Tuesday


def _window_bars_frame(
    days: list[date],
    price_fn,
    symbol: str = "TEST",
    drop: set[tuple[date, int]] | None = None,
    dup: set[tuple[date, int]] | None = None,
    bad_price: set[tuple[date, int]] | None = None,
) -> pd.DataFrame:
    """Build a window-bars frame; price_fn(day, minute_et) -> (o,h,l,c,v)."""
    drop = drop or set()
    dup = dup or set()
    bad_price = bad_price or set()
    rows = []
    for day in days:
        for minute in range(570, 601):
            if (day, minute) in drop:
                continue
            o, h, low, c, v = price_fn(day, minute)
            if (day, minute) in bad_price:
                c = -1.0
            rows.append(
                {
                    "symbol": symbol,
                    "session": day.isoformat(),
                    "minute_et": minute,
                    "o": float(o),
                    "h": float(h),
                    "l": float(low),
                    "c": float(c),
                    "v": float(v),
                }
            )
            if (day, minute) in dup:
                rows.append(rows[-1].copy())
    return pd.DataFrame(rows)


def _ref_bars(day: date, price_fn) -> list[Bar]:
    bars = []
    for minute in range(570, 601):
        o, h, low, c, _v = price_fn(day, minute)
        bars.append(
            Bar(
                start=datetime(
                    day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=ET
                ),
                open=Decimal(repr(float(o))),
                high=Decimal(repr(float(h))),
                low=Decimal(repr(float(low))),
                close=Decimal(repr(float(c))),
            )
        )
    return bars


def _flat_price(day: date, minute: int):
    return (100.0, 100.5, 99.5, 100.2, 1000.0)


def _random_price_fn(seed: int):
    rng = np.random.default_rng(seed)
    paths = {}

    def fn(day: date, minute: int):
        key = day
        if key not in paths:
            # Full 31-bar path generated once per day so repeated calls
            # (window frame + reference bars) return identical values.
            steps = rng.normal(0, 0.15, size=31)
            closes = 100.0 + np.cumsum(steps)
            opens = np.empty(31)
            opens[0] = 100.0
            opens[1:] = closes[:-1]
            bars = []
            for i in range(31):
                o, c = float(opens[i]), float(closes[i])
                h = max(o, c) + abs(float(rng.normal(0, 0.05)))
                low = min(o, c) - abs(float(rng.normal(0, 0.05)))
                bars.append((o, h, low, c, 500.0 + i * 10.0))
            paths[key] = bars
        return paths[key][minute - 570]

    return fn


def test_equivalence_with_reference_engine() -> None:
    days = [DAY0 + timedelta(days=i) for i in range(40)]
    price_fn = _random_price_fn(7262)
    df = _window_bars_frame(days, price_fn)
    got = oc.symbol_outcomes(df)
    got_idx = got.set_index(["session", "n"])

    for day in days:
        ref = evaluate_day(day, _ref_bars(day, price_fn), n_values=(1, 2))
        for n, outcome in ref.items():
            row = got_idx.loc[(day.isoformat(), n)]
            assert row["status"] == outcome.status
            if outcome.status == "incomplete":
                assert row["reason"] == outcome.incomplete_reason
                continue
            if outcome.status == "no_trade":
                assert row["signal_minute_et"] == -1
                continue
            trade = outcome.trade
            assert trade is not None
            assert row["signal_minute_et"] == int(trade.signal_time[:2]) * 60 + int(
                trade.signal_time[3:]
            )
            assert row["entry_minute_et"] == int(trade.entry_time[:2]) * 60 + int(
                trade.entry_time[3:]
            )
            assert row["entry_price"] == pytest.approx(float(trade.entry_price))
            assert row["exit_price"] == pytest.approx(float(trade.exit_price))
            assert row["gross_bp"] == pytest.approx(float(trade.gross_bp), rel=1e-9)


def test_missing_bar_marks_incomplete() -> None:
    day = DAY0
    df = _window_bars_frame([day], _flat_price, drop={(day, 590)})
    got = oc.symbol_outcomes(df)
    assert (got["status"] == "incomplete").all()
    assert (got["reason"] == oc.REASON_MISSING).all()


def test_duplicate_bar_marks_incomplete() -> None:
    day = DAY0
    df = _window_bars_frame([day], _flat_price, dup={(day, 575)})
    got = oc.symbol_outcomes(df)
    assert (got["status"] == "incomplete").all()
    assert (got["reason"] == oc.REASON_DUPLICATE).all()


def test_invalid_price_marks_incomplete() -> None:
    day = DAY0
    df = _window_bars_frame([day], _flat_price, bad_price={(day, 580)})
    got = oc.symbol_outcomes(df)
    assert (got["status"] == "incomplete").all()
    assert (got["reason"] == oc.REASON_INVALID).all()


def test_first5_volume_fields() -> None:
    days = [DAY0, DAY0 + timedelta(days=1)]
    df = _window_bars_frame(days, _flat_price)
    got = oc.symbol_outcomes(df)
    row = got[(got["session"] == days[0].isoformat()) & (got["n"] == 1)].iloc[0]
    # _flat_price returns v=1000 for every bar -> first five sum = 5000.
    assert bool(row["first5_ok"])
    assert row["first5_vol"] == pytest.approx(5000.0)


def test_early_exit_gross() -> None:
    """Signal at 09:35 -> entry 09:36 (col 6 <= 14): early gross uses 09:45 open.

    Flat prices: o=100 h=100.5 l=99.5 c=100.2 -> never closes above opening
    high 100.5? c=100.2 < 100.5 -> no signal. Craft explicit path instead.
    """

    def breakout(day: date, minute: int):
        # opening bars 09:30-09:34 high = 101; signal bar 09:35 close 102;
        # entry 09:36 open = 103; 09:45 open = 105; 10:00 open = 110.
        if minute <= 574:
            return (100.0, 101.0, 99.0, 100.5, 700.0)
        if minute == 575:
            return (100.5, 102.5, 100.0, 102.0, 800.0)
        if minute == 576:
            return (103.0, 104.0, 102.5, 103.5, 900.0)
        if minute == 585:  # 09:45
            return (105.0, 106.0, 104.0, 105.5, 1000.0)
        if minute == 600:
            return (110.0, 111.0, 109.0, 110.5, 1100.0)
        return (103.5, 104.5, 103.0, 104.0, 950.0)

    df = _window_bars_frame([DAY0], breakout)
    got = oc.symbol_outcomes(df)
    row = got[(got["session"] == DAY0.isoformat()) & (got["n"] == 1)].iloc[0]
    assert row["status"] == "trade"
    assert row["entry_minute_et"] == 576
    assert row["gross_bp"] == pytest.approx((110.0 - 103.0) / 103.0 * 10000.0)
    assert row["gross_bp_early"] == pytest.approx((105.0 - 103.0) / 103.0 * 10000.0)


def test_early_exit_nan_for_late_entry() -> None:
    """Signal at 09:57 -> entry 09:58 (col 28 > 14): gross_bp_early is NaN."""

    def late_breakout(day: date, minute: int):
        if minute <= 574:
            return (100.0, 101.0, 99.0, 100.5, 700.0)
        if minute < 597:  # 09:35..09:56 closes stay below H=101
            return (100.5, 100.8, 100.0, 100.6, 800.0)
        if minute == 597:  # 09:57 signal, close > 101
            return (100.6, 103.0, 100.5, 102.5, 900.0)
        if minute == 598:  # 09:58 entry open
            return (104.0, 105.0, 103.5, 104.5, 950.0)
        if minute == 600:
            return (106.0, 107.0, 105.5, 106.5, 1100.0)
        return (104.5, 105.5, 104.0, 105.0, 1000.0)

    df = _window_bars_frame([DAY0], late_breakout)
    got = oc.symbol_outcomes(df)
    row = got[(got["session"] == DAY0.isoformat()) & (got["n"] == 1)].iloc[0]
    assert row["status"] == "trade"
    assert row["entry_minute_et"] == 598
    assert np.isnan(row["gross_bp_early"])
    assert row["gross_bp"] == pytest.approx((106.0 - 104.0) / 104.0 * 10000.0)


def _minimal_outcomes() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": ["AAA", "AAA"],
            "session": ["2024-01-02", "2024-01-02"],
            "n": [1, 2],
            "status": ["no_trade", "no_trade"],
            "reason": ["", ""],
            "opening_high": [101.0, 101.0],
            "signal_minute_et": [-1, -1],
            "entry_minute_et": [-1, -1],
            "entry_price": [np.nan, np.nan],
            "exit_price": [np.nan, np.nan],
            "gross_bp": [np.nan, np.nan],
            "gross_bp_early": [np.nan, np.nan],
            "first5_ok": [True, True],
            "first5_vol": [100.0, 100.0],
        }
    )


def test_add_expected_sessions_marks_absent_days_incomplete() -> None:
    outcomes = _minimal_outcomes()
    roster = pd.DataFrame(
        {
            "symbol": ["AAA", "AAA", "BBB"],
            "session": ["2024-01-02", "2024-01-03", "2024-01-03"],
        }
    )
    got = oc.add_expected_sessions(outcomes, roster)
    # AAA 2024-01-03 and BBB 2024-01-03 were expected but absent -> incomplete.
    added = got[
        (got["status"] == "incomplete")
        & (got["reason"] == "missing_bars")
        & (got["session"] == "2024-01-03")
    ]
    assert set(added["symbol"]) == {"AAA", "BBB"}
    assert set(added["n"]) == {1, 2}  # both N variants get the row
    assert added["first5_ok"].eq(False).all()
    assert len(got) == 2 + 4  # original 2 rows + 2 symbols x 2 n


def test_add_expected_sessions_noop_when_all_present() -> None:
    outcomes = _minimal_outcomes()
    roster = pd.DataFrame({"symbol": ["AAA"], "session": ["2024-01-02"]})
    got = oc.add_expected_sessions(outcomes, roster)
    assert len(got) == 2


def test_add_expected_sessions_rejects_total_label_mismatch() -> None:
    outcomes = _minimal_outcomes()
    roster = pd.DataFrame({"symbol": ["ZZZ"], "session": ["01/02/2024"]})
    with pytest.raises(ValueError, match="no roster"):
        oc.add_expected_sessions(outcomes, roster)


def test_add_expected_sessions_rejects_non_iso_label() -> None:
    outcomes = _minimal_outcomes()
    # One matching pair keeps the join alive; the bad label is still caught.
    roster = pd.DataFrame(
        {
            "symbol": ["AAA", "AAA"],
            "session": ["2024-01-02", "Jan 3 2024"],
        }
    )
    with pytest.raises(ValueError, match="non-ISO"):
        oc.add_expected_sessions(outcomes, roster)
