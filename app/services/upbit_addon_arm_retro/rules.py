"""Pure rules for the Upbit add-on arm retrospective (hk 8495).

No database, network, clock or order surface. Every instant is timezone-aware,
every price is a :class:`~decimal.Decimal`. A bar touching a price is a virtual
fill, never a real fill.

Time rules:

* A one minute bar starting at ``s`` closes at ``s + 1m``. A signal decision about
  it is taken by ``close + lag``; a bar first received after that (or after the
  evaluation instant) is not used for the decision. A minute that is neither
  usable nor still awaited is missing: the first event after it cannot be proven,
  so the arm reports ``data_missing``.
* A 15 minute bar is UTC aligned, needs all fifteen minutes (each received by
  ``bucket end + lag``) and counts only once closed inside the window.
* Returns and the drawdown are measured at the evaluation instant, from bars
  received by then.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

from app.core.upbit_tick import upbit_krw_tick

FEE_RATE_PER_SIDE: Final = Decimal("0.0005")
SLIPPAGE_TICKS_PER_SIDE: Final = 1
MINUTE: Final = timedelta(minutes=1)
FIFTEEN: Final = timedelta(minutes=15)
HORIZONS: Final = (timedelta(hours=1), timedelta(hours=24))
BENCHMARK_SYMBOL: Final = "KRW-BTC"
_RATIO: Final = Decimal("0.00000001")
_KRW: Final = Decimal("0.01")

OutcomeClass = Literal[
    "signal_not_fired",
    "data_missing",
    "cancelled_new_low",
    "policy_blocked",  # only for a stored refusal; this tool reads no refusal store
    "virtual_fill",
    "real_fill",  # only the separately listed ledger fills carry it
]
Arm = Literal["price_touch", "recovery_retest", "cash"]


@dataclass(frozen=True, slots=True)
class Bar:
    start: datetime
    received_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


Bars = Mapping[datetime, Bar]


@dataclass(frozen=True, slots=True)
class Zone:
    low: Decimal
    high: Decimal


@dataclass(frozen=True, slots=True)
class CoinPlan:
    symbol: str
    amount_krw: Decimal
    recovery_line: Decimal
    first_zone: Zone
    #: The day low known when the conditions were decided; a lower low cancels.
    day_low: Decimal
    hold_off_line: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Window:
    decided_at: datetime
    start: datetime
    end: datetime
    evaluated_at: datetime
    lag: timedelta


@dataclass(frozen=True, slots=True)
class Fifteen:
    start: datetime
    end: datetime
    close: Decimal
    #: When the last of its minutes arrived (never before the close).
    known_at: datetime


@dataclass(frozen=True, slots=True)
class Measure:
    value: Decimal | None
    reason: str | None = None
    pnl_krw: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Fill:
    reference_price: Decimal
    price: Decimal
    basis: str
    #: Close of the touching bar; the horizons run from here.
    at: datetime


@dataclass(frozen=True, slots=True)
class ArmResult:
    arm: Arm
    outcome: OutcomeClass
    reason: str | None
    signal_at: datetime | None = None
    recovery_closed_at: datetime | None = None
    recovery_known_at: datetime | None = None
    #: The minute that cancelled the coin or broke the proof.
    event_minute: datetime | None = None
    fill: Fill | None = None
    return_1h: Measure = Measure(None, "no_fill")
    return_24h: Measure = Measure(None, "no_fill")
    max_further_drawdown_24h: Measure = Measure(None, "no_fill")


def ceil_minute(moment: datetime) -> datetime:
    floored = moment.astimezone(UTC).replace(second=0, microsecond=0)
    return floored if floored == moment else floored + MINUTE


def floor_fifteen(moment: datetime) -> datetime:
    utc = moment.astimezone(UTC)
    return utc.replace(minute=utc.minute - utc.minute % 15, second=0, microsecond=0)


def _on_time(bar: Bar | None, deadline: datetime, window: Window) -> bool:
    return bar is not None and bar.received_at <= min(deadline, window.evaluated_at)


def _minute(bars: Bars, start: datetime, window: Window) -> Bar | str:
    """The usable bar of one minute at its decision, or ``pending`` / ``missing``."""
    close = start + MINUTE
    if close > window.evaluated_at:
        return "pending"
    bar = bars.get(start)
    if bar is not None and _on_time(bar, close + window.lag, window):
        return bar
    return "pending" if window.evaluated_at < close + window.lag else "missing"


def fifteen_minute_bar(
    bars: Bars, bucket_start: datetime, window: Window
) -> Fifteen | None:
    """The closed, complete 15 minute bar of a bucket, or ``None`` (unknown)."""
    if bucket_start != floor_fifteen(bucket_start):
        raise ValueError("bucket_start must be UTC 15 minute aligned")
    end = bucket_start + FIFTEEN
    if end > window.end or end > window.evaluated_at:
        return None
    minutes: list[Bar] = []
    for index in range(15):
        bar = bars.get(bucket_start + index * MINUTE)
        if bar is None or not _on_time(bar, end + window.lag, window):
            return None
        minutes.append(bar)
    return Fifteen(
        bucket_start,
        end,
        minutes[-1].close,
        max(end, *(bar.received_at for bar in minutes)),
    )


def _net_return(fill_price: Decimal, exit_close: Decimal) -> Decimal:
    exit_price = exit_close - SLIPPAGE_TICKS_PER_SIDE * upbit_krw_tick(exit_close)
    proceeds = exit_price * (1 - FEE_RATE_PER_SIDE)
    return proceeds / (fill_price * (1 + FEE_RATE_PER_SIDE)) - 1


def horizon_return(
    bars: Bars, fill: Fill, horizon: timedelta, amount_krw: Decimal, window: Window
) -> Measure:
    """Net return selling at the close of the bar that ends ``horizon`` after fill."""
    closes_at = fill.at + horizon
    if closes_at > window.evaluated_at:
        return Measure(None, "window_open")
    bar = bars.get(closes_at - MINUTE)
    if bar is None or bar.received_at > window.evaluated_at:
        late = window.evaluated_at >= closes_at + window.lag
        return Measure(None, "data_missing" if late else "window_open")
    value = _net_return(fill.price, bar.close)
    return Measure(value.quantize(_RATIO), pnl_krw=(amount_krw * value).quantize(_KRW))


def max_further_drawdown(bars: Bars, fill: Fill, window: Window) -> Measure:
    """Lowest low from the filling bar to 24h after the fill, against the fill price.

    Zero means no low below the fill price. Every minute must be stored.
    """
    end = fill.at + timedelta(hours=24)
    if end > window.evaluated_at:
        return Measure(None, "window_open")
    start = fill.at - MINUTE
    lowest: Decimal | None = None
    while start < end:
        bar = bars.get(start)
        if bar is None or bar.received_at > window.evaluated_at:
            late = window.evaluated_at >= start + MINUTE + window.lag
            return Measure(None, "data_missing" if late else "window_open")
        lowest = bar.low if lowest is None else min(lowest, bar.low)
        start += MINUTE
    assert lowest is not None
    return Measure(min(Decimal(0), lowest / fill.price - 1).quantize(_RATIO))


def _filled(
    arm: Arm,
    plan: CoinPlan,
    bars: Bars,
    bar: Bar,
    reference: Decimal,
    window: Window,
    recovery: Fifteen | None = None,
) -> ArmResult:
    fill = Fill(
        reference_price=reference,
        price=reference + SLIPPAGE_TICKS_PER_SIDE * upbit_krw_tick(reference),
        basis="virtual_zone_touch_plus_one_tick",
        at=bar.start + MINUTE,
    )
    hour, day = (
        horizon_return(bars, fill, horizon, plan.amount_krw, window)
        for horizon in HORIZONS
    )
    return ArmResult(
        arm,
        "virtual_fill",
        None,
        signal_at=fill.at,
        recovery_closed_at=None if recovery is None else recovery.end,
        recovery_known_at=None if recovery is None else recovery.known_at,
        fill=fill,
        return_1h=hour,
        return_24h=day,
        max_further_drawdown_24h=max_further_drawdown(bars, fill, window),
    )


def price_touch(plan: CoinPlan, bars: Bars, window: Window) -> ArmResult:
    """Arm A: buy when a closed minute's low reaches the first zone upper bound."""
    start = ceil_minute(window.start)
    while start + MINUTE <= window.end:
        bar = _minute(bars, start, window)
        if bar == "pending":
            return ArmResult("price_touch", "signal_not_fired", "window_open")
        if isinstance(bar, str):
            return ArmResult(
                "price_touch",
                "data_missing",
                "coin_minute_missing",
                event_minute=start,
            )
        if bar.low <= plan.first_zone.high:
            # A resting bid at the upper bound; a bar opening below it fills there.
            reference = min(bar.open, plan.first_zone.high)
            return _filled("price_touch", plan, bars, bar, reference, window)
        start += MINUTE
    return ArmResult("price_touch", "signal_not_fired", "window_closed")


def recovery_retest(
    plan: CoinPlan,
    bars: Bars,
    btc: CoinPlan,
    btc_bars: Bars,
    window: Window,
) -> ArmResult:
    """Arm B: a closed 15m bar at or above the recovery line, then a zone retest.

    From the decision instant on, a low under the decided day low or the hold-off
    line cancels the coin, and a BTC low under BTC's decided day low cancels every
    other coin. A cancel in the same minute as a retest wins.
    """
    arm: Arm = "recovery_retest"
    is_alt = plan.symbol != BENCHMARK_SYMBOL
    recovery: Fifteen | None = None

    def stop(outcome: OutcomeClass, reason: str, minute: datetime | None = None):
        return ArmResult(
            arm,
            outcome,
            reason,
            recovery_closed_at=None if recovery is None else recovery.end,
            recovery_known_at=None if recovery is None else recovery.known_at,
            event_minute=minute,
        )

    start = ceil_minute(window.decided_at)
    while start + MINUTE <= window.end:
        bar = _minute(bars, start, window)
        if bar == "pending":
            return stop("signal_not_fired", "window_open")
        if isinstance(bar, str):
            return stop("data_missing", "coin_minute_missing", start)
        btc_bar: Bar | None = None
        if is_alt:
            found = _minute(btc_bars, start, window)
            if found == "pending":
                return stop("signal_not_fired", "window_open")
            if isinstance(found, str):
                return stop("data_missing", "btc_minute_missing", start)
            btc_bar = found
        if bar.low < plan.day_low:
            return stop("cancelled_new_low", "new_day_low", start)
        if plan.hold_off_line is not None and bar.low < plan.hold_off_line:
            return stop("cancelled_new_low", "hold_off_line_broken", start)
        if btc_bar is not None and btc_bar.low < btc.day_low:
            return stop("cancelled_new_low", "btc_new_day_low", start)
        zone = plan.first_zone
        if (
            recovery is not None
            and start >= window.start
            and start >= recovery.known_at
            and bar.low <= zone.high
            and bar.high >= zone.low
        ):
            reference = min(max(bar.open, zone.low), zone.high)
            return _filled(arm, plan, bars, bar, reference, window, recovery)
        closes_at = start + MINUTE
        if (
            recovery is None
            and closes_at > window.start
            and closes_at == floor_fifteen(closes_at)
        ):
            bucket = fifteen_minute_bar(bars, closes_at - FIFTEEN, window)
            if bucket is None:
                # Only a minute before the decision instant can still be unknown
                # here, or the bucket's own receipt deadline has not passed.
                if window.evaluated_at < closes_at + window.lag:
                    return stop("signal_not_fired", "window_open")
                return stop("data_missing", "coin_minute_missing", closes_at - FIFTEEN)
            if bucket.close >= plan.recovery_line:
                recovery = bucket
        start += MINUTE
    return stop("signal_not_fired", "window_closed")


def cash() -> ArmResult:
    """Arm C: never buys."""
    return ArmResult("cash", "signal_not_fired", "cash_arm_no_buy")
