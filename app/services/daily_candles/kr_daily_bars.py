"""Settlement rule for KR rows of ``public.kr_candles_1d`` (hk 6245, hk 7647).

A KST trading day is still trading on its own date: a KIS/Toss daily frame
requested on day D carries a bar for D whose close is the price at the moment
of the run (after-market 16:00-20:00 KST included), not the settled close.
hk 7095 reads a stored bar as settled from 20:00 KST on, so persisting the
same-day bar turns an after-hours print into "the settled close" — the hk 7647
audit measured 105,560 on 2026-12-01 stored as 151,000 (after-hours) while the
KRX regular close was 150,100, and 269/351 candidates on 2026-11-30 held a
20:25 value that differed from the next day's settled value.

Every writer therefore drops rows whose KST bar date is not strictly before
the run's KST today:

* ``daily_candles.sync_service`` (the daily sync, hk 6245),
* ``daily_candles.read_service.write_back_kr`` (``get_ohlcv`` read-through),
* ``market_data_indicators._cache_first_kr`` (indicator read-through),
* the operator daily collectors that write ``kr_candles_1d`` directly
  (Kiwoom Stage 2, NHPLUG live periods).

Reads are unaffected: only the write is filtered, so a caller still receives
the live frame including today's bar.

The module lives in the ``daily_candles`` package because that package is the
owner of the store and of this rule; ``app.services.market_data`` re-exports
``market_data.service`` (which imports ``read_service``), so importing a leaf
module from there at read-service import time would be circular.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Protocol

from app.core.timezone import KST, today_kst


class _TimedRow(Protocol):
    """Anything carrying a bar's UTC timestamp, e.g. ``DailyCandleRow``."""

    time_utc: datetime


def kr_daily_bar_kst_date(bar_time: datetime) -> date:
    """KST calendar date of a daily bar timestamp (naive values are UTC)."""
    if bar_time.tzinfo is None:
        bar_time = bar_time.replace(tzinfo=UTC)
    return bar_time.astimezone(KST).date()


def kr_daily_bar_is_settled(bar_time: datetime, *, run_date: date) -> bool:
    """True when the bar's KST session day is earlier than the run's KST today."""
    return kr_daily_bar_kst_date(bar_time) < run_date


def kr_run_date(now: datetime | None = None) -> date:
    """KST calendar date of a run clock (a naive clock is read as KST)."""
    if now is None:
        return today_kst()
    if now.tzinfo is None:
        return now.date()
    return now.astimezone(KST).date()


def drop_same_day_kr_rows[T: _TimedRow](
    rows: Sequence[T], *, run_date: date | None = None
) -> tuple[list[T], int]:
    """Split ``rows`` into settled rows and a count of dropped same-day rows.

    ``run_date`` defaults to the current KST date. Only the persistence of a
    bar is gated; the caller keeps any dropped row for its own read response.
    """
    current = run_date if run_date is not None else today_kst()
    kept = [
        row for row in rows if kr_daily_bar_is_settled(row.time_utc, run_date=current)
    ]
    return kept, len(rows) - len(kept)


__all__ = [
    "drop_same_day_kr_rows",
    "kr_daily_bar_is_settled",
    "kr_daily_bar_kst_date",
    "kr_run_date",
]
