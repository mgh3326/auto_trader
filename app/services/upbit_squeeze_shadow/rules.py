"""Pure rules for Upbit 15-minute squeeze states and release events (hk 7246)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

BAR = timedelta(minutes=15)
MINUTE = timedelta(minutes=1)
HISTORY = 100
BB_WINDOW = 20
EMA_WINDOW = 20
ATR_WINDOW = 20
ZERO = Decimal(0)
TWO = Decimal(2)
BB_MULTIPLIER = Decimal(2)
KC_MULTIPLIER = Decimal("1.5")

State = Literal["ON", "OFF", "UNKNOWN"]


@dataclass(frozen=True, slots=True)
class MinuteCandle:
    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class Bar15m:
    open_at: datetime
    close_at: datetime
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    complete: bool


@dataclass(frozen=True, slots=True)
class BarState:
    open_at: datetime
    close_at: datetime
    state: State
    reason: str | None
    bb_lower: Decimal | None
    bb_upper: Decimal | None
    kc_lower: Decimal | None
    kc_upper: Decimal | None
    is_release: bool


def utc_floor(value: datetime, seconds: int) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    value = value.astimezone(UTC)
    epoch = int(value.timestamp())
    return datetime.fromtimestamp(epoch - epoch % seconds, tz=UTC)


def build_15m_bars(
    rows: list[MinuteCandle], *, start: datetime, end: datetime
) -> list[Bar15m]:
    """Build [start, end) UTC bars; any minute gap makes its 15m bar incomplete."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("bar range must be timezone-aware")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if start != utc_floor(start, 900) or end != utc_floor(end, 900) or end < start:
        raise ValueError("range bounds must be ordered UTC-aligned 15m boundaries")
    by_minute = {row.time.astimezone(UTC): row for row in rows}
    result: list[Bar15m] = []
    opened = start
    while opened < end:
        minutes = [by_minute.get(opened + i * MINUTE) for i in range(15)]
        close_at = opened + BAR
        if any(row is None for row in minutes):
            result.append(Bar15m(opened, close_at, None, None, None, None, False))
        else:
            candles = [row for row in minutes if row is not None]
            result.append(
                Bar15m(
                    opened,
                    close_at,
                    candles[0].open,
                    max(c.high for c in candles),
                    min(c.low for c in candles),
                    candles[-1].close,
                    True,
                )
            )
        opened += BAR
    return result


def _mean(values: list[Decimal]) -> Decimal:
    return sum(values, ZERO) / Decimal(len(values))


def _true_range(bar: Bar15m, previous_close: Decimal) -> Decimal:
    assert bar.high is not None and bar.low is not None
    return max(
        bar.high - bar.low,
        abs(bar.high - previous_close),
        abs(bar.low - previous_close),
    )


def evaluate_states(
    bars: list[Bar15m], *, previous_state: State | None = None
) -> list[BarState]:
    """Evaluate consecutive bars; gaps reset warmup and can never signal release."""
    output: list[BarState] = []
    closes: list[Decimal] = []
    ranges: list[Decimal] = []
    previous_close: Decimal | None = None
    ema: Decimal | None = None
    atr: Decimal | None = None
    prior = previous_state
    alpha = TWO / Decimal(EMA_WINDOW + 1)

    for bar in bars:
        if not bar.complete:
            item = BarState(
                bar.open_at,
                bar.close_at,
                "UNKNOWN",
                "missing_minutes",
                None,
                None,
                None,
                None,
                False,
            )
            output.append(item)
            closes, ranges = [], []
            previous_close = ema = atr = None
            prior = "UNKNOWN"
            continue

        assert bar.close is not None
        if previous_close is None:
            closes = [bar.close]
            ranges = []
            ema = atr = None
        else:
            closes.append(bar.close)
            ranges.append(_true_range(bar, previous_close))
        if ema is None and len(closes) >= EMA_WINDOW:
            ema = _mean(closes[:EMA_WINDOW])
        elif ema is not None:
            ema = alpha * bar.close + (Decimal(1) - alpha) * ema
        if atr is None and len(ranges) >= ATR_WINDOW:
            atr = _mean(ranges[:ATR_WINDOW])
        elif atr is not None:
            atr = (atr * Decimal(ATR_WINDOW - 1) + ranges[-1]) / Decimal(ATR_WINDOW)

        bb_lower = bb_upper = kc_lower = kc_upper = None
        if len(closes) >= BB_WINDOW:
            window = closes[-BB_WINDOW:]
            average = _mean(window)
            variance = sum(
                ((value - average) ** 2 for value in window), ZERO
            ) / Decimal(BB_WINDOW)
            deviation = variance.sqrt()
            bb_lower, bb_upper = (
                average - BB_MULTIPLIER * deviation,
                average + BB_MULTIPLIER * deviation,
            )
        if ema is not None and atr is not None:
            kc_lower, kc_upper = ema - KC_MULTIPLIER * atr, ema + KC_MULTIPLIER * atr

        contiguous = len(closes)
        if contiguous < HISTORY or bb_lower is None or kc_lower is None:
            state: State = "UNKNOWN"
            reason = "warmup_short"
        else:
            state = "ON" if bb_lower > kc_lower and bb_upper < kc_upper else "OFF"
            reason = None
        release = prior == "ON" and state == "OFF"
        item = BarState(
            bar.open_at,
            bar.close_at,
            state,
            reason,
            bb_lower,
            bb_upper,
            kc_lower,
            kc_upper,
            release,
        )
        output.append(item)
        prior = state
        previous_close = bar.close

    return output


def realized_variance(
    minute_rows: list[MinuteCandle], *, start: datetime, end: datetime
) -> Decimal | None:
    """Sum squared close-to-close log returns for every minute in [start,end).

    ``start`` is the first labeled minute open. Sixty one-minute candles
    and the immediately preceding close produce 60 returns. Any missing
    candle makes the result unknown.
    """
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise ValueError("realized variance range must be positive and timezone-aware")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if (end - start) % MINUTE:
        raise ValueError("realized variance range must be minute-aligned")
    by_time = {row.time.astimezone(UTC): row for row in minute_rows}
    count = int((end - start) / MINUTE)
    previous = by_time.get(start - MINUTE)
    # The baseline is the close of the last minute ending at ``start``.
    if previous is None:
        return None
    total = ZERO
    for index in range(count):
        current = by_time.get(start + index * MINUTE)
        if current is None or previous.close <= ZERO or current.close <= ZERO:
            return None
        change = (current.close / previous.close).ln()
        total += change * change
        previous = current
    return total


def exact_decimal(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")
