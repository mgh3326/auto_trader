"""hk 8577 — stored prices, touch bars and account cash for the board (SELECT only).

No broker call and no quote fetch: research and daily candle tables and the
account value snapshots only. Each read runs in a savepoint so one failed read
does not poison the board's READ ONLY snapshot; a failed read is *unknown*
(logged), never "no touch" and never zero cash.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.market_events.session_calendar import regular_session_bounds
from app.services.order_drafts.cash import SERIES_PREFIX, CashSnapshot
from app.services.order_drafts.status import (
    ET,
    KST,
    ONE_MINUTE,
    PriceEvidence,
    TouchBar,
)

logger = logging.getLogger(__name__)

#: Far enough back to tell a stale price from no price at all.
_LOOKBACK: Final = timedelta(days=14)

#: Draft session -> (table, venue filter, stored ``session_segment``).
_KR_MINUTES: Final = "public.kr_candles_1m"
_US_MINUTES: Final = "public.us_candles_1m"
_LISTING: Final = "b.exchange IN ('NASD', 'NYSE', 'AMEX')"
_SESSIONS: Final[dict[str, tuple[str, str, str]]] = {
    "krx_regular": (_KR_MINUTES, "b.venue = 'KRX'", "KRX_REGULAR"),
    "nxt_pre": (_KR_MINUTES, "b.venue = 'NTX'", "NXT_PRE"),
    "nxt_after": (_KR_MINUTES, "b.venue = 'NTX'", "NXT_POST"),
    "us_pre": (_US_MINUTES, _LISTING, "US_PRE"),
    "us_regular": (_US_MINUTES, _LISTING, "US_REGULAR"),
    "us_post": (_US_MINUTES, _LISTING, "US_POST"),
    # The day market has no listing venue; the segment label names it.
    "us_day": (_US_MINUTES, "TRUE", "US_DAY"),
}
#: A backfilled or promoted row's ``retrieved_at`` is not a first receipt.
_FIRST_RECEIPT: Final = (
    "b.batch_id NOT ILIKE '%backfill%' AND b.batch_id NOT ILIKE 'promote-%'"
)

_UPBIT_FROM: Final = """
      FROM public.crypto_candles_1m AS c
      JOIN public.crypto_instruments AS i ON i.id = c.instrument_id
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = :symbol
       AND c.is_closed AND c.base_volume > 0
"""
_UPBIT_PRICE: Final = f"""
    SELECT c.time AS bar_start, c.close, i.venue,
           GREATEST(c.ingested_at, COALESCE(c.source_event_at, c.ingested_at))
               AS received_at
    {_UPBIT_FROM}
       AND c.time >= :since AND c.time <= :last
     ORDER BY c.time DESC
     LIMIT 1
"""

_KR_DAILY: Final = text("""
    SELECT time, close, COALESCE(first_received_at, ingested_at) AS received_at,
           ingested_at
      FROM public.kr_candles_1d
     WHERE venue = 'KRX' AND symbol = :symbol
       AND time >= :since AND time < :ceiling
     ORDER BY time DESC
     LIMIT 10
""")
_US_DAILY: Final = text("""
    SELECT time, close, COALESCE(first_received_at, ingested_at) AS received_at,
           ingested_at
      FROM public.us_candles_1d
     WHERE symbol = :symbol AND time >= :since AND time < :ceiling
     ORDER BY time DESC, exchange
     LIMIT 10
""")

_CASH: Final = text("""
    SELECT account, observed_at, cash, reasons
      FROM review.account_value_snapshots
     WHERE market = 'account' AND account LIKE :series
     ORDER BY observed_at DESC, id DESC
     LIMIT 1
""")


def _revised(table: str, column: str) -> tuple[str, str]:
    """KRX single-price bars have an append-only correction beside the original."""
    if table != _KR_MINUTES:
        return f"b.{column}", ""
    return (
        f"COALESCE(r.{column}, b.{column})",
        " LEFT JOIN research.kr_auction_minute_revisions AS r"
        " ON r.time_utc = b.time AND r.symbol = b.symbol AND r.venue = b.venue",
    )


def price_statement(session: str) -> str:
    table, venue, _ = _SESSIONS[session]
    venue_column = "venue" if table == _KR_MINUTES else "exchange"
    close, join = _revised(table, "close")
    return f"""
    SELECT b.time AS bar_start, {close} AS close, b.{venue_column} AS venue,
           b.retrieved_at AS received_at
      FROM {table}_evidence AS b{join}
     WHERE b.symbol = :symbol AND {venue} AND b.session_segment = :segment
       AND b.time >= :since AND b.time <= :last
       AND b.volume > 0 AND {_FIRST_RECEIPT}
     ORDER BY b.time DESC, b.{venue_column}
     LIMIT 1
    """


def touch_statement(session: str, side: str) -> str:
    """The first stored bar in ``[start, last]`` that reached the limit."""
    column, compare = ("low", "<=") if side == "buy" else ("high", ">=")
    if session == "crypto_24h":
        return f"""
        SELECT c.time AS bar_start, c.low, c.high
        {_UPBIT_FROM}
           AND c.time >= :start AND c.time <= :last AND c.{column} {compare} :level
         ORDER BY c.time
         LIMIT 1
        """
    table, venue, _ = _SESSIONS[session]
    low, join = _revised(table, "low")
    high, _unused = _revised(table, "high")
    reached = low if side == "buy" else high
    return f"""
    SELECT b.time AS bar_start, {low} AS low, {high} AS high
      FROM {table}_evidence AS b{join}
     WHERE b.symbol = :symbol AND {venue} AND b.session_segment = :segment
       AND b.time >= :start AND b.time <= :last
       AND b.volume > 0 AND {reached} {compare} :level
     ORDER BY b.time
     LIMIT 1
    """


def coverage_statement(session: str) -> str:
    """Every stored minute of ``[start, last]``, with no price condition."""
    if session == "crypto_24h":
        return f"""
        SELECT c.time AS bar_start
        {_UPBIT_FROM}
           AND c.time >= :start AND c.time <= :last
        """
    table, venue, _ = _SESSIONS[session]
    return f"""
    SELECT DISTINCT b.time AS bar_start
      FROM {table}_evidence AS b
     WHERE b.symbol = :symbol AND {venue} AND b.session_segment = :segment
       AND b.time >= :start AND b.time <= :last
       AND {_FIRST_RECEIPT}
    """


async def _rows(
    db: AsyncSession, statement: Any, params: Mapping[str, Any]
) -> list[Any] | None:
    """Rows, or ``None`` when the read failed."""
    try:
        async with db.begin_nested():
            return list((await db.execute(statement, params)).mappings().all())
    except Exception as exc:  # noqa: BLE001 - unknown, never a false answer
        logger.warning("order draft board read failed: %s", type(exc).__name__)
        return None


async def read_intraday(
    db: AsyncSession, *, session: str, symbol: str, now: datetime
) -> PriceEvidence | None:
    """The newest closed 1m bar of the draft's session."""
    params: dict[str, Any] = {
        "symbol": symbol,
        "since": now - _LOOKBACK,
        "last": now - ONE_MINUTE,
    }
    if session == "crypto_24h":
        table, statement = "public.crypto_candles_1m", _UPBIT_PRICE
    elif session in _SESSIONS:
        table = _SESSIONS[session][0]
        statement = price_statement(session)
        params["segment"] = _SESSIONS[session][2]
    else:
        return None
    rows = await _rows(db, text(statement), params)
    if not rows:
        return None
    row = rows[0]
    return PriceEvidence(
        price=row["close"],
        observed_at=row["bar_start"] + ONE_MINUTE,
        received_at=row["received_at"],
        source=f"{table}:{row['venue']}",
    )


async def read_daily(
    db: AsyncSession, *, session: str, symbol: str, now: datetime
) -> PriceEvidence | None:
    """The latest settled daily close.

    KR: a bar of an earlier KST day (hk 7647). US: a bar whose regular session
    has closed and whose stored value was written at or after that close.
    Rows of one date that disagree prove no close.
    """
    if session in ("krx_regular", "nxt_pre", "nxt_after"):
        market, zone, statement = "kr", KST, _KR_DAILY
        ceiling = datetime.combine(
            now.astimezone(KST).date(), datetime.min.time(), tzinfo=KST
        )
        table = "public.kr_candles_1d"
    elif session in ("us_pre", "us_regular", "us_post", "us_day"):
        market, zone, statement = "us", UTC, _US_DAILY
        ceiling = datetime.combine(
            now.astimezone(ET).date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=UTC,
        )
        table = "public.us_candles_1d"
    else:
        return None
    rows = await _rows(
        db,
        statement,
        {"symbol": symbol, "since": now - _LOOKBACK, "ceiling": ceiling},
    )
    by_day: dict[Any, list[Any]] = {}
    for row in rows or ():
        by_day.setdefault(row["time"].astimezone(zone).date(), []).append(row)
    for day in sorted(by_day, reverse=True):
        bounds = regular_session_bounds(market, day)
        if bounds is None:
            continue
        closed = bounds[1].astimezone(UTC)
        settled = [
            row
            for row in by_day[day]
            if market == "kr" or (closed <= now and row["ingested_at"] >= closed)
        ]
        if not settled:
            continue
        if len({Decimal(row["close"]) for row in settled}) != 1:
            return None
        return PriceEvidence(
            price=settled[0]["close"],
            observed_at=closed,
            received_at=settled[0]["received_at"],
            source=table,
            session_date=day,
        )
    return None


async def read_touch_bars(
    db: AsyncSession,
    *,
    session: str,
    symbol: str,
    side: str,
    limit_price: Decimal,
    start: datetime,
    end: datetime,
) -> list[TouchBar] | None:
    """Candidate bars for :func:`status.first_touch`; ``None`` = unknown."""
    params: dict[str, Any] = {
        "symbol": symbol,
        "start": start,
        "last": end - ONE_MINUTE,
        "level": limit_price,
    }
    if session != "crypto_24h":
        if session not in _SESSIONS:
            return None
        params["segment"] = _SESSIONS[session][2]
    rows = await _rows(db, text(touch_statement(session, side)), params)
    if rows is None:
        return None
    return [TouchBar(row["bar_start"], row["low"], row["high"]) for row in rows]


async def read_stored_minutes(
    db: AsyncSession,
    *,
    session: str,
    symbol: str,
    start: datetime,
    end: datetime,
) -> set[datetime] | None:
    """Minute starts for :func:`status.touch_coverage_reason`; ``None`` = unknown."""
    params: dict[str, Any] = {
        "symbol": symbol,
        "start": start,
        "last": end - ONE_MINUTE,
    }
    if session != "crypto_24h":
        if session not in _SESSIONS:
            return None
        params["segment"] = _SESSIONS[session][2]
    rows = await _rows(db, text(coverage_statement(session)), params)
    if rows is None:
        return None
    return {row["bar_start"] for row in rows}


async def read_cash_snapshot(
    db: AsyncSession, account_mode: str
) -> CashSnapshot | None:
    """The newest stored account-wide row of the mode's series, if it has one."""
    prefix = SERIES_PREFIX.get(account_mode)
    if prefix is None:
        return None
    rows = await _rows(db, _CASH, {"series": f"{prefix}%"})
    if not rows:
        return None
    row = rows[0]
    return CashSnapshot(
        account=row["account"],
        observed_at=row["observed_at"],
        cash=row["cash"],
        reasons=row["reasons"],
    )
