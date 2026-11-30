"""SELECT-only reads for the virtual fill and the first-capture retro (hk 7591).

Every statement here is a SELECT. The caller opens the transaction as READ ONLY
with a statement timeout (see ``cli.py``). Nothing is written, and no broker,
order or ledger module is imported.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_BARS_SQL = text(
    """
    SELECT i.venue_symbol AS market,
           last_before.time AS last_before_day_at,
           first_day.time AS first_in_day_at,
           first_day.close AS first_in_day_close,
           first_day.quote_volume AS first_in_day_quote_volume,
           day_count.n AS bars_in_day,
           day_ingest.first_ingested_at AS first_ingested_in_day_at
      FROM public.crypto_instruments i
      LEFT JOIN LATERAL (
            SELECT c.time FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id AND c.time < :day_start
             ORDER BY c.time DESC LIMIT 1) last_before ON true
      LEFT JOIN LATERAL (
            SELECT c.time, c.close, c.quote_volume FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time >= :day_start AND c.time < :day_end
             ORDER BY c.time ASC LIMIT 1) first_day ON true
      LEFT JOIN LATERAL (
            SELECT count(*) AS n FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time >= :day_start AND c.time < :day_end) day_count ON true
      LEFT JOIN LATERAL (
            SELECT min(c.ingested_at) AS first_ingested_at
              FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time >= :day_start AND c.time < :day_end) day_ingest ON true
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.quote_asset = 'KRW'
       AND i.venue_symbol = ANY(:markets)
     ORDER BY i.venue_symbol
    """
)

_INSTRUMENT_SQL = text(
    """
    SELECT venue_symbol FROM public.crypto_instruments
     WHERE venue = 'upbit' AND product = 'spot' AND quote_asset = 'KRW'
       AND venue_symbol = ANY(:markets)
    """
)

_FIRST_CANDIDATE_SQL = text(
    """
    SELECT DISTINCT ON (r.market)
           r.market, s.id AS snapshot_id, s.observed_at,
           r.executable, r.reasons, r.best_bid, r.best_ask, r.spread_bp,
           r.book_received_at, r.payload
      FROM public.upbit_exec_candidate_rows r
      JOIN public.upbit_exec_candidate_snapshots s ON s.id = r.snapshot_id
     WHERE r.market = ANY(:markets)
     ORDER BY r.market, s.observed_at ASC, s.id ASC
    """
)

_CANDIDATE_COUNT_SQL = text(
    """
    SELECT r.market,
           count(*) AS snapshots,
           count(*) FILTER (
               WHERE s.observed_at >= :day_start AND s.observed_at < :day_end
           ) AS snapshots_in_day
      FROM public.upbit_exec_candidate_rows r
      JOIN public.upbit_exec_candidate_snapshots s ON s.id = r.snapshot_id
     WHERE r.market = ANY(:markets)
     GROUP BY r.market
    """
)

_NOTICES_SQL = text(
    """
    SELECT symbol, release_time_utc, source_event_id, first_received_at,
           raw_payload_json ->> 'notice_kind' AS notice_kind
      FROM public.market_events
     WHERE source = 'upbit_notice'
       AND category = 'crypto_exchange_notice'
       AND market = 'crypto'
       AND symbol = ANY(:bases)
     ORDER BY symbol, first_received_at, source_event_id
    """
)

_SNAPSHOT_TOP_AT_SQL = text(
    """
    SELECT r.best_bid, r.best_ask, r.book_received_at, r.payload
      FROM public.upbit_exec_candidate_rows r
     WHERE r.market = :market
       AND r.book_received_at IS NOT NULL
       AND r.book_received_at <= :at
       AND r.book_received_at >= :floor
     ORDER BY r.book_received_at DESC
     LIMIT 1
    """
)


async def load_bars(
    session: AsyncSession,
    markets: Sequence[str],
    day_start: datetime,
    day_end: datetime,
) -> dict[str, dict[str, Any]]:
    """Per market: the day's bars, their first storage time (``ingested_at``, the
    only receipt-like clock on a bar), the first market minute and the last bar
    before the day. Market minutes are statistics, never ordered against receipts.
    Markets without an instrument are absent."""
    rows = (
        await session.execute(
            _BARS_SQL,
            {
                "markets": list(markets),
                "day_start": day_start,
                "day_end": day_end,
            },
        )
    ).mappings()
    return {str(row["market"]): dict(row) for row in rows}


async def load_known_instruments(
    session: AsyncSession, markets: Sequence[str]
) -> set[str]:
    rows = await session.execute(_INSTRUMENT_SQL, {"markets": list(markets)})
    return {str(row[0]) for row in rows}


async def load_first_candidate_rows(
    session: AsyncSession,
    markets: Sequence[str],
    day_start: datetime,
    day_end: datetime,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, int]]]:
    """The first candidate row ever stored per market, and per-market snapshot
    counts (all time and inside the day)."""
    first = (
        await session.execute(_FIRST_CANDIDATE_SQL, {"markets": list(markets)})
    ).mappings()
    counts = (
        await session.execute(
            _CANDIDATE_COUNT_SQL,
            {"markets": list(markets), "day_start": day_start, "day_end": day_end},
        )
    ).mappings()
    return (
        {str(row["market"]): dict(row) for row in first},
        {
            str(row["market"]): {
                "snapshots": int(row["snapshots"]),
                "snapshots_in_day": int(row["snapshots_in_day"]),
            }
            for row in counts
        },
    )


async def load_notices(
    session: AsyncSession, bases: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    rows = (await session.execute(_NOTICES_SQL, {"bases": list(bases)})).mappings()
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(str(row["symbol"]), []).append(dict(row))
    return out


async def load_snapshot_top_at(
    session: AsyncSession, market: str, at: datetime, floor: datetime
) -> dict[str, Any] | None:
    """Latest stored candidate row whose book was received in ``[floor, at]``."""
    row = (
        (
            await session.execute(
                _SNAPSHOT_TOP_AT_SQL, {"market": market, "at": at, "floor": floor}
            )
        )
        .mappings()
        .first()
    )
    return None if row is None else dict(row)
