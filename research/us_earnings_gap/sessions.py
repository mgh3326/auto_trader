"""Regular-session reduction, calendar, measured gaps and event-to-session mapping.

Pure functions over plain data. The corpus reader (`corpus.py`) produces
`SessionAgg` rows; everything here is deterministic and testable on fixtures.

Definitions (pre-registered, see constants.py):

* A symbol-session is *measured* when it has a 09:30 ET bar (entry open), a
  last regular bar whose close is within the day's close tolerance (exit), and
  the previous calendar session is measured too (prior close). The gap is
  `entry_open / prior_exit_close - 1`.
* An event maps to the first calendar session S whose regular open is after the
  release becomes known, provided the release is known in the window
  `[close of the previous calendar session, open of S)`. A release known during
  regular hours is `intraday_release` and is not an opening-gap event.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from .constants import (
    CALENDAR_MIN_SYMBOLS,
    CLOSE_TOLERANCE_MINUTES,
    ET,
    REGULAR_OPEN,
)


@dataclass(frozen=True)
class SessionAgg:
    """Regular-session facts for one symbol on one ET session date."""

    symbol: str
    day: date
    open_price: float | None  # open of the 09:30 ET bar (entry print)
    open_ts: datetime | None  # UTC start of that bar
    exit_price: float | None  # close of the last regular bar (exit print)
    last_ts: datetime | None  # UTC start of the last regular bar


def et_instant(day: date, at: time) -> datetime:
    """UTC instant of `at` (ET wall clock) on `day`."""
    return datetime.combine(day, at, tzinfo=ET).astimezone(UTC)


def open_instant(day: date) -> datetime:
    return et_instant(day, REGULAR_OPEN)


def session_close_instant(last_ts: datetime) -> datetime:
    """A last regular bar starts at `last_ts`; the session ends one minute later."""
    return last_ts + timedelta(minutes=1)


def build_calendar(
    aggs: Iterable[SessionAgg], *, min_symbols: int = CALENDAR_MIN_SYMBOLS
) -> list[date]:
    """Calendar sessions: days on which at least `min_symbols` symbols open."""
    counts: dict[date, int] = {}
    for agg in aggs:
        if agg.open_price is not None:
            counts[agg.day] = counts.get(agg.day, 0) + 1
    return sorted(day for day, n in counts.items() if n >= min_symbols)


def close_instants(aggs: Iterable[SessionAgg]) -> dict[date, datetime]:
    """Measured market close per day: the latest regular bar end seen that day.

    Derived from the data, so half-day closes (13:00 ET) are handled without a
    holiday table.
    """
    closes: dict[date, datetime] = {}
    for agg in aggs:
        if agg.last_ts is None:
            continue
        end = session_close_instant(agg.last_ts)
        if agg.day not in closes or end > closes[agg.day]:
            closes[agg.day] = end
    return closes


def exit_is_at_close(agg: SessionAgg, close_at: datetime) -> bool:
    """True when the exit bar is the last regular bar of the day (within tolerance)."""
    if agg.exit_price is None or agg.last_ts is None:
        return False
    tolerance = timedelta(minutes=CLOSE_TOLERANCE_MINUTES)
    return session_close_instant(agg.last_ts) >= close_at - tolerance


@dataclass(frozen=True)
class Measured:
    """One symbol-session whose opening gap and holding return can be computed."""

    symbol: str
    day: date
    prev_day: date
    prev_exit: float
    entry: float
    exit: float
    gap: float  # entry / prev_exit - 1

    @property
    def side(self) -> int:
        return (self.gap > 0) - (self.gap < 0)

    @property
    def raw_return(self) -> float:
        """Sign-adjusted open-to-close return: positive when the gap continues."""
        return self.side * (self.exit / self.entry - 1.0)

    @property
    def gap_held(self) -> bool:
        """True when the close is still beyond the prior close on the gap side."""
        return self.side * (self.exit / self.prev_exit - 1.0) > 0.0


def build_measured(
    aggs: Mapping[tuple[str, date], SessionAgg],
    calendar: list[date],
    close_at: Mapping[date, datetime],
) -> dict[tuple[str, date], Measured]:
    """Measured symbol-sessions keyed by (symbol, session day)."""
    by_day: dict[date, list[SessionAgg]] = {}
    for agg in aggs.values():
        by_day.setdefault(agg.day, []).append(agg)
    measured: dict[tuple[str, date], Measured] = {}
    for i in range(1, len(calendar)):
        day, prev = calendar[i], calendar[i - 1]
        if day not in close_at or prev not in close_at:
            continue
        for agg in by_day.get(day, []):
            symbol = agg.symbol
            prev_agg = aggs.get((symbol, prev))
            if prev_agg is None or agg.open_price is None:
                continue
            if agg.open_price <= 0 or agg.exit_price is None or agg.exit_price <= 0:
                continue
            if not exit_is_at_close(agg, close_at[day]):
                continue
            if prev_agg.exit_price is None or prev_agg.exit_price <= 0:
                continue
            if prev_agg.open_price is None or prev_agg.open_price <= 0:
                continue
            if not exit_is_at_close(prev_agg, close_at[prev]):
                continue
            gap = agg.open_price / prev_agg.exit_price - 1.0
            measured[(symbol, day)] = Measured(
                symbol=symbol,
                day=day,
                prev_day=prev,
                prev_exit=prev_agg.exit_price,
                entry=agg.open_price,
                exit=agg.exit_price,
                gap=gap,
            )
    return measured


def map_release_to_session(
    known_at: datetime,
    calendar: list[date],
    close_at: Mapping[date, datetime],
) -> tuple[date | None, str | None]:
    """The gap session a release known at `known_at` (UTC) belongs to.

    Returns `(session, None)` or `(None, reason)` with reason one of
    `before_first_session`, `intraday_release`, `after_last_session`,
    `previous_close_unknown`.
    """
    opens = [open_instant(day) for day in calendar]
    i = bisect.bisect_right(opens, known_at)
    if i == 0:
        return None, "before_first_session"
    if i == len(calendar):
        # Every calendar session opens at or before the release. If it falls
        # inside the last session's regular hours it is intraday, not after it.
        last = calendar[-1]
        if last in close_at and known_at < close_at[last]:
            return None, "intraday_release"
        return None, "after_last_session"
    prev = calendar[i - 1]
    if prev not in close_at:
        return None, "previous_close_unknown"
    if known_at < close_at[prev]:
        return None, "intraday_release"
    return calendar[i], None
