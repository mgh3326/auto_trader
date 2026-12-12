"""5-minute RSI(14) of stored KR research minutes, computed at read time.

``observe_day`` is the pure reference: it turns one KST session day of stored
minutes into the confirmed 5-minute buckets and their Wilder RSI as a recorder
running at ``as_of`` would have seen them. The candidate scoring factor
``rsi_5m`` applies the point-in-time rule on top of it at read time (hk 8713),
so nothing is stored any more; ``research.kr_rsi_5m`` (hk 7790/7901) keeps its
historical rows but has no writer or reader.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd
from sqlalchemy import Date, DateTime, Text, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.technical_math import DEFAULT_RSI_PERIOD, calculate_rsi_series

BUCKET_WIDTH = timedelta(minutes=5)
GRACE = timedelta(seconds=180)
MINUTE = timedelta(minutes=1)
#: A minute row whose ``retrieved_at`` is not a first receipt (hk 6145).
_NOT_FIRST_RECEIPT = (
    "batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'"
)

# Every first-receipt minute of one KST session day that starts before the
# cutoff, whenever it was received: a bucket whose minutes arrive after the
# cutoff must stay visible so it reads as unproven instead of vanishing.
_READ_MINUTES = text(f"""
    SELECT symbol, venue, time, close, retrieved_at
    FROM public.kr_candles_1m_evidence
    WHERE session_date_kst = :day AND symbol IN :symbols
      AND venue IN ('KRX', 'NTX') AND time < :cutoff
      AND {_NOT_FIRST_RECEIPT}
""").bindparams(
    bindparam("symbols", expanding=True, type_=Text),
    bindparam("day", type_=Date),
    bindparam("cutoff", type_=DateTime(timezone=True)),
)

# Symbols that have first-receipt minutes in [floor, before), probed one symbol
# at a time so the scan stops at the first hit.
_EARLIER_SYMBOLS = text("""
    SELECT s.symbol
    FROM unnest(CAST(:symbols AS text[])) AS s(symbol)
    WHERE EXISTS (
        SELECT 1 FROM public.kr_candles_1m_evidence AS b
        WHERE b.symbol = s.symbol AND b.venue IN ('KRX', 'NTX')
          AND b.time >= :floor AND b.time < :before
          AND b.retrieved_at < :cutoff
          AND b.batch_id NOT ILIKE '%backfill%' AND b.batch_id NOT ILIKE 'promote-%'
    )
""")


@dataclass(frozen=True)
class ResearchMinute:
    symbol: str
    venue: str
    time_utc: datetime
    close: Decimal
    retrieved_at: datetime


@dataclass(frozen=True)
class RsiObservation:
    symbol: str
    venue: str
    bucket_start: datetime
    rsi: float | None
    reason: str | None
    first_received_at: datetime
    late: bool


def observe_day(
    minutes: list[ResearchMinute], *, as_of: datetime
) -> list[RsiObservation]:
    """Compute each confirmed prefix from one KST session day's minute rows.

    A nonempty bucket with missing minutes confirms after the grace period.
    Its close comes from the latest stored minute. Empty buckets have no close.
    The observation's bucket_start is the basis, and receipt metadata covers
    the full Wilder input prefix.
    """
    buckets: dict[tuple[str, str, datetime], list[ResearchMinute]] = defaultdict(list)
    for minute in minutes:
        if minute.retrieved_at > as_of or minute.time_utc + MINUTE > as_of:
            continue
        start = minute.time_utc.replace(
            minute=minute.time_utc.minute // 5 * 5, second=0, microsecond=0
        )
        buckets[minute.symbol, minute.venue, start].append(minute)

    confirmed: dict[tuple[str, str], list[tuple[datetime, Decimal, datetime]]] = (
        defaultdict(list)
    )
    for (symbol, venue, start), rows in sorted(buckets.items()):
        end = start + BUCKET_WIDTH
        if len(rows) < 5 and as_of < end + GRACE:
            continue
        close = max(rows, key=lambda row: row.time_utc).close
        received = max(row.retrieved_at for row in rows)
        confirmed[symbol, venue].append((start, close, received))

    observations = []
    for (symbol, venue), bars in confirmed.items():
        closes = pd.Series([float(close) for _, close, _ in bars], dtype=float)
        values = calculate_rsi_series(closes)
        first_received_at = bars[0][2]
        late = False
        for index, (start, _, received) in enumerate(bars):
            first_received_at = max(first_received_at, received)
            late |= received > start + BUCKET_WIDTH + GRACE
            rsi = None
            if index < DEFAULT_RSI_PERIOD:
                reason = "insufficient_bars"
            elif pd.isna(value := values.iloc[index]):
                reason = "undefined_rsi"
            else:
                rsi = float(value)
                reason = None
            observations.append(
                RsiObservation(
                    symbol, venue, start, rsi, reason, first_received_at, late
                )
            )
    return observations


async def read_minutes(
    session: AsyncSession, day: date, symbols: list[str], cutoff: datetime
) -> list[ResearchMinute]:
    """The KST session day's first-receipt minutes starting before ``cutoff``."""
    result = await session.execute(
        _READ_MINUTES, {"day": day, "symbols": symbols, "cutoff": cutoff}
    )
    return [ResearchMinute(*row) for row in result]


async def read_symbols_with_minutes_between(
    session: AsyncSession,
    symbols: list[str],
    floor: datetime,
    before: datetime,
    cutoff: datetime,
) -> set[str]:
    """Symbols with a first-receipt minute in ``[floor, before)`` received before ``cutoff``."""
    if not symbols:
        return set()
    result = await session.execute(
        _EARLIER_SYMBOLS,
        {"symbols": symbols, "floor": floor, "before": before, "cutoff": cutoff},
    )
    return {row[0] for row in result}
