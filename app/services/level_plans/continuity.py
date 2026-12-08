"""Minute-continuity rule over stored 1m rows (pure; only the exchange calendar).

Moved out of ``outcomes`` so a reader that must not reach the order or ledger
closure behind that module can prove coverage by the same rule (hk 8579).
"""

from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.services.market_events.session_calendar import (
    regular_session_bounds,
    trading_session_status,
)

_ONE_MINUTE = timedelta(minutes=1)
_KST = ZoneInfo("Asia/Seoul")
_ET = ZoneInfo("America/New_York")

#: Continuous-trading minute windows (KST, start inclusive, end exclusive) whose
#: every minute start must be stored before KR coverage counts as continuous.
#: Mirrors ``session_segment_of``; ``test_outcomes.py`` pins the two together.
#: The KRX closing auction (15:20-15:30) has no continuous trading, so it is not
#: required here.
_KR_WINDOWS = {
    "kr": ((time(9, 0), time(15, 20)),),
    "kr_nxt": ((time(8, 0), time(8, 50)), (time(15, 40), time(20, 0))),
}


@lru_cache(maxsize=256)
def _expected_windows(
    market: str, day: date
) -> tuple[tuple[datetime, datetime], ...] | None:
    """UTC continuous-trading windows of a local session date, or ``None`` if unknown."""
    if market == "us":
        status = trading_session_status("us", day)
        if status == "closed":
            return ()
        bounds = regular_session_bounds("us", day) if status == "open" else None
        return None if bounds is None else (bounds,)
    status = trading_session_status("kr", day)
    if status == "closed":
        return ()
    if status != "open":
        return None
    return tuple(
        (
            datetime.combine(day, opens, _KST).astimezone(UTC),
            datetime.combine(day, closes, _KST).astimezone(UTC),
        )
        for opens, closes in _KR_WINDOWS[market]
    )


def session_windows(
    market: str, day: date
) -> tuple[tuple[datetime, datetime], ...] | None:
    """Continuous-trading windows (UTC) of a local session date, ``None`` if unknown."""
    return _expected_windows(market, day)


def first_missing_minute(
    start: datetime, end: datetime, present: Collection[datetime]
) -> datetime | None:
    """First minute start of ``[start, end)`` with no stored row, or ``None``.

    Only minutes that end by ``end`` are required.
    """
    minute = start
    while minute + _ONE_MINUTE <= end:
        if minute not in present:
            return minute
        minute += _ONE_MINUTE
    return None


def continuous_until(
    market: str,
    window_start: datetime,
    end: datetime,
    present: Collection[datetime],
) -> datetime:
    """First instant the stored minutes stop being continuous, or ``end``.

    Without a per-run receipt for KR and US, continuity is proven by the rows
    themselves: every minute of every continuous-trading window between
    ``window_start`` and ``end`` needs a stored row (any volume). An absent minute
    is a gap even when the provider merely omitted a no-trade minute, because
    that cannot be told apart from a missed collection. A date the calendar
    cannot classify is a gap as well.
    """
    if end <= window_start:
        return end
    zone = _ET if market == "us" else _KST
    day = window_start.astimezone(zone).date()
    last_day = (end - timedelta(microseconds=1)).astimezone(zone).date()
    while day <= last_day:
        windows = _expected_windows(market, day)
        if windows is None:
            return max(window_start, datetime.combine(day, time.min, zone))
        for opens, closes in windows:
            missing = first_missing_minute(
                max(opens, window_start), min(closes, end), present
            )
            if missing is not None:
                return missing
        day += timedelta(days=1)
    return end
