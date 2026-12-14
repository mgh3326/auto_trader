"""Stored KR minute fixtures for the on-read 5-minute RSI (hk 8713)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.research_candles.rsi_5m import ResearchMinute

KST = ZoneInfo("Asia/Seoul")
MINUTE = timedelta(minutes=1)
BUCKET = 5 * MINUTE
#: The writer's lag: a minute is received this long after it closes.
LAG = timedelta(seconds=10)
#: Closes whose Wilder RSI(14) is defined from the 15th bucket on.
WAVE = [100 + (index % 3) + index // 3 for index in range(17)]


def kst(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=KST)


def bucket_minutes(
    symbol: str,
    start: datetime,
    close: int,
    *,
    venue: str = "KRX",
    offsets=range(5),
    delay: timedelta = LAG,
    late: dict[int, timedelta] | None = None,
) -> list[ResearchMinute]:
    """One bucket's stored minutes; the last stored minute carries ``close``.

    ``late`` overrides the receipt delay of single minute offsets.
    """
    late = late or {}
    return [
        ResearchMinute(
            symbol,
            venue,
            start + offset * MINUTE,
            Decimal(close if offset == max(offsets) else close + 50),
            start + (offset + 1) * MINUTE + late.get(offset, delay),
        )
        for offset in offsets
    ]


def session_minutes(
    symbol: str,
    day: date,
    closes: list[int],
    *,
    venue: str = "KRX",
    open_at: tuple[int, int] = (9, 0),
    **kwargs,
) -> list[ResearchMinute]:
    """Complete buckets from ``open_at`` with one close per bucket."""
    first = kst(day, *open_at)
    rows: list[ResearchMinute] = []
    for index, close in enumerate(closes):
        rows += bucket_minutes(
            symbol, first + index * BUCKET, close, venue=venue, **kwargs
        )
    return rows


def bucket_start(day: date, index: int, open_at: tuple[int, int] = (9, 0)) -> datetime:
    return kst(day, *open_at) + index * BUCKET
