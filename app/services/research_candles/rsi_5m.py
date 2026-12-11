"""Record-only RSI(14) observations from stored KR research minutes."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd
from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    Text,
    bindparam,
    column,
    literal_column,
    table,
    text,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.technical_math import DEFAULT_RSI_PERIOD, calculate_rsi_series

POLICY_VERSION = "v1"
BUCKET_WIDTH = timedelta(minutes=5)
GRACE = timedelta(seconds=180)
MINUTE = timedelta(minutes=1)

_READ_MINUTES = text("""
    SELECT symbol, venue, time, close, retrieved_at
    FROM public.kr_candles_1m_evidence
    WHERE session_date_kst = :day AND symbol IN :symbols
      AND venue IN ('KRX', 'NTX')
      AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
      AND retrieved_at <= :as_of
""").bindparams(
    bindparam("symbols", expanding=True, type_=Text),
    bindparam("day", type_=Date),
    bindparam("as_of", type_=DateTime(timezone=True)),
)

_OBSERVATIONS = table(
    "kr_rsi_5m",
    column("symbol", Text),
    column("venue", Text),
    column("bucket_start", DateTime(timezone=True)),
    column("policy_version", Text),
    column("rsi", Float),
    column("reason", Text),
    column("first_received_at", DateTime(timezone=True)),
    column("late", Boolean),
    schema="research",
)

_INSERT = (
    insert(_OBSERVATIONS)
    .on_conflict_do_nothing(
        index_elements=["symbol", "venue", "bucket_start", "policy_version"]
    )
    .returning(literal_column("1"))
)
_INSERT_BATCH_SIZE = 1000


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
    policy_version: str = POLICY_VERSION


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
    session: AsyncSession, day: date, symbols: list[str], as_of: datetime
) -> list[ResearchMinute]:
    result = await session.execute(
        _READ_MINUTES, {"day": day, "symbols": symbols, "as_of": as_of}
    )
    return [ResearchMinute(*row) for row in result]


async def append_observations(
    session: AsyncSession, observations: list[RsiObservation]
) -> int:
    inserted = 0
    for offset in range(0, len(observations), _INSERT_BATCH_SIZE):
        batch = observations[offset : offset + _INSERT_BATCH_SIZE]
        result = await session.execute(_INSERT.values([asdict(row) for row in batch]))
        inserted += len(result.all())
    return inserted
