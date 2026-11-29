from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.upbit_squeeze_shadow.rules import (
    Bar15m,
    MinuteCandle,
    build_15m_bars,
    evaluate_states,
    exact_decimal,
    realized_variance,
)

pytestmark = pytest.mark.unit

START = datetime(2026, 11, 1, tzinfo=UTC)


def flat_bar(index: int, close: str = "100") -> Bar15m:
    opened = START + timedelta(minutes=15 * index)
    c = Decimal(close)
    return Bar15m(
        opened,
        opened + timedelta(minutes=15),
        c,
        c + Decimal("0.01"),
        c - Decimal("0.01"),
        c,
        True,
    )


def minute(time: datetime, close: str = "100") -> MinuteCandle:
    value = Decimal(close)
    return MinuteCandle(time, value, value, value, value)


def test_incomplete_15m_bar_is_unknown_and_breaks_indicator_run() -> None:
    bars = [flat_bar(i) for i in range(101)]
    bars[100] = Bar15m(
        bars[100].open_at, bars[100].close_at, None, None, None, None, False
    )
    state = evaluate_states(bars)[-1]
    assert (state.state, state.reason, state.is_release) == (
        "UNKNOWN",
        "missing_minutes",
        False,
    )


def test_short_warmup_is_unknown() -> None:
    state = evaluate_states([flat_bar(i) for i in range(99)])[-1]
    assert (state.state, state.reason) == ("UNKNOWN", "warmup_short")


def test_first_known_on_to_off_transition_is_release() -> None:
    bars = [flat_bar(i) for i in range(100)]
    bars.append(flat_bar(100, "101"))
    states = evaluate_states(bars)
    assert states[-2].state == "ON"
    assert states[-1].state == "OFF"
    assert states[-1].is_release is True
    assert not any(item.is_release for item in states[:-1])


def test_build_15m_requires_every_minute() -> None:
    rows = [minute(START + timedelta(minutes=i)) for i in range(15)]
    rows.pop(8)
    (bar,) = build_15m_bars(rows, start=START, end=START + timedelta(minutes=15))
    assert bar.complete is False
    assert bar.close is None


def test_realized_variance_is_null_when_any_forward_minute_is_missing() -> None:
    start = START + timedelta(hours=1)
    rows = [minute(start - timedelta(minutes=1))]
    rows.extend(minute(start + timedelta(minutes=i)) for i in range(60) if i != 27)
    assert (
        realized_variance(rows, start=start, end=start + timedelta(minutes=60)) is None
    )


def test_realized_variance_sums_squared_minute_log_returns() -> None:
    start = START + timedelta(hours=1)
    rows = [
        minute(start - timedelta(minutes=1), "100"),
        minute(start, "110"),
        minute(start + timedelta(minutes=1), "100"),
    ]
    expected = Decimal("1.1").ln() ** 2 + (Decimal(1) / Decimal("1.1")).ln() ** 2
    assert (
        realized_variance(rows, start=start, end=start + timedelta(minutes=2))
        == expected
    )


def test_exact_decimal_rendering_preserves_decimal_value() -> None:
    state = evaluate_states([flat_bar(i) for i in range(100)])[-1]
    assert exact_decimal(state.bb_lower) == "100"
    assert exact_decimal(state.bb_upper) == "100"
    assert exact_decimal(Decimal("0.00000000000000000100")) == "0.00000000000000000100"
