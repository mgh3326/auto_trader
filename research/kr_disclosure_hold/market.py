"""Candidate generator and conservative fills on KRX one-minute bars (pure).

Bars arrive as ``MinuteBar`` values already restricted to the KRX regular session.
Times are converted to KST here, once.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal

from research.kr_disclosure_hold.spec import (
    BREAKOUT_BAR_COUNT,
    DECISION_TIME,
    ENTRY_BAR_START,
    EXIT_BAR_START,
    FEATURE_BAR_COUNT,
    FILL_NO_ENTRY_BAR,
    FILL_NO_EXIT_BAR,
    FILL_NO_FEATURES,
    FILL_OK,
    KST,
    LEG_BREAKOUT,
    LEG_PULLBACK,
    OPEN_TIME,
    ROUND_TRIP_COST,
    TOP_N,
)


@dataclass(frozen=True)
class MinuteBar:
    symbol: str
    start_utc: datetime  # aware UTC start of the one-minute bar
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    value: Decimal | None

    @property
    def start_kst(self) -> datetime:
        return self.start_utc.astimezone(KST)


@dataclass(frozen=True)
class DayFeature:
    day: date
    symbol: str
    status: str  # "ok" or FILL_NO_FEATURES
    tv15: Decimal | None
    ret15: Decimal | None
    rel: Decimal | None
    breakout: bool
    decision_close: Decimal | None
    breakout_level: Decimal | None


def _bar_at(bars: Sequence[MinuteBar], start: time) -> MinuteBar | None:
    for bar in bars:
        if bar.start_kst.time() == start:
            return bar
    return None


def _kst_clock(bar: MinuteBar) -> time:
    return bar.start_kst.time()


def compute_day_features(
    day: date, bars_by_symbol: Mapping[str, Sequence[MinuteBar]]
) -> dict[str, DayFeature]:
    """Features for every symbol on one session; incomplete opening windows are flagged."""
    opening_clock = [time(9, minute) for minute in range(0, FEATURE_BAR_COUNT)]
    complete: dict[str, dict[str, Decimal]] = {}
    out: dict[str, DayFeature] = {}
    for symbol, bars in bars_by_symbol.items():
        by_clock = {_kst_clock(b): b for b in bars if b.start_kst.date() == day}
        window = [by_clock.get(c) for c in opening_clock]
        if any(b is None or b.value is None or b.volume is None for b in window):
            out[symbol] = DayFeature(
                day, symbol, FILL_NO_FEATURES, None, None, None, False, None, None
            )
            continue
        first_five = window[:BREAKOUT_BAR_COUNT]
        complete[symbol] = {
            "tv15": sum((b.value for b in window), Decimal(0)),  # type: ignore[misc]
            "ret15": window[-1].close / window[0].open - Decimal(1),  # type: ignore[union-attr]
            "decision_close": window[-1].close,  # type: ignore[union-attr]
            "breakout_level": max(b.high for b in first_five),  # type: ignore[union-attr]
        }
    if not complete:
        return out
    median_ret = statistics.median(v["ret15"] for v in complete.values())
    for symbol, v in complete.items():
        rel = v["ret15"] - median_ret
        breakout = v["decision_close"] > v["breakout_level"]
        out[symbol] = DayFeature(
            day,
            symbol,
            "ok",
            v["tv15"],
            v["ret15"],
            rel,
            breakout,
            v["decision_close"],
            v["breakout_level"],
        )
    return out


def select_candidates(
    features: Mapping[str, DayFeature], top_n: int = TOP_N
) -> dict[str, list[str]]:
    """Candidate symbols per leg: the top-N by traded value, split by breakout and relative return."""
    ok = [f for f in features.values() if f.status == "ok"]
    ranked = sorted(ok, key=lambda f: (-f.tv15, f.symbol))[:top_n]  # type: ignore[operator]
    breakout = sorted(f.symbol for f in ranked if f.breakout and f.rel > 0)  # type: ignore[operator]
    pullback = sorted(f.symbol for f in ranked if f.rel <= 0)  # type: ignore[operator]
    return {LEG_BREAKOUT: breakout, LEG_PULLBACK: pullback}


@dataclass(frozen=True)
class Fill:
    state: str
    entry: Decimal | None
    exit: Decimal | None
    net: Decimal | None
    slippage: Decimal | None  # entry high over decision close, minus one


def fill_candidate(
    feature: DayFeature,
    entry_bars: Sequence[MinuteBar],
    exit_bars: Sequence[MinuteBar],
) -> Fill:
    """Conservative fill for one candidate: entry high at 09:15, exit low at 15:19 next session."""
    if feature.status != "ok" or feature.decision_close is None:
        return Fill(FILL_NO_FEATURES, None, None, None, None)
    entry_bar = _bar_at(entry_bars, ENTRY_BAR_START)
    if entry_bar is None or not entry_bar.volume or entry_bar.volume <= 0:
        return Fill(FILL_NO_ENTRY_BAR, None, None, None, None)
    exit_bar = _bar_at(exit_bars, EXIT_BAR_START)
    if exit_bar is None or not exit_bar.volume or exit_bar.volume <= 0:
        return Fill(
            FILL_NO_EXIT_BAR,
            entry_bar.high,
            None,
            None,
            entry_bar.high / feature.decision_close - Decimal(1),
        )
    entry = entry_bar.high
    exit_price = exit_bar.low
    net = exit_price / entry - Decimal(1) - ROUND_TRIP_COST
    return Fill(
        FILL_OK, entry, exit_price, net, entry / feature.decision_close - Decimal(1)
    )


def decision_instant(day: date) -> datetime:
    """Aware KST instant of the decision (09:15:00) on ``day``."""
    return datetime.combine(day, DECISION_TIME, KST)


def opening_instant(day: date) -> datetime:
    return datetime.combine(day, OPEN_TIME, KST)


def to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def kst_bars_on(bars: Iterable[MinuteBar], day: date) -> list[MinuteBar]:
    return [b for b in bars if b.start_kst.date() == day]
