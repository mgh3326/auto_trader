"""What AT could see at the session handover, from stored facts only (hk 8362).

Read-only. Every query is a SELECT inside one ``REPEATABLE READ READ ONLY``
transaction (``retro_v1.envelope.read_snapshot``); the only other input is the
fillwire KIS book tape, read as files. Nothing is written, no broker or order
module is imported (``tests/scripts/test_session_handover_check.py`` pins the
import closure and the SQL text).

    DATABASE_URL=postgresql+asyncpg://reader@host/db \\
      uv run python -m scripts.session_handover_check --date 2026-12-04 \\
        [--book-tape-dir DIR] [--out PREFIX]

Sections, each row carrying the observed time, our receipt time, the receipt
lag and whether an order would have been routable:

1. ``nxt_pre`` — for the P2 NXT symbols, the prior KRX official close
   (``public.krx_official_daily``) against the first NXT quote of the day from
   the KIS book tape and the first stored NTX 1-minute bar; gap in bp. A
   missing observation is ``not_observed``, never a zero gap.
2. ``us_day_market`` — the previous US after-hours last stored bar against the
   first day-market bar (venue TOSS_INTEGRATED or KIS_DAY, session US_DAY).
3. ``crypto_transmission`` — QQQ, NVDA, MSTR, COIN over the US day-market and
   pre-market windows against KRW-BTC (Upbit) and BTCUSDT (Binance spot) over
   the same clock window, with a same-window correlation of 5-minute returns.
   Observation only, not a signal.

Routability is a proxy from stored facts: NXT needs ``nxt_eligible`` (current
value, not the value at the time) and a first observation inside the NXT
pre-market window; a US day-market bar needs an active ``us_symbol_universe``
row. ``None`` means the stored facts do not prove it either way.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.timezone import today_kst
from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.kr_session_replay.model import Quote, QuoteTape
from app.services.kr_session_replay.segments import KST, at_kst
from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
)
from app.services.retro_v1.envelope import read_snapshot

#: The P2 NXT symbol list (hk 7466). Copied, not imported: importing
#: ``app.services.kis_live_p2_runner`` would pull the KIS order surface into
#: this read-only script. ``test_session_handover_check`` pins the equality.
P2_NXT_SYMBOLS: tuple[str, ...] = (
    "005930",
    "000270",
    "000660",
    "005380",
    "012450",
    "035420",
    "042700",
    "068270",
    "105560",
    "373220",
)
US_SYMBOLS: tuple[str, ...] = ("QQQ", "NVDA", "MSTR", "COIN")
#: (crypto venue, venue_symbol). Both legs are spot instruments.
CRYPTO_LEGS: tuple[tuple[str, str], ...] = (
    ("upbit", "KRW-BTC"),
    ("binance", "BTCUSDT"),
)
DAY_MARKET_VENUES: tuple[str, ...] = ("TOSS_INTEGRATED", "KIS_DAY")
US_EXCHANGE_VENUES: tuple[str, ...] = ("NASD", "NYSE", "AMEX")
NTX_VENUE = "NTX"
NXT_PRE_START = time(8, 0)
NXT_PRE_END = time(8, 50)
BAR = timedelta(minutes=1)
BUCKET = timedelta(minutes=5)
#: A crypto leg must start and end within this of the US window edges.
EDGE_TOLERANCE = timedelta(minutes=5)
#: Fewest aligned 5-minute return pairs for a correlation to be reported.
MIN_PAIRS = 3
#: Sum of squared deviations below this is treated as a constant series.
NO_VARIANCE = 1e-15
BP = Decimal(10000)
PRICE_QUANTUM = Decimal("0.000001")
BP_QUANTUM = Decimal("0.01")

NOT_OBSERVED = "not_observed"
OBSERVED = "observed"

QUERIES: dict[str, str] = {
    "krx_prior_close": """
        SELECT symbol, close_price, first_received_at
          FROM public.krx_official_daily
         WHERE session_date = :day AND symbol IN :symbols
    """,
    "kr_universe": """
        SELECT symbol, nxt_eligible FROM public.kr_symbol_universe
         WHERE symbol IN :symbols
    """,
    "ntx_bars": """
        SELECT DISTINCT ON (symbol) symbol, time AS time_utc, open, close, retrieved_at
          FROM public.kr_candles_1m_evidence
         WHERE venue = 'NTX' AND symbol IN :symbols
           AND time >= :lo AND time < :hi
         ORDER BY symbol, time_utc
    """,
    "us_bars": """
        SELECT symbol, time AS time_utc, exchange AS venue, session_segment, session_date,
               open, close, retrieved_at
          FROM public.us_candles_1m_evidence
         WHERE symbol IN :symbols AND session_date IN (:prev, :day)
         ORDER BY symbol, time, exchange
    """,
    "us_universe": """
        SELECT symbol, bool_or(is_active) AS active
          FROM public.us_symbol_universe
         WHERE symbol IN :symbols
         GROUP BY symbol
    """,
    "crypto_bars": """
        SELECT ci.venue, ci.venue_symbol, c.time, c.open, c.close
          FROM public.crypto_candles_1m AS c
          JOIN public.crypto_instruments AS ci ON ci.id = c.instrument_id
         WHERE ci.product = 'spot' AND ci.venue_symbol IN :symbols
           AND c.is_closed = TRUE AND c.time >= :lo AND c.time < :hi
         ORDER BY ci.venue_symbol, c.time
    """,
}


class HandoverInputError(ValueError):
    """A closed input problem (bad date, missing book tape directory)."""


@dataclass(frozen=True, slots=True)
class Bar:
    """One stored 1-minute bar. ``time`` is the bar start (UTC)."""

    time: datetime
    venue: str
    open: Decimal
    close: Decimal
    retrieved_at: datetime | None = None
    segment: str | None = None
    session_date: date | None = None


@dataclass(frozen=True, slots=True)
class TapeObservation:
    """The first NXT quote of the day from the book tape."""

    observed_at: datetime | None
    received_at: datetime
    price: Decimal | None
    reason: str | None


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------
def gap_bp(reference: Decimal | None, price: Decimal | None) -> Decimal | None:
    """Gap of ``price`` over ``reference`` in basis points; None when unknown."""
    if reference is None or price is None or reference <= 0:
        return None
    return ((price - reference) / reference * BP).quantize(BP_QUANTUM)


def window_return(bars: Sequence[Bar]) -> Decimal | None:
    """Last close over first open of a time-sorted window, minus one."""
    if not bars or bars[0].open <= 0:
        return None
    return (bars[-1].close / bars[0].open - 1).quantize(PRICE_QUANTUM)


def lag_seconds(received: datetime | None, moment: datetime | None) -> int | None:
    """Whole seconds from ``moment`` (observed) to our ``received`` clock."""
    if received is None or moment is None:
        return None
    return round((received - moment).total_seconds())


def bar_end(bar: Bar) -> datetime:
    return bar.time + BAR


def dedupe_by_minute(bars: Iterable[Bar], preference: Sequence[str]) -> list[Bar]:
    """One bar per minute: the venue earlier in ``preference`` wins a tie."""
    rank = {venue: index for index, venue in enumerate(preference)}
    best: dict[datetime, Bar] = {}
    for bar in bars:
        current = best.get(bar.time)
        if current is None or rank.get(bar.venue, len(rank)) < rank.get(
            current.venue, len(rank)
        ):
            best[bar.time] = bar
    return [best[moment] for moment in sorted(best)]


def covers_window(bars: Sequence[Bar], start: datetime, end: datetime) -> bool:
    """True when the bars start near ``start`` and end near ``end``."""
    if not bars:
        return False
    return (
        bars[0].time - start <= EDGE_TOLERANCE
        and end - bar_end(bars[-1]) <= EDGE_TOLERANCE
    )


def _bucket_start(moment: datetime) -> datetime:
    return moment.replace(
        minute=moment.minute - moment.minute % 5, second=0, microsecond=0
    )


def bucket_closes(bars: Sequence[Bar]) -> dict[datetime, Decimal]:
    """Last close of each 5-minute bucket, from time-sorted bars."""
    out: dict[datetime, Decimal] = {}
    for bar in sorted(bars, key=lambda item: item.time):
        out[_bucket_start(bar.time)] = bar.close
    return out


def aligned_return_pairs(
    us_bars: Sequence[Bar], crypto_bars: Sequence[Bar]
) -> list[tuple[float, float]]:
    """(US, crypto) 5-minute returns on buckets both series hold, consecutive.

    A bucket counts only when it and the bucket before it are present in both
    series, so a gap on either side drops the pair rather than shifting it.
    """
    us, crypto = bucket_closes(us_bars), bucket_closes(crypto_bars)
    pairs: list[tuple[float, float]] = []
    for moment in sorted(us):
        before = moment - BUCKET
        if moment not in crypto or before not in us or before not in crypto:
            continue
        if min(us[before], crypto[before], us[moment], crypto[moment]) <= 0:
            continue
        pairs.append(
            (
                float(us[moment] / us[before] - 1),
                float(crypto[moment] / crypto[before] - 1),
            )
        )
    return pairs


def pearson(pairs: Sequence[tuple[float, float]]) -> float | None:
    """Plain Pearson correlation; None below ``MIN_PAIRS`` or with no variance."""
    count = len(pairs)
    if count < MIN_PAIRS:
        return None
    xs = [pair[0] for pair in pairs]
    ys = [pair[1] for pair in pairs]
    mean_x = sum(xs) / count
    mean_y = sum(ys) / count
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    # Float noise can leave a tiny positive variance on a constant series; a
    # threshold, not an exact zero, marks "no variance" (returns are ~1e-3).
    if var_x <= NO_VARIANCE or var_y <= NO_VARIANCE:
        return None
    return round(cov / math.sqrt(var_x * var_y), 4)


def tape_observation(quotes: Sequence[Quote], day: date) -> TapeObservation | None:
    """The earliest recorded quote of ``day``, with its exchange clock."""
    if not quotes:
        return None
    first = min(quotes, key=lambda quote: quote.received_at)
    observed = _provider_clock(first.provider_time, day)
    if not first.bids or not first.asks:
        return TapeObservation(observed, first.received_at, None, "one_sided_book")
    price = (first.bids[0].price + first.asks[0].price) / 2
    return TapeObservation(observed, first.received_at, price, None)


def _provider_clock(text_value: str | None, day: date) -> datetime | None:
    if not text_value or len(text_value) != 6 or not text_value.isdigit():
        return None
    try:
        clock = time(int(text_value[:2]), int(text_value[2:4]), int(text_value[4:]))
    except ValueError:
        return None
    return datetime.combine(day, clock, tzinfo=KST).astimezone(UTC)


def nxt_routable(
    eligible: bool | None, first_observed: datetime | None
) -> tuple[bool | None, str]:
    if eligible is None:
        return None, "eligibility_unknown"
    if not eligible:
        return False, "not_nxt_eligible"
    if first_observed is None:
        return None, NOT_OBSERVED
    local = first_observed.astimezone(KST).time()
    if NXT_PRE_START <= local < NXT_PRE_END:
        return True, "nxt_pre_window_eligible"
    return False, "outside_nxt_pre_window"


def day_market_routable(
    active: bool | None, bar: Bar | None
) -> tuple[bool | None, str]:
    if bar is None:
        return None, NOT_OBSERVED
    if active is None:
        return None, "universe_unknown"
    if not active:
        return False, "not_active"
    return True, "day_market_bar_stored_and_active"


# ---------------------------------------------------------------------------
# section builders (pure)
# ---------------------------------------------------------------------------
def _part(
    *,
    observed_at: datetime | None,
    receipt_at: datetime | None,
    price: Decimal | None,
    reference: Decimal | None,
    missing_reason: str | None,
    lag: int | None,
) -> dict[str, Any]:
    gap = gap_bp(reference, price)
    if gap is None:
        status = NOT_OBSERVED
        reason = missing_reason or (
            "reference_missing" if reference is None else "price_missing"
        )
    else:
        status, reason = OBSERVED, None
    return {
        "status": status,
        "reason": reason,
        "observed_at": observed_at,
        "receipt_at": receipt_at,
        "receipt_lag_seconds": lag,
        "price": price,
        "gap_bp": gap,
    }


def nxt_row(
    symbol: str,
    *,
    prior_close: Decimal | None,
    prior_received: datetime | None,
    tape: TapeObservation | None,
    tape_missing_reason: str | None,
    ntx: Bar | None,
    eligible: bool | None,
) -> dict[str, Any]:
    tape_part = _part(
        observed_at=tape.observed_at if tape else None,
        receipt_at=tape.received_at if tape else None,
        price=tape.price if tape else None,
        reference=prior_close,
        missing_reason=tape_missing_reason
        if tape is None
        else (tape.reason if tape.price is None else None),
        lag=lag_seconds(tape.received_at, tape.observed_at) if tape else None,
    )
    ntx_part = _part(
        observed_at=ntx.time if ntx else None,
        receipt_at=ntx.retrieved_at if ntx else None,
        price=ntx.open if ntx else None,
        reference=prior_close,
        missing_reason=None if ntx else "no_ntx_bar",
        lag=lag_seconds(ntx.retrieved_at, bar_end(ntx)) if ntx else None,
    )
    moments = [m for m in (tape_part["observed_at"], ntx_part["observed_at"]) if m]
    routable, why = nxt_routable(eligible, min(moments) if moments else None)
    return {
        "symbol": symbol,
        "prior_krx_close": prior_close,
        "prior_krx_close_received_at": prior_received,
        "book_tape": tape_part,
        "ntx_bar": ntx_part,
        "routable": routable,
        "routable_reason": why,
    }


def us_handover_row(
    symbol: str,
    *,
    prev_post_last: Bar | None,
    day_first: Bar | None,
    active: bool | None,
) -> dict[str, Any]:
    reference = prev_post_last.close if prev_post_last else None
    # The after-hours side is the reference itself: it has no gap of its own.
    after = {
        "status": OBSERVED if prev_post_last else NOT_OBSERVED,
        "reason": None if prev_post_last else "no_after_hours_bar",
        "observed_at": prev_post_last.time if prev_post_last else None,
        "receipt_at": prev_post_last.retrieved_at if prev_post_last else None,
        "receipt_lag_seconds": lag_seconds(
            prev_post_last.retrieved_at, bar_end(prev_post_last)
        )
        if prev_post_last
        else None,
        "price": reference,
        "gap_bp": None,
    }
    day = _part(
        observed_at=day_first.time if day_first else None,
        receipt_at=day_first.retrieved_at if day_first else None,
        price=day_first.open if day_first else None,
        reference=reference,
        missing_reason=None if day_first else "no_day_market_bar",
        lag=lag_seconds(day_first.retrieved_at, bar_end(day_first))
        if day_first
        else None,
    )
    routable, why = day_market_routable(active, day_first)
    return {
        "symbol": symbol,
        "prior_after_hours": after,
        "day_market": day,
        "routable": routable,
        "routable_reason": why,
    }


def _leg_stats(
    us_bars: Sequence[Bar],
    crypto_bars: Sequence[Bar],
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    inside = [bar for bar in crypto_bars if start <= bar.time < end]
    if not inside:
        return {
            "return": None,
            "reason": "crypto_leg_absent",
            "n_pairs": 0,
            "correlation": None,
        }
    complete = covers_window(inside, start, end)
    pairs = aligned_return_pairs(us_bars, inside)
    return {
        "return": window_return(inside) if complete else None,
        "reason": None if complete else "crypto_window_incomplete",
        "n_pairs": len(pairs),
        "correlation": pearson(pairs),
    }


def transmission_row(
    symbol: str,
    session: str,
    us_bars: Sequence[Bar],
    crypto: Mapping[str, Sequence[Bar]],
    active: bool | None,
) -> dict[str, Any]:
    ordered = sorted(us_bars, key=lambda bar: bar.time)
    if not ordered:
        return {
            "symbol": symbol,
            "session": session,
            "status": NOT_OBSERVED,
            "reason": "no_us_bars",
            "us_return": None,
            "legs": {},
        }
    start, end = ordered[0].time, bar_end(ordered[-1])
    legs = {
        venue_symbol: _leg_stats(ordered, crypto.get(venue_symbol, ()), start, end)
        for _, venue_symbol in CRYPTO_LEGS
    }
    last = ordered[-1]
    routable: bool | None
    if active is None:
        routable, why = None, "universe_unknown"
    elif active:
        routable, why = True, "active_in_universe"
    else:
        routable, why = False, "not_active"
    return {
        "symbol": symbol,
        "session": session,
        "status": OBSERVED,
        "reason": None,
        "window_start": start,
        "window_end": end,
        "us_return": window_return(ordered),
        "observed_at": last.time,
        "receipt_at": last.retrieved_at,
        "receipt_lag_seconds": lag_seconds(last.retrieved_at, bar_end(last)),
        "routable": routable,
        "routable_reason": why,
        "legs": legs,
    }


# ---------------------------------------------------------------------------
# DB loading (SELECT only)
# ---------------------------------------------------------------------------
def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


async def _fetch(db: AsyncSession, name: str, symbols: Sequence[str], **params: Any):
    statement = text(QUERIES[name]).bindparams(bindparam("symbols", expanding=True))
    result = await db.execute(statement, {"symbols": list(symbols), **params})
    return [dict(row) for row in result.mappings()]


def _bar(row: Mapping[str, Any]) -> Bar:
    """A ``time_utc`` row of ``public.kr_candles_1m`` / ``us_candles_1m``."""
    return Bar(
        time=row["time_utc"],
        venue=row["venue"],
        open=_dec(row["open"]),
        close=_dec(row["close"]),
        retrieved_at=row.get("retrieved_at"),
        segment=row.get("session_segment"),
        session_date=row.get("session_date"),
    )


async def collect(
    db: AsyncSession, day: date, *, book_tape_dir: Path | None
) -> dict[str, Any]:
    prior_kr = previous_trading_session("kr", day)
    prior_us = previous_trading_session("us", day)
    if prior_kr is None or prior_us is None:
        raise HandoverInputError("session_calendar_unknown")

    lo, hi = at_kst(day, time(0)), at_kst(day + timedelta(days=1), time(0))
    symbols = P2_NXT_SYMBOLS

    krx = {
        row["symbol"]: row
        for row in await _fetch(db, "krx_prior_close", symbols, day=prior_kr)
    }
    kr_universe = {
        row["symbol"]: row["nxt_eligible"]
        for row in await _fetch(db, "kr_universe", symbols)
    }
    ntx = {
        row["symbol"]: _bar({**row, "venue": NTX_VENUE})
        for row in await _fetch(db, "ntx_bars", symbols, lo=lo, hi=hi)
    }
    if book_tape_dir is None:
        tapes: dict[str, QuoteTape] = {}
        tape_reason = "no_book_tape_dir"
    else:
        tapes = read_book_tape(book_tape_dir, day, symbols)
        tape_reason = None

    nxt_rows = []
    for symbol in symbols:
        tape = tapes.get(symbol)
        observation = None
        missing = tape_reason
        if tape is not None:
            if tape.status == "available":
                observation = tape_observation(tape.quotes, day)
                missing = None if observation else "no_quote_on_day"
            else:
                missing = tape.reason or "no_book_tape_file"
        krx_row = krx.get(symbol)
        nxt_rows.append(
            nxt_row(
                symbol,
                prior_close=_dec(krx_row["close_price"]) if krx_row else None,
                prior_received=krx_row["first_received_at"] if krx_row else None,
                tape=observation,
                tape_missing_reason=missing,
                ntx=ntx.get(symbol),
                eligible=kr_universe.get(symbol),
            )
        )

    us_symbols = US_SYMBOLS
    us_raw = await _fetch(db, "us_bars", us_symbols, prev=prior_us, day=day)
    us_active = {
        row["symbol"]: row["active"]
        for row in await _fetch(db, "us_universe", us_symbols)
    }
    us_by_symbol: dict[str, list[dict[str, Any]]] = {s: [] for s in us_symbols}
    for row in us_raw:
        us_by_symbol[row["symbol"]].append(row)

    def windows(symbol: str) -> dict[str, list[Bar]]:
        rows = us_by_symbol[symbol]
        return {
            "post_prior": dedupe_by_minute(
                (
                    _bar(r)
                    for r in rows
                    if r["session_segment"] == "US_POST"
                    and r["session_date"] == prior_us
                ),
                US_EXCHANGE_VENUES,
            ),
            "day": dedupe_by_minute(
                (
                    _bar(r)
                    for r in rows
                    if r["session_segment"] == "US_DAY" and r["session_date"] == day
                ),
                DAY_MARKET_VENUES,
            ),
            "pre": dedupe_by_minute(
                (
                    _bar(r)
                    for r in rows
                    if r["session_segment"] == "US_PRE" and r["session_date"] == day
                ),
                US_EXCHANGE_VENUES,
            ),
        }

    us_windows = {symbol: windows(symbol) for symbol in us_symbols}
    us_rows = [
        us_handover_row(
            symbol,
            prev_post_last=us_windows[symbol]["post_prior"][-1]
            if us_windows[symbol]["post_prior"]
            else None,
            day_first=us_windows[symbol]["day"][0]
            if us_windows[symbol]["day"]
            else None,
            active=us_active.get(symbol),
        )
        for symbol in us_symbols
    ]

    crypto_raw = await _fetch(
        db,
        "crypto_bars",
        [venue_symbol for _, venue_symbol in CRYPTO_LEGS],
        lo=lo,
        hi=hi,
    )
    crypto: dict[str, list[Bar]] = {venue_symbol: [] for _, venue_symbol in CRYPTO_LEGS}
    for row in crypto_raw:
        crypto[row["venue_symbol"]].append(
            Bar(
                time=row["time"],
                venue=row["venue"],
                open=_dec(row["open"]),
                close=_dec(row["close"]),
            )
        )

    transmission = []
    for symbol in us_symbols:
        active = us_active.get(symbol)
        transmission.append(
            transmission_row(
                symbol, "us_day_market", us_windows[symbol]["day"], crypto, active
            )
        )
        transmission.append(
            transmission_row(
                symbol, "us_pre_market", us_windows[symbol]["pre"], crypto, active
            )
        )

    return {
        "date": day.isoformat(),
        "prior_kr_session": prior_kr.isoformat(),
        "prior_us_session": prior_us.isoformat(),
        "kr_session_open": is_trading_session("kr", day),
        "us_session_open": is_trading_session("us", day),
        "book_tape_dir": str(book_tape_dir) if book_tape_dir else None,
        "sections": {
            "nxt_pre": {
                "title": "NXT pre-market vs prior KRX official close",
                "rows": nxt_rows,
            },
            "us_day_market": {
                "title": "US day market vs previous US after-hours",
                "rows": us_rows,
            },
            "crypto_transmission": {
                "title": "QQQ NVDA MSTR COIN vs KRW-BTC and BTCUSDT, same clock window",
                "rows": transmission,
                "observation_only": True,
            },
        },
        "notes": [
            "Observation only: no signal, no order, no write.",
            "Routability is a proxy from stored facts; nxt_eligible is the current value.",
            "A missing observation is not_observed; no gap or return is filled with zero.",
        ],
    }


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------
def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, datetime):
        return value.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    return str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend("| " + " | ".join(_cell(v) for v in row) + " |" for row in rows)
    return lines


def render_markdown(result: Mapping[str, Any]) -> str:
    out = [f"# Session handover check {result['date']}", ""]
    out.append(
        f"prior KR session {result['prior_kr_session']}, prior US session "
        f"{result['prior_us_session']}, book tape {result['book_tape_dir'] or 'not read'}"
    )
    out.append("")
    nxt = result["sections"]["nxt_pre"]
    out.append(f"## 1. {nxt['title']}")
    out += _table(
        [
            "symbol",
            "prior KRX close",
            "tape status",
            "tape observed",
            "tape received",
            "tape lag s",
            "tape gap bp",
            "NTX status",
            "NTX observed",
            "NTX received",
            "NTX lag s",
            "NTX gap bp",
            "routable",
            "reason",
        ],
        [
            [
                r["symbol"],
                r["prior_krx_close"],
                r["book_tape"]["status"],
                r["book_tape"]["observed_at"],
                r["book_tape"]["receipt_at"],
                r["book_tape"]["receipt_lag_seconds"],
                r["book_tape"]["gap_bp"],
                r["ntx_bar"]["status"],
                r["ntx_bar"]["observed_at"],
                r["ntx_bar"]["receipt_at"],
                r["ntx_bar"]["receipt_lag_seconds"],
                r["ntx_bar"]["gap_bp"],
                r["routable"],
                r["routable_reason"],
            ]
            for r in nxt["rows"]
        ],
    )
    out.append("")
    us = result["sections"]["us_day_market"]
    out.append(f"## 2. {us['title']}")
    out += _table(
        [
            "symbol",
            "prior after-hours close",
            "day observed",
            "day received",
            "day lag s",
            "gap bp",
            "day status",
            "routable",
            "reason",
        ],
        [
            [
                r["symbol"],
                r["prior_after_hours"]["price"],
                r["day_market"]["observed_at"],
                r["day_market"]["receipt_at"],
                r["day_market"]["receipt_lag_seconds"],
                r["day_market"]["gap_bp"],
                r["day_market"]["status"],
                r["routable"],
                r["routable_reason"],
            ]
            for r in us["rows"]
        ],
    )
    out.append("")
    crypto = result["sections"]["crypto_transmission"]
    out.append(f"## 3. {crypto['title']} (observation, not a signal)")
    rows = []
    for r in crypto["rows"]:
        legs = r.get("legs", {})
        upbit = legs.get("KRW-BTC", {})
        binance = legs.get("BTCUSDT", {})
        rows.append(
            [
                r["symbol"],
                r["session"],
                r.get("us_return"),
                upbit.get("return"),
                upbit.get("correlation"),
                upbit.get("n_pairs"),
                binance.get("return"),
                binance.get("correlation"),
                binance.get("n_pairs"),
                r.get("observed_at"),
                r.get("receipt_lag_seconds"),
                r.get("reason"),
            ]
        )
    out += _table(
        [
            "symbol",
            "window",
            "US return",
            "KRW-BTC return",
            "KRW-BTC corr",
            "KRW-BTC pairs",
            "BTCUSDT return",
            "BTCUSDT corr",
            "BTCUSDT pairs",
            "US last observed",
            "US lag s",
            "reason",
        ],
        rows,
    )
    out.append("")
    out += [f"- {note}" for note in result["notes"]]
    return "\n".join(out) + "\n"


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


def render_json(result: Mapping[str, Any]) -> str:
    return json.dumps(_jsonable(result), ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--book-tape-dir", type=Path, default=None)
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="write PREFIX.md and PREFIX.json (both must be new); default prints markdown",
    )
    parser.add_argument("--database-url-env", default="DATABASE_URL")
    return parser.parse_args(argv)


async def run(day: date, book_tape_dir: Path | None, url: str) -> dict[str, Any]:
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as db, read_snapshot(db):
            return await collect(db, day, book_tape_dir=book_tape_dir)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    day = args.date or today_kst()
    if args.out is not None:
        targets = [Path(f"{args.out}.md"), Path(f"{args.out}.json")]
        if any(path.exists() for path in targets):
            print("refused: output exists", file=sys.stderr)
            return 2
    url = os.environ.get(args.database_url_env)
    if not url:
        print(f"refused: {args.database_url_env} is not set", file=sys.stderr)
        return 2
    try:
        result = asyncio.run(run(day, args.book_tape_dir, url))
    except HandoverInputError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    markdown, payload = render_markdown(result), render_json(result)
    if args.out is None:
        print(markdown)
    else:
        for path, body in zip(targets, (markdown, payload), strict=True):
            with path.open("x", encoding="utf-8") as handle:
                handle.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
