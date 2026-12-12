"""15m/1h/4h bars aggregated from the stored 1m rows (hk 8829, SELECT only).

The input is exactly the list ``daily_bars.load_bars(.., "1m", ..)`` returns, so
the first-receipt, backfill and auction-revision rules of the 1m path apply
unchanged. Daily rows are never read.

Buckets
    crypto  UTC-aligned (``epoch % size == 0``; 4h = 00/04/08/12/16/20 UTC).
    kr/us   session-aligned: a bucket starts at the start of its stored
            ``session_segment`` and the last bucket of a segment is cut at the
            segment end. A bucket never mixes venues or segments. Minutes whose
            segment has no stored start (``US_DAY``, ``UNKNOWN``, an unclassified
            calendar day) or that lie outside the segment window cannot be
            aligned and are counted, not guessed.

A bar is returned only when its bucket has ended (``end <= as_of``). Coverage is
stated per bar (``minutes_expected`` / ``minutes_present``); unknown is never 0.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.retro_v1 import session_windows
from app.services.retro_v1.daily_bars import Bar
from app.services.retro_v1.session_windows import Window

#: timeframe -> bucket size in minutes.
AGGREGATED_TIMEFRAMES: Final = {"15m": 15, "1h": 60, "4h": 240}

#: Minute rows one aggregated read may load (about 41 days of crypto 1m).
MINUTE_ROW_CAP: Final = 60_000

#: Closed ``coverage_reason`` vocabulary of a bar with missing minutes.
COLLECTION_UNPROVEN: Final = "collection_unproven"
NO_TRADE_MINUTES: Final = "no_trade_minutes"

_KST: Final = ZoneInfo("Asia/Seoul")
_ET: Final = ZoneInfo("America/New_York")
_MINUTE: Final = timedelta(minutes=1)
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
#: Coverage rows are only written for Upbit (``upbit_minute_collection_coverage``).
_COVERAGE_VENUE: Final = "upbit"

_COVERAGE_SQL: Final = """
    SELECT lower(segment) AS covered_from, upper(segment) AS covered_until
    FROM unnest((
        SELECT range_agg(tstzrange(k.covered_from, k.covered_until, '[)'))
        FROM public.upbit_minute_collection_coverage AS k
        WHERE k.market = :symbol AND k.completed_at <= :as_of
          AND k.covered_until > :lo AND k.covered_from < :hi
    )) AS segments(segment)
    ORDER BY 1
"""


@dataclass(frozen=True, slots=True)
class AggBar:
    symbol: str
    start: datetime
    end: datetime
    venue: str | None
    session_segment: str | None
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    #: Sum of per-minute values, only when every minute's value is known.
    value: Decimal | None
    #: ``True`` when the market carries per-minute values at all (kr/us 1m).
    has_value_field: bool
    source: str | None
    source_mixed: bool
    minutes_expected: int
    minutes_present: int
    coverage_reason: str | None = None


@dataclass(frozen=True, slots=True)
class Aggregation:
    bars: list[AggBar]
    #: Minute rows that could not be placed in a bucket (no stored session start).
    unaligned_minutes: int


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _usable(bar: Bar) -> bool:
    return None not in (bar.open, bar.high, bar.low, bar.close)


def _window(
    cache: dict[tuple[str, str, date], Window],
    market: str,
    segment: str,
    day: date,
) -> Window:
    key = (market, segment, day)
    if key not in cache:
        cache[key] = session_windows.session_window(market, segment, day)
    return cache[key]


def _place(
    bar: Bar,
    market: str,
    size: timedelta,
    cache: dict[tuple[str, str, date], Window],
) -> tuple[datetime, datetime, str | None] | None:
    """``(start, end, segment)`` of the bucket a minute belongs to, or None."""
    time = _utc(bar.time)
    if market == "crypto":
        start = _EPOCH + ((time - _EPOCH) // size) * size
        return start, start + size, None
    segment = bar.minute.session_segment if bar.minute is not None else None
    if segment is None:
        return None
    zone = _KST if market == "kr" else _ET
    window = _window(cache, market, segment, time.astimezone(zone).date())
    if window.start is None or window.end is None:
        return None
    if not window.start <= time < window.end:
        return None
    start = window.start + ((time - window.start) // size) * size
    return start, min(start + size, window.end), segment


def aggregate_minutes(minutes: Sequence[Bar], market: str, tf: str) -> Aggregation:
    """Group 1m bars into buckets; closed/window filtering is the caller's."""
    size = timedelta(minutes=AGGREGATED_TIMEFRAMES[tf])
    cache: dict[tuple[str, str, date], Window] = {}
    groups: dict[tuple[str, str | None, datetime], list[Bar]] = defaultdict(list)
    ends: dict[tuple[str, str | None, datetime], datetime] = {}
    unaligned = 0
    for bar in minutes:
        if not _usable(bar):
            continue
        placed = _place(bar, market, size, cache)
        if placed is None:
            unaligned += 1
            continue
        start, end, segment = placed
        key = (bar.venue or "", segment, start)
        groups[key].append(bar)
        ends[key] = end
    bars = [_reduce(rows, key, ends[key], market) for key, rows in groups.items()]
    bars.sort(key=lambda b: (b.start, b.venue or "", b.session_segment or ""))
    return Aggregation(bars, unaligned)


def _reduce(
    rows: list[Bar],
    key: tuple[str, str | None, datetime],
    end: datetime,
    market: str,
) -> AggBar:
    rows = sorted(rows, key=lambda b: _utc(b.time))
    _, segment, start = key
    first, last = rows[0], rows[-1]
    highs = [b.high for b in rows if b.high is not None]
    lows = [b.low for b in rows if b.low is not None]
    assert first.open is not None and last.close is not None
    volumes = [b.volume for b in rows]
    volume = None if None in volumes else sum(volumes, Decimal(0))  # type: ignore[arg-type]
    has_value = market != "crypto"
    values = [b.minute.value if b.minute is not None else None for b in rows]
    value = (
        sum(values, Decimal(0))  # type: ignore[arg-type]
        if has_value and None not in values
        else None
    )
    sources = {b.source for b in rows}
    mixed = len(sources) > 1
    return AggBar(
        symbol=first.symbol,
        start=start,
        end=end,
        venue=first.venue,
        session_segment=segment,
        open=first.open,
        high=max(highs),
        low=min(lows),
        close=last.close,
        volume=volume,
        value=value,
        has_value_field=has_value,
        source=None if mixed else next(iter(sources)),
        source_mixed=mixed,
        minutes_expected=int((end - start) / _MINUTE),
        minutes_present=len({_utc(b.time) for b in rows}),
    )


def select_closed(
    bars: Sequence[AggBar],
    *,
    lo: datetime,
    hi: datetime,
    as_of: datetime,
    loaded_until: datetime | None = None,
) -> list[AggBar]:
    """Closed buckets starting in ``[lo, hi)``.

    ``loaded_until`` is the last loaded minute of a truncated read: a bucket
    ending after it may be missing minutes and is dropped.
    """
    out = [
        bar
        for bar in bars
        if lo <= bar.start < hi
        and bar.end <= as_of
        and (loaded_until is None or bar.end <= loaded_until)
    ]
    return out


async def load_upbit_coverage(
    session: AsyncSession,
    symbol: str,
    *,
    lo: datetime,
    hi: datetime,
    as_of: datetime,
) -> list[tuple[datetime, datetime]]:
    """Collection ranges (completed by ``as_of``) that touch ``[lo, hi)``."""
    result = await session.execute(
        text(_COVERAGE_SQL), {"symbol": symbol, "as_of": as_of, "lo": lo, "hi": hi}
    )
    return [
        (_utc(row["covered_from"]), _utc(row["covered_until"]))
        for row in result.mappings().all()
    ]


def needs_coverage(bar: AggBar) -> bool:
    return bar.minutes_present < bar.minutes_expected


def apply_coverage(
    bars: Sequence[AggBar],
    market: str,
    ranges: Sequence[tuple[datetime, datetime]] | None,
) -> list[AggBar]:
    """State why minutes are missing from crypto bars (kr/us bars are unchanged).

    Upbit omits minutes without a trade, so a missing minute is a gap only if
    collection was not running. Collection counts as proven for a bucket only
    when one stored coverage range spans the whole bucket; otherwise (or when
    the ranges could not be read, ``None``) the reason is ``collection_unproven``.
    """
    if market != "crypto":
        return list(bars)
    out: list[AggBar] = []
    for bar in bars:
        if not needs_coverage(bar):
            out.append(bar)
            continue
        proven = (
            ranges is not None
            and bar.venue == _COVERAGE_VENUE
            and any(lo <= bar.start and bar.end <= hi for lo, hi in ranges)
        )
        out.append(
            replace(
                bar,
                coverage_reason=NO_TRADE_MINUTES if proven else COLLECTION_UNPROVEN,
            )
        )
    return out
