"""Closed-prefix ORB signal detection for the paper runner.

The sealed replay rule engine remains pinned independently. This helper only
evaluates the opening range and signal bars received so far.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from research.orb_replay.rules import ET, OPENING_MINUTES, SIGNAL_MINUTES, Bar


def opening_range_signal(
    session_date: date, closed_bars: Sequence[Bar], n: int
) -> Bar | None:
    """Return the first breakout in a complete prefix of already closed bars."""
    by_minute: dict[int, list[Bar]] = {}
    for bar in closed_bars:
        local = bar.start.astimezone(ET)
        if local.date() != session_date:
            continue
        minute = local.hour * 60 + local.minute
        by_minute.setdefault(minute, []).append(bar)

    minutes = tuple(m for m in SIGNAL_MINUTES if m <= max(by_minute, default=0))
    required = (*OPENING_MINUTES, *minutes)
    if not minutes or any(len(found) > 1 for found in by_minute.values()):
        return None
    if any(minute not in by_minute for minute in required):
        return None
    for minute in required:
        bar = by_minute[minute][0]
        if (
            any(
                not price.is_finite() or price <= 0
                for price in (bar.open, bar.high, bar.low, bar.close)
            )
            or bar.high < bar.low
        ):
            return None

    opening_high = max(by_minute[minute][0].high for minute in OPENING_MINUTES)
    run = 0
    for minute in minutes:
        bar = by_minute[minute][0]
        run = run + 1 if bar.close > opening_high else 0
        if run >= n:
            return bar
    return None
