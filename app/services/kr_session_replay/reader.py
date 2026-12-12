"""SELECT-only loader for the KR session replay (hk 7589).

Every function takes a connection whose caller has opened a READ ONLY
transaction; nothing here writes, locks or calls a broker.

Order books are not in the database: since 2026-12-01 the fillwire KIS book
tape records NXT books (``H0NXASP0``) to files, read by ``book_tape`` when the
CLI is given ``--book-tape-dir``. ``research.kr_auction_observations``
(hk 7543) holds expected executions of the auction windows, not a tradable
book. Without the tape directory ``nxt_quote_tape`` returns ``status='none'``
(every fill ``undeterminable``) and records what was checked.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.services.collection_usage import record_collection_reader_hits
from app.services.kr_decision_close import (
    AUCTION_AVAILABLE,
    DecisionClose,
    decision_close,
)
from app.services.kr_session_replay.model import (
    DailyBar,
    DailyRevision,
    MinuteBar,
    OfficialClose,
    QuoteTape,
)
from app.services.kr_session_replay.segments import KST, at_kst
from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
)

#: Daily rows read per symbol before each is resolved to its value at the
#: decision (``evaluator.DAILY_HISTORY_LIMIT`` is applied afterwards).
DAILY_BAR_LIMIT = 120

_MINUTES_SQL = """
    SELECT b.time AS time_utc, b.symbol, b.venue, b.session_segment, b.source,
           b.open, b.high, b.low, b.close, b.volume, b.retrieved_at, b.batch_id,
           r.open AS r_open, r.high AS r_high, r.low AS r_low, r.close AS r_close,
           r.volume AS r_volume, r.revised_at
      FROM public.kr_candles_1m_evidence AS b
      LEFT JOIN research.kr_auction_minute_revisions AS r
           ON (r.time_utc, r.symbol, r.venue) = (b.time, b.symbol, b.venue)
     WHERE b.symbol IN :symbols AND b.time >= :lo AND b.time < :hi
"""
_MINUTE_ORDER = " ORDER BY b.symbol, b.time, b.venue"
_MINUTES = text(_MINUTES_SQL + _MINUTE_ORDER).bindparams(
    bindparam("symbols", expanding=True)
)
_DECISION_MINUTES = text(
    _MINUTES_SQL + " AND b.venue = 'KRX' AND b.retrieved_at <= :cutoff" + _MINUTE_ORDER
).bindparams(bindparam("symbols", expanding=True))

_DAILY = text(
    """
    SELECT symbol, time, open, high, low, close, volume, ingested_at,
           first_received_at
      FROM (
        SELECT symbol, time, open, high, low, close, volume, ingested_at,
               first_received_at,
               row_number() OVER (PARTITION BY symbol ORDER BY time DESC, source) AS rn
          FROM public.kr_candles_1d
         WHERE venue = 'KRX' AND symbol IN :symbols AND time < :ceiling
      ) recent
     WHERE rn <= :limit
     ORDER BY symbol, time
    """
).bindparams(bindparam("symbols", expanding=True))

_REVISIONS_TABLE = text(
    "SELECT to_regclass('public.kr_candles_1d_revisions') IS NOT NULL AS present"
)
#: The first logged revision of each bar written after the decision (hk 7095).
_NEXT_REVISION = text(
    """
    SELECT DISTINCT ON (symbol, time)
           symbol, time, prev_open, prev_high, prev_low, prev_close, prev_volume,
           prev_ingested_at, observed_at
      FROM public.kr_candles_1d_revisions
     WHERE venue = 'KRX' AND symbol IN :symbols AND time < :ceiling
       AND observed_at > :cutoff
     ORDER BY symbol, time, observed_at, id
    """
).bindparams(bindparam("symbols", expanding=True))

_OFFICIAL = text(
    """
    SELECT symbol, open_price, high_price, low_price, close_price, volume,
           trade_value, first_received_at
      FROM public.krx_official_daily
     WHERE session_date = :day AND symbol IN :symbols
    """
).bindparams(bindparam("symbols", expanding=True))

_UNIVERSE = text(
    """
    SELECT symbol, nxt_eligible FROM public.kr_symbol_universe
     WHERE symbol IN :symbols
    """
).bindparams(bindparam("symbols", expanding=True))

_AUCTION_TABLE = text(
    "SELECT to_regclass('research.kr_auction_observations') IS NOT NULL AS present"
)
_AUCTION_NXT = text(
    """
    SELECT symbol, phase, count(*) AS n
      FROM research.kr_auction_observations
     WHERE session_date = :day AND venue = 'NXT' AND symbol IN :symbols
     GROUP BY symbol, phase
    """
).bindparams(bindparam("symbols", expanding=True))


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


async def minute_bars(
    conn: AsyncConnection | AsyncSession,
    symbols: Sequence[str],
    day: date,
    *,
    cutoff: datetime | None = None,
) -> dict[str, list[MinuteBar]]:
    rows = (
        await conn.execute(
            _MINUTES if cutoff is None else _DECISION_MINUTES,
            {
                "symbols": list(symbols),
                "lo": at_kst(day, time(8) if cutoff is None else time(9)),
                "hi": at_kst(day, time(20) if cutoff is None else AUCTION_AVAILABLE),
                "cutoff": cutoff,
            },
        )
    ).mappings()
    out: dict[str, list[MinuteBar]] = {symbol: [] for symbol in symbols}
    for row in rows:
        out.setdefault(row["symbol"], []).append(
            MinuteBar(
                start=row["time_utc"],
                venue=row["venue"],
                segment=row["session_segment"],
                open=Decimal(str(row["open"])),
                high=Decimal(str(row["high"])),
                low=Decimal(str(row["low"])),
                close=Decimal(str(row["close"])),
                volume=Decimal(str(row["volume"])),
                retrieved_at=row["retrieved_at"],
                source=row["source"],
                batch_id=row["batch_id"],
                revised_open=_dec(row["r_open"]),
                revised_high=_dec(row["r_high"]),
                revised_low=_dec(row["r_low"]),
                revised_close=_dec(row["r_close"]),
                revised_volume=_dec(row["r_volume"]),
                revised_at=row["revised_at"],
            )
        )
    return out


async def daily_bars(
    conn: AsyncConnection,
    symbols: Sequence[str],
    day: date,
    decision_at: datetime,
) -> dict[str, list[DailyBar]]:
    # KR daily ``time`` is UTC midnight of the session date; today is excluded.
    ceiling = datetime.combine(day, time(0), tzinfo=UTC)
    rows = (
        await conn.execute(
            _DAILY,
            {"symbols": list(symbols), "ceiling": ceiling, "limit": DAILY_BAR_LIMIT},
        )
    ).mappings()
    revisions: dict[tuple[str, datetime], DailyRevision] = {}
    if (await conn.execute(_REVISIONS_TABLE)).scalar_one():
        revision_rows = (
            await conn.execute(
                _NEXT_REVISION,
                {"symbols": list(symbols), "ceiling": ceiling, "cutoff": decision_at},
            )
        ).mappings()
        for row in revision_rows:
            revisions[(row["symbol"], row["time"])] = DailyRevision(
                prev_open=Decimal(str(row["prev_open"])),
                prev_high=Decimal(str(row["prev_high"])),
                prev_low=Decimal(str(row["prev_low"])),
                prev_close=Decimal(str(row["prev_close"])),
                prev_volume=Decimal(str(row["prev_volume"])),
                prev_ingested_at=row["prev_ingested_at"],
                observed_at=row["observed_at"],
            )
    out: dict[str, list[DailyBar]] = {symbol: [] for symbol in symbols}
    for row in rows:
        out.setdefault(row["symbol"], []).append(
            DailyBar(
                time=row["time"],
                open=Decimal(str(row["open"])),
                high=Decimal(str(row["high"])),
                low=Decimal(str(row["low"])),
                close=Decimal(str(row["close"])),
                volume=_dec(row["volume"]),
                ingested_at=row["ingested_at"],
                first_received_at=row["first_received_at"],
                next_revision=revisions.get((row["symbol"], row["time"])),
            )
        )
    return out


async def official_closes(
    conn: AsyncConnection | AsyncSession, symbols: Sequence[str], day: date
) -> dict[str, OfficialClose]:
    rows = (
        await conn.execute(_OFFICIAL, {"symbols": list(symbols), "day": day})
    ).mappings()
    return {
        row["symbol"]: OfficialClose(
            close=_dec(row["close_price"]),
            first_received_at=row["first_received_at"],
            open=_dec(row["open_price"]),
            high=_dec(row["high_price"]),
            low=_dec(row["low_price"]),
            volume=_dec(row["volume"]),
            turnover=_dec(row["trade_value"]),
        )
        for row in rows
    }


async def decision_closes(
    db: AsyncSession, symbols: Sequence[str], cutoff: datetime
) -> dict[str, DecisionClose]:
    """Read the latest completed regular session, including before publication."""
    local = cutoff.astimezone(KST)
    day = local.date()
    if local.time() < AUCTION_AVAILABLE or not is_trading_session("kr", day):
        day = previous_trading_session("kr", day)
    if not symbols or day is None:
        return {}

    official = await official_closes(db, symbols, day)
    result = {}
    pending = []
    for symbol in symbols:
        close, _ = decision_close((), day, cutoff, official.get(symbol))
        if close is None:
            pending.append(symbol)
        else:
            result[symbol] = close
    if pending:
        minutes = await minute_bars(db, pending, day, cutoff=cutoff)
        for symbol in pending:
            close, _ = decision_close(minutes[symbol], day, cutoff)
            if close is not None:
                result[symbol] = close
    return result


async def nxt_eligibility(
    conn: AsyncConnection, symbols: Sequence[str]
) -> dict[str, bool | None]:
    rows = (await conn.execute(_UNIVERSE, {"symbols": list(symbols)})).mappings()
    found = {row["symbol"]: row["nxt_eligible"] for row in rows}
    return {symbol: found.get(symbol) for symbol in symbols}


async def nxt_quote_tape(
    conn: AsyncConnection, symbols: Sequence[str], day: date
) -> dict[str, QuoteTape]:
    """No tape read: what the database holds instead (none of it is a book)."""
    present = (await conn.execute(_AUCTION_TABLE)).scalar_one()
    counts: dict[str, dict[str, int]] = {symbol: {} for symbol in symbols}
    if present:
        await record_collection_reader_hits("kr_auction_observations")
        rows = (
            await conn.execute(_AUCTION_NXT, {"symbols": list(symbols), "day": day})
        ).mappings()
        for row in rows:
            counts.setdefault(row["symbol"], {})[row["phase"]] = int(row["n"])
    return {
        symbol: QuoteTape(
            status="none",
            reason="book_tape_not_read",
            evidence={
                "kis_book_tape": (
                    "NXT books (H0NXASP0) are recorded to files since 2026-12-01; "
                    "pass --book-tape-dir to read them"
                ),
                "kr_auction_observations": (
                    "table_absent"
                    if not present
                    else {
                        "nxt_rows_by_phase": counts.get(symbol, {}),
                        "usable_as_book": False,
                        "why": "expected executions of the auction windows only",
                    }
                ),
            },
        )
        for symbol in symbols
    }


__all__ = [
    "DAILY_BAR_LIMIT",
    "daily_bars",
    "minute_bars",
    "nxt_eligibility",
    "nxt_quote_tape",
    "official_closes",
]
