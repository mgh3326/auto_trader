"""Exact-decimal bar reads from the stored candle tables (SELECT only).

``DailyCandlesRepository.fetch_recent_batch`` converts to ``float``, which would
break the contract's exact-decimal rule, so the retro readers select the stored
``numeric`` columns themselves. The tables are the same ones the repository
reads; this module only reads them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.market_data_receipt import is_first_receipt_batch
from app.services.collection_usage import record_collection_reader_hits
from app.services.retro_v1.market import MarketInfo

_KR_DAILY: Final = """
    SELECT time, symbol, venue AS venue, open, high, low, close, volume, source
    FROM public.kr_candles_1d
    WHERE symbol IN :symbols AND time >= :lo AND time < :hi
    ORDER BY symbol, time, venue
    LIMIT :cap
"""
_US_DAILY: Final = """
    SELECT time, symbol, exchange AS venue, open, high, low, close, volume, source
    FROM public.us_candles_1d
    WHERE symbol IN :symbols AND time >= :lo AND time < :hi
    ORDER BY symbol, time, exchange
    LIMIT :cap
"""
_CRYPTO_DAILY: Final = """
    SELECT c.time, ci.venue_symbol AS symbol, ci.venue AS venue,
           c.open, c.high, c.low, c.close, c.base_volume AS volume, c.source
    FROM public.crypto_candles_1d AS c
    JOIN public.crypto_instruments AS ci ON ci.id = c.instrument_id
    WHERE ci.venue_symbol IN :symbols AND c.time >= :lo AND c.time < :hi
      AND c.is_closed = TRUE
    ORDER BY ci.venue_symbol, c.time, ci.venue
    LIMIT :cap
"""
# kr/us 1m bars come from the hk 6145 research tables (the public serving cache
# has no writer any more). The research tables store the provider (``source``),
# the session label, the per-bar value (KR: NULL unless proven) and the first
# receipt time, so those are selected too. One row per (time, symbol, venue):
# KRX and NTX bars are never merged.
_KR_MINUTE: Final = """
    SELECT b.time AS time, b.symbol, b.venue,
           COALESCE(r.open, b.open) AS open, COALESCE(r.high, b.high) AS high,
           COALESCE(r.low, b.low) AS low, COALESCE(r.close, b.close) AS close,
           COALESCE(r.volume, b.volume) AS volume,
           CASE WHEN r.revised_at IS NULL THEN b.source ELSE 'KIS' END AS source,
           b.session_segment,
           CASE WHEN r.revised_at IS NULL THEN b.value ELSE r.value END AS value,
           b.retrieved_at, b.batch_id, r.revised_at,
           CASE WHEN (b.time AT TIME ZONE 'Asia/Seoul')::time = TIME '15:30'
                THEN r.close END AS krx_official_close
    FROM public.kr_candles_1m_evidence AS b
    LEFT JOIN research.kr_auction_minute_revisions AS r ON (r.time_utc, r.symbol, r.venue) = (b.time, b.symbol, b.venue)
    WHERE b.symbol IN :symbols AND b.time >= :lo AND b.time < :hi
    ORDER BY b.symbol, b.time, b.venue
    LIMIT :cap
"""
_US_MINUTE: Final = """
    SELECT time AS time, symbol, exchange AS venue, open, high, low, close,
           volume, source, session_segment, value, retrieved_at, batch_id
    FROM public.us_candles_1m_evidence
    WHERE symbol IN :symbols AND time >= :lo AND time < :hi
    ORDER BY symbol, time, exchange
    LIMIT :cap
"""
_CRYPTO_MINUTE: Final = """
    SELECT c.time, ci.venue_symbol AS symbol, ci.venue AS venue,
           c.open, c.high, c.low, c.close, c.base_volume AS volume, c.source,
           c.source_event_at
    FROM public.crypto_candles_1m AS c
    JOIN public.crypto_instruments AS ci ON ci.id = c.instrument_id
    WHERE ci.venue_symbol IN :symbols AND c.time >= :lo AND c.time < :hi
      AND c.is_closed = TRUE
    ORDER BY ci.venue_symbol, c.time, ci.venue
    LIMIT :cap
"""

_SQL: Final = {
    ("kr", "1d"): _KR_DAILY,
    ("us", "1d"): _US_DAILY,
    ("crypto", "1d"): _CRYPTO_DAILY,
    ("kr", "1m"): _KR_MINUTE,
    ("us", "1m"): _US_MINUTE,
    ("crypto", "1m"): _CRYPTO_MINUTE,
}
SUPPORTED_TIMEFRAMES: Final = ("1m", "1d")

#: Earliest stored bar of a symbol in the research minute table (any venue).
_EARLIEST_MINUTE: Final = {
    "kr": (
        "SELECT MIN(time) AS earliest FROM public.kr_candles_1m_evidence WHERE symbol = :symbol"
    ),
    "us": (
        "SELECT MIN(time) AS earliest FROM public.us_candles_1m_evidence WHERE symbol = :symbol"
    ),
}


def has_minute_extras(market: MarketInfo, tf: str) -> bool:
    """kr/us 1m bars come from the research tables and carry the extra fields."""
    return tf == "1m" and market.key in _EARLIEST_MINUTE


def has_crypto_receipt(market: MarketInfo, tf: str) -> bool:
    """Crypto 1m bars carry only the page receipt (``source_event_at``, hk 6701)."""
    return tf == "1m" and market.key == "crypto"


@dataclass(frozen=True, slots=True)
class MinuteExtras:
    """Research-table fields of a kr/us 1m bar (absent for daily and crypto)."""

    session_segment: str | None
    value: Decimal | None
    #: ``retrieved_at`` only when the row's batch is a first receipt, else None.
    first_received_at: datetime | None
    revised_at: datetime | None = None
    krx_official_close: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CryptoMinuteReceipt:
    """First receipt of a crypto 1m bar: ``source_event_at``, None when unknown."""

    source_event_at: datetime | None


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    time: datetime
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: Decimal | None
    venue: str | None
    source: str | None
    minute: MinuteExtras | None = None
    crypto_minute: CryptoMinuteReceipt | None = None


def supports(market: MarketInfo, tf: str) -> bool:
    return (market.key, tf) in _SQL


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, float):
        return None if value is None else Decimal(repr(value))
    return value if isinstance(value, Decimal) else Decimal(str(value))


async def load_bars(
    session: AsyncSession,
    market: MarketInfo,
    tf: str,
    symbols: Sequence[str],
    *,
    lo: datetime,
    hi: datetime,
    cap: int,
) -> list[Bar]:
    """Bars in ``[lo, hi)`` for ``symbols``; at most ``cap`` rows (one SELECT)."""
    if not symbols:
        return []
    collection = {
        ("kr", "1m"): "kr_candles_1m",
        ("us", "1m"): "us_candles_1m",
        ("crypto", "1m"): "crypto_candles_1m",
    }.get((market.key, tf))
    if collection:
        await record_collection_reader_hits(collection)
    statement = text(_SQL[(market.key, tf)]).bindparams(
        bindparam("symbols", expanding=True)
    )
    result = await session.execute(
        statement, {"symbols": list(symbols), "lo": lo, "hi": hi, "cap": cap}
    )
    extras = has_minute_extras(market, tf)
    receipt = has_crypto_receipt(market, tf)
    return [
        Bar(
            symbol=str(row["symbol"]),
            time=row["time"],
            open=_decimal(row["open"]),
            high=_decimal(row["high"]),
            low=_decimal(row["low"]),
            close=_decimal(row["close"]),
            volume=_decimal(row["volume"]),
            venue=row["venue"],
            source=row["source"],
            minute=_minute_extras(row) if extras else None,
            crypto_minute=(
                CryptoMinuteReceipt(source_event_at=row.get("source_event_at"))
                if receipt
                else None
            ),
        )
        for row in result.mappings().all()
    ]


def _minute_extras(row: Any) -> MinuteExtras:
    retrieved = row["retrieved_at"]
    first = retrieved if is_first_receipt_batch(row["batch_id"]) else None
    return MinuteExtras(
        session_segment=row["session_segment"],
        value=_decimal(row["value"]),
        first_received_at=first,
        revised_at=row.get("revised_at"),
        krx_official_close=_decimal(row.get("krx_official_close")),
    )


async def earliest_minute_time(
    session: AsyncSession, market: MarketInfo, symbol: str
) -> datetime | None:
    """First stored research 1m bar of ``symbol`` (any venue), or None if none."""
    result = await session.execute(
        text(_EARLIEST_MINUTE[market.key]), {"symbol": symbol}
    )
    row = result.mappings().first()
    return row["earliest"] if row is not None else None
