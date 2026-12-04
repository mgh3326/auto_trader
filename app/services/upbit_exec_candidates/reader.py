"""SELECT-only reads for the candidate snapshot (hk 7356).

Every statement here is a SELECT. Price inputs come from the stored one-minute
bars (``crypto_candles_1m``), so the ranking can be replayed from the database.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.collection_usage import record_collection_reader_hits
from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates.events import Notice
from app.services.upbit_exec_candidates.ranking import PriceInputs

_PRICE_SQL = text(
    """
    SELECT i.venue_symbol AS market,
           e.time AS end_time, e.close AS end_close,
           s1.time AS start_1h_time, s1.close AS start_1h_close,
           s24.time AS start_24h_time, s24.close AS start_24h_close,
           v.value_sum, v.bar_count, v.null_quote_volume
      FROM public.crypto_instruments i
      LEFT JOIN LATERAL (
            SELECT c.time, c.close FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time > :end_floor AND c.time <= :anchor
             ORDER BY c.time DESC LIMIT 1) e ON true
      LEFT JOIN LATERAL (
            SELECT c.time, c.close FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time > :start_1h_floor AND c.time <= :start_1h
             ORDER BY c.time DESC LIMIT 1) s1 ON true
      LEFT JOIN LATERAL (
            SELECT c.time, c.close FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time > :start_24h_floor AND c.time <= :start_24h
             ORDER BY c.time DESC LIMIT 1) s24 ON true
      LEFT JOIN LATERAL (
            SELECT sum(c.quote_volume) AS value_sum,
                   count(*) AS bar_count,
                   count(*) FILTER (WHERE c.quote_volume IS NULL)
                       AS null_quote_volume
              FROM public.crypto_candles_1m c
             WHERE c.instrument_id = i.id
               AND c.time > :value_start AND c.time <= :anchor) v ON true
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.quote_asset = :quote
     ORDER BY i.venue_symbol
    """
)

_NOTICE_SQL = text(
    """
    SELECT symbol, release_time_utc, source_event_id, first_received_at,
           raw_payload_json ->> 'notice_kind' AS notice_kind
      FROM public.market_events
     WHERE source = 'upbit_notice'
       AND category = 'crypto_exchange_notice'
       AND market = 'crypto'
       AND symbol IS NOT NULL
       AND release_time_utc IS NOT NULL
       AND release_time_utc > :since
       AND release_time_utc <= :now
     ORDER BY release_time_utc, source_event_id
    """
)

#: The newest deposit/withdrawal notice per ticker, whatever its age: a suspension
#: posted before the window with no resume since is still in force.
_DEPOSIT_NOTICE_SQL = text(
    """
    SELECT DISTINCT ON (symbol)
           symbol, release_time_utc, source_event_id, first_received_at,
           raw_payload_json ->> 'notice_kind' AS notice_kind
      FROM public.market_events
     WHERE source = 'upbit_notice'
       AND category = 'crypto_exchange_notice'
       AND market = 'crypto'
       AND symbol IS NOT NULL
       AND release_time_utc IS NOT NULL
       AND release_time_utc <= :now
       AND raw_payload_json ->> 'notice_kind' IN
           ('deposit_withdrawal_suspend', 'deposit_withdrawal_resume')
     ORDER BY symbol, release_time_utc DESC, source_event_id DESC
    """
)

_NOTICE_FEED_SQL = text(
    """
    SELECT max(first_received_at) FROM public.market_events
     WHERE source = 'upbit_notice' AND category = 'crypto_exchange_notice'
       AND market = 'crypto' AND first_received_at <= :now
    """
)

_PREVIOUS_HEADER_SQL = text(
    """
    SELECT max(id) FROM public.upbit_exec_candidate_snapshots
     WHERE observed_at < :now
    """
)

_PREVIOUS_ROWS_SQL = text(
    """
    SELECT market, reasons FROM public.upbit_exec_candidate_rows
     WHERE snapshot_id = :snapshot_id
    """
)


def _pair(row, time_key: str, close_key: str) -> tuple[datetime, Decimal] | None:
    if row[time_key] is None or row[close_key] is None:
        return None
    return row[time_key], Decimal(str(row[close_key]))


async def load_price_inputs(
    session: AsyncSession, *, anchor: datetime
) -> list[PriceInputs]:
    lookbacks = dict(c.LOOKBACKS)
    start_1h = anchor - lookbacks["1h"]
    start_24h = anchor - lookbacks["24h"]
    result = await session.execute(
        _PRICE_SQL,
        {
            "anchor": anchor,
            "end_floor": anchor - c.END_BAR_MAX_AGE,
            "start_1h": start_1h,
            "start_1h_floor": start_1h - c.START_BAR_TOLERANCE,
            "start_24h": start_24h,
            "start_24h_floor": start_24h - c.START_BAR_TOLERANCE,
            "value_start": anchor - c.VALUE_WINDOW,
            "quote": c.QUOTE_CURRENCY,
        },
    )
    rows: list[PriceInputs] = []
    for row in result.mappings():
        rows.append(
            PriceInputs(
                market=str(row["market"]).upper(),
                end_time=row["end_time"],
                end_close=(
                    None if row["end_close"] is None else Decimal(str(row["end_close"]))
                ),
                starts={
                    "1h": _pair(row, "start_1h_time", "start_1h_close"),
                    "24h": _pair(row, "start_24h_time", "start_24h_close"),
                },
                value_sum=(
                    None if row["value_sum"] is None else Decimal(str(row["value_sum"]))
                ),
                bar_count=int(row["bar_count"] or 0),
                null_quote_volume=int(row["null_quote_volume"] or 0),
            )
        )
    return rows


def _notice(row) -> Notice:
    return Notice(
        base=str(row["symbol"]).strip().upper(),
        kind=str(row["notice_kind"] or "other"),
        released_at=row["release_time_utc"],
        source_event_id=str(row["source_event_id"]),
        first_received_at=row["first_received_at"],
    )


async def load_notices(session: AsyncSession, *, now: datetime) -> list[Notice]:
    """Notices in the window, plus each ticker's newest deposit notice of any age."""
    result = await session.execute(
        _NOTICE_SQL, {"since": now - c.NOTICE_WINDOW, "now": now}
    )
    notices = [_notice(row) for row in result.mappings()]
    seen = {n.source_event_id for n in notices}
    deposit = await session.execute(_DEPOSIT_NOTICE_SQL, {"now": now})
    for row in deposit.mappings():
        notice = _notice(row)
        if notice.source_event_id not in seen:
            notices.append(notice)
    if notices:
        await record_collection_reader_hits(
            "market_events:upbit_notice", kind="strategy"
        )
    return notices


async def load_newest_notice_received_at(
    session: AsyncSession, *, now: datetime
) -> datetime | None:
    return (await session.execute(_NOTICE_FEED_SQL, {"now": now})).scalar_one_or_none()


async def load_previous_event_reasons(
    session: AsyncSession, *, now: datetime
) -> dict[str, list[str]] | None:
    """Event reasons per market in the newest stored snapshot.

    ``None`` only when no snapshot was stored before; a stored snapshot with no
    candidate rows is an empty mapping.
    """
    snapshot_id = (
        await session.execute(_PREVIOUS_HEADER_SQL, {"now": now})
    ).scalar_one_or_none()
    if snapshot_id is None:
        return None
    rows = (
        await session.execute(_PREVIOUS_ROWS_SQL, {"snapshot_id": snapshot_id})
    ).all()
    event_reasons = set(c.EVENT_REASONS)
    return {
        str(market): [r for r in (reasons or []) if r in event_reasons]
        for market, reasons in rows
    }
