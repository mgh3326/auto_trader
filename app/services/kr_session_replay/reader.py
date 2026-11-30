"""SELECT-only loader for the KR session replay (hk 7589).

Every function takes a connection whose caller has opened a READ ONLY
transaction; nothing here writes, locks or calls a broker.

Stored order books: the replay looked for an NXT book it could fill against.
The fillwire KIS book tape (``[kis_book_tape]``) records ``H0STASP0`` only and
accepts KRX venues only (NXT excluded), and ``research.kr_auction_observations``
(hk 7543) holds expected executions of the auction windows, not a tradable
book. So an NXT after-market fill has no stored quote: ``nxt_quote_tape``
returns ``status='none'`` and records what was checked.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.kr_session_replay.model import (
    DailyBar,
    DailyRevision,
    MinuteBar,
    OfficialClose,
    QuoteTape,
)
from app.services.kr_session_replay.segments import at_kst

#: Daily rows read per symbol before each is resolved to its value at the
#: decision (``evaluator.DAILY_HISTORY_LIMIT`` is applied afterwards).
DAILY_BAR_LIMIT = 120

_MINUTES = text(
    """
    SELECT b.time_utc, b.symbol, b.venue, b.session_segment, b.source,
           b.open, b.high, b.low, b.close, b.volume, b.retrieved_at, b.batch_id,
           r.open AS r_open, r.high AS r_high, r.low AS r_low, r.close AS r_close,
           r.volume AS r_volume, r.revised_at
      FROM research.kr_candles_1m AS b
      LEFT JOIN research.kr_auction_minute_revisions AS r
           USING (time_utc, symbol, venue)
     WHERE b.symbol IN :symbols AND b.time_utc >= :lo AND b.time_utc < :hi
     ORDER BY b.symbol, b.time_utc, b.venue
    """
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
    SELECT symbol, close_price, first_received_at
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
    conn: AsyncConnection, symbols: Sequence[str], day: date
) -> dict[str, list[MinuteBar]]:
    rows = (
        await conn.execute(
            _MINUTES,
            {
                "symbols": list(symbols),
                "lo": at_kst(day, time(8, 0)),
                "hi": at_kst(day, time(20, 0)),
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
    conn: AsyncConnection, symbols: Sequence[str], day: date
) -> dict[str, OfficialClose]:
    rows = (
        await conn.execute(_OFFICIAL, {"symbols": list(symbols), "day": day})
    ).mappings()
    return {
        row["symbol"]: OfficialClose(
            close=_dec(row["close_price"]), first_received_at=row["first_received_at"]
        )
        for row in rows
    }


async def nxt_eligibility(
    conn: AsyncConnection, symbols: Sequence[str]
) -> dict[str, bool | None]:
    rows = (await conn.execute(_UNIVERSE, {"symbols": list(symbols)})).mappings()
    found = {row["symbol"]: row["nxt_eligible"] for row in rows}
    return {symbol: found.get(symbol) for symbol in symbols}


async def nxt_quote_tape(
    conn: AsyncConnection, symbols: Sequence[str], day: date
) -> dict[str, QuoteTape]:
    """What stored NXT quote exists per symbol (none is fillable today)."""
    present = (await conn.execute(_AUCTION_TABLE)).scalar_one()
    counts: dict[str, dict[str, int]] = {symbol: {} for symbol in symbols}
    if present:
        rows = (
            await conn.execute(_AUCTION_NXT, {"symbols": list(symbols), "day": day})
        ).mappings()
        for row in rows:
            counts.setdefault(row["symbol"], {})[row["phase"]] = int(row["n"])
    return {
        symbol: QuoteTape(
            status="none",
            reason="no_stored_nxt_book",
            evidence={
                "kis_book_tape": "records H0STASP0 for KRX venues only (NXT excluded)",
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
