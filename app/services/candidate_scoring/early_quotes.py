"""Read the Toss quote stream without joining a consumer group."""

from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market
from app.services.quotes_consumer.stream import parse_quote_entry
from app.services.quotes_consumer.types import DroppedEntry

_MAX_AGE = timedelta(seconds=30)

_UPBIT_BOOKS = text("""
    SELECT DISTINCT ON (b.market) b.market, b.best_bid, b.best_ask, b.book_received_at,
           CAST(b.payload #>> '{book,exchange_time}' AS timestamptz) AS event_at
    FROM public.upbit_exec_candidate_rows b
    JOIN public.upbit_exec_candidate_snapshots s ON s.id = b.snapshot_id
    WHERE b.market IN :symbols AND b.book_received_at BETWEEN :floor AND :cutoff
      AND NOT ('stale_book' = ANY(b.reasons))
      AND CAST(b.payload #>> '{book,exchange_time}' AS timestamptz)
          BETWEEN :floor AND :cutoff
      AND s.observed_at <= :cutoff AND s.created_at <= :cutoff
    ORDER BY b.market, b.book_received_at DESC, b.snapshot_id DESC
""").bindparams(bindparam("symbols", expanding=True))


def prices_at(entries: list, market: str, cutoff: datetime) -> dict[str, dict]:
    prices: dict[str, dict] = {}
    expected_session = {"kr": "krx_regular", "us": "us_regular"}.get(market)
    for entry_id, fields in entries:
        tick = parse_quote_entry(entry_id, fields)
        if isinstance(tick, DroppedEntry) or tick.session != expected_session:
            continue
        try:
            milliseconds = int(entry_id.split("-", 1)[0])
            seconds, remainder = divmod(milliseconds, 1_000)
            received = datetime.fromtimestamp(seconds, UTC) + timedelta(
                milliseconds=remainder
            )
        except (ValueError, OverflowError, OSError):
            continue
        # Fillwire uses auto-generated XADD IDs. The stream server's receipt
        # clock and the frame clock independently constrain admissibility.
        if not cutoff - _MAX_AGE <= tick.ts <= received <= cutoff:
            continue
        book = prices.setdefault(tick.symbol, {})
        values = (
            {"last_trade": tick.price}
            if tick.kind == "trade"
            else {
                "bid": tick.bid1 if tick.bid_qty and tick.bid_qty > 0 else None,
                "ask": tick.ask1 if tick.ask_qty and tick.ask_qty > 0 else None,
            }
        )
        for name, value in values.items():
            book.setdefault(
                name,
                {
                    "value": str(value) if value is not None else None,
                    "source": "quotes:toss:redis_xadd",
                    "source_received_at": received.isoformat(),
                    "event_at": tick.ts.isoformat(),
                    "stream_id": entry_id,
                    "reason": "side_unavailable" if value is None else None,
                },
            )
    return prices


async def load_prices(
    db: AsyncSession, market: Market, symbols: Collection[str], cutoff: datetime
) -> tuple[dict[str, dict], str]:
    if market == "upbit":
        rows = (
            await db.execute(
                _UPBIT_BOOKS,
                {
                    "symbols": sorted(symbols),
                    "floor": cutoff - _MAX_AGE,
                    "cutoff": cutoff,
                },
            )
        ).mappings()
        books = {}
        for row in rows:
            books[row["market"]] = {
                side: {
                    "value": str(value) if value is not None and value > 0 else None,
                    "source": "upbit_exec_candidate_rows",
                    "source_received_at": row["book_received_at"].isoformat(),
                    "event_at": row["event_at"].isoformat(),
                    "reason": None
                    if value is not None and value > 0
                    else "side_unavailable",
                }
                for side, value in (("bid", row["best_bid"]), ("ask", row["best_ask"]))
            }
        return books, "no_recent_stored_book"
    if market not in ("kr", "us"):
        return {}, "quote_source_unavailable"
    from app.core.config import settings

    floor = int((cutoff - _MAX_AGE).timestamp() * 1000)
    ceiling = int(cutoff.timestamp() * 1000)
    try:
        async with Redis.from_url(
            settings.get_redis_url(),
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=2,
        ) as redis:
            entries = await redis.xrevrange(
                "quotes:toss", max=str(ceiling), min=str(floor)
            )
    except RedisError:
        return {}, "quote_source_unavailable"
    prices = prices_at(entries, market, cutoff)
    return {
        symbol: prices[symbol] for symbol in symbols if symbol in prices
    }, "no_recent_session_tick"
