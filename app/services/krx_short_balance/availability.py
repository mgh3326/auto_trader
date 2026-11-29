"""Provisional ``available_at`` rule for the KRX short-balance extract (hk 7347).

``inferred_t_plus_2_sessions``: a row for trade date T becomes usable at 09:00 KST on
the second XKRX session strictly after T. The publication time is not measured yet,
so the rule is recorded in ``available_at_basis`` and must not be treated as observed.
Fail-closed: when the calendar cannot confirm both following sessions, there is no
``available_at`` and the row is not imported.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from app.services.market_events.session_calendar import next_trading_session

AVAILABLE_AT_BASIS = "inferred_t_plus_2_sessions"
_KST = ZoneInfo("Asia/Seoul")
_OPEN_KST = time(9, 0)


def available_at_for(
    trade_date: date, next_session: Callable[[date], date | None]
) -> datetime | None:
    """09:00 KST on the second session after ``trade_date``, or None if unconfirmed."""
    first = next_session(trade_date)
    if first is None:
        return None
    second = next_session(first)
    if second is None:
        return None
    return datetime.combine(second, _OPEN_KST, tzinfo=_KST)


def xkrx_available_at(trade_date: date) -> datetime | None:
    """:func:`available_at_for` using the XKRX calendar (fail-closed on calendar errors)."""
    return available_at_for(trade_date, lambda day: next_trading_session("kr", day))


class CachedAvailability:
    """Memoize the calendar lookup per trade date (the extract has ~700 dates)."""

    def __init__(self, resolve: Callable[[date], datetime | None] = xkrx_available_at):
        self._resolve = resolve
        self._cache: dict[date, datetime | None] = {}

    def __call__(self, trade_date: date) -> datetime | None:
        if trade_date not in self._cache:
            self._cache[trade_date] = self._resolve(trade_date)
        return self._cache[trade_date]
