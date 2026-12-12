"""Public Binance daily klines for planning readers (hk 7464).

Unsigned GETs against the Demo data host only (the same public market-data
surface ``demo_scalping.market_data`` already uses). No signing, credentials,
account or order endpoint is reachable from this module, and it defines no
consumer-specific type: callers convert the rows themselves.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from app.services.brokers.binance.demo_scalping.market_data import (
    assert_demo_data_host,
    build_demo_data_client,
)
from research.crypto_universe.universe import STABLE_BASES, is_leveraged_token

logger = logging.getLogger(__name__)

#: Public klines path on the Demo data host.
KLINES_URL = "https://demo-api.binance.com/api/v3/klines"
EXCHANGE_INFO_URL = "https://demo-api.binance.com/api/v3/exchangeInfo"
TICKER_24H_URL = "https://demo-api.binance.com/api/v3/ticker/24hr"
__all__ = [
    "KLINES_URL",
    "EXCHANGE_INFO_URL",
    "TICKER_24H_URL",
    "BinanceSpotCandidate",
    "DailyKline",
    "fetch_daily_klines",
    "fetch_usdt_spot_candidates",
    "parse_daily_klines",
    "select_usdt_spot_candidates",
]


@dataclass(frozen=True, slots=True)
class BinanceSpotCandidate:
    symbol: str
    quote_volume: Decimal


def select_usdt_spot_candidates(
    ticker_rows: object, exchange_info: object, *, limit: int
) -> tuple[BinanceSpotCandidate, ...]:
    """Select eligible USDT spot pairs by quote volume, with symbol tie-break."""
    if limit < 0:
        raise ValueError("limit must be non-negative")
    if not isinstance(ticker_rows, list) or not isinstance(exchange_info, Mapping):
        raise ValueError("bad_binance_universe_payload")
    raw_symbols = exchange_info.get("symbols")
    if not isinstance(raw_symbols, list):
        raise ValueError("bad_binance_exchange_info")

    eligible: set[str] = set()
    for row in raw_symbols:
        if not isinstance(row, Mapping):
            raise ValueError("bad_binance_exchange_symbol")
        symbol = row.get("symbol")
        base = row.get("baseAsset")
        if not isinstance(symbol, str) or not isinstance(base, str):
            raise ValueError("bad_binance_exchange_symbol")
        if (
            row.get("status") == "TRADING"
            and row.get("quoteAsset") == "USDT"
            and row.get("isSpotTradingAllowed") is not False
            and base not in STABLE_BASES
            and not is_leveraged_token(base)
        ):
            eligible.add(symbol)

    volumes: dict[str, Decimal] = {}
    for row in ticker_rows:
        if not isinstance(row, Mapping):
            raise ValueError("bad_binance_ticker_row")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or symbol not in eligible:
            continue
        try:
            volume = Decimal(str(row.get("quoteVolume")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("bad_binance_quote_volume") from exc
        if not volume.is_finite() or volume < 0:
            raise ValueError("bad_binance_quote_volume")
        volumes[symbol] = max(volume, volumes.get(symbol, Decimal(0)))

    ranked = sorted(volumes.items(), key=lambda item: (-item[1], item[0]))
    return tuple(
        BinanceSpotCandidate(symbol, volume) for symbol, volume in ranked[:limit]
    )


@dataclass(frozen=True, slots=True)
class SpotGrid:
    tick: Decimal
    min_price: Decimal
    step: Decimal
    min_qty: Decimal


async def fetch_spot_grids(symbols: Sequence[str]) -> dict[str, SpotGrid]:
    """Read unsigned demo filters, omitting symbols without usable grids."""
    if not symbols:
        return {}
    assert_demo_data_host("demo-api.binance.com")
    async with build_demo_data_client() as client:
        response = await client.get(EXCHANGE_INFO_URL)
        response.raise_for_status()
        rows = response.json()["symbols"]
    if not isinstance(rows, list):
        raise ValueError("bad_binance_exchange_info")
    wanted = set(symbols)
    grids: dict[str, SpotGrid] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            continue
        if row["symbol"] not in wanted:
            continue
        try:
            filters = {item["filterType"]: item for item in row["filters"]}
            price = filters["PRICE_FILTER"]
            lot = filters["LOT_SIZE"]
            grid = SpotGrid(
                Decimal(price["tickSize"]),
                Decimal(price["minPrice"]),
                Decimal(lot["stepSize"]),
                Decimal(lot["minQty"]),
            )
        except (KeyError, InvalidOperation, TypeError, ValueError):
            continue
        if (
            all(
                value.is_finite() and value >= 0
                for value in (grid.tick, grid.min_price, grid.step, grid.min_qty)
            )
            and grid.step > 0
        ):
            grids[row["symbol"]] = grid
    return grids


async def fetch_usdt_spot_candidates(
    limit: int,
) -> tuple[BinanceSpotCandidate, ...]:
    """Read public exchange metadata and 24-hour tickers from Demo only."""
    client = build_demo_data_client()
    assert_demo_data_host("demo-api.binance.com")
    try:
        exchange_response = await client.get(EXCHANGE_INFO_URL)
        exchange_response.raise_for_status()
        ticker_response = await client.get(TICKER_24H_URL)
        ticker_response.raise_for_status()
        return select_usdt_spot_candidates(
            ticker_response.json(), exchange_response.json(), limit=limit
        )
    finally:
        await client.aclose()


@dataclass(frozen=True, slots=True)
class DailyKline:
    """One daily kline. ``close_time`` is when the bar is complete."""

    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def parse_daily_klines(rows: object, now: datetime) -> tuple[DailyKline, ...]:
    """Closed daily klines from a ``/api/v3/klines`` payload.

    Binance returns the in-progress daily bar too; only rows whose close time
    is at or before ``now`` are kept. A malformed row raises ``ValueError`` —
    the caller treats it as a failed read rather than a short series.
    """
    if not isinstance(rows, list):
        raise ValueError("bad_klines_payload")
    closed: list[DailyKline] = []
    for row in rows:
        open_ms, close_ms = int(row[0]), int(row[6])
        close_time = datetime.fromtimestamp(close_ms / 1000, tz=UTC)
        if close_time > now:
            continue
        closed.append(
            DailyKline(
                open_time=datetime.fromtimestamp(open_ms / 1000, tz=UTC),
                close_time=close_time,
                open=Decimal(str(row[1])),
                high=Decimal(str(row[2])),
                low=Decimal(str(row[3])),
                close=Decimal(str(row[4])),
                volume=Decimal(str(row[5])),
            )
        )
    return tuple(closed)


async def fetch_daily_klines(
    symbols: list[str], *, limit: int = 120
) -> tuple[dict[str, tuple[DailyKline, ...]], datetime, dict[str, str]]:
    """Fetch closed daily klines per symbol from the public Demo host.

    Returns ``(klines, observed_at, errors)``. A symbol that fails is reported
    in ``errors`` with its exception class and has no bars — it is never
    silently dropped.
    """
    client = build_demo_data_client()
    assert_demo_data_host("demo-api.binance.com")
    klines: dict[str, tuple[DailyKline, ...]] = {}
    errors: dict[str, str] = {}
    try:
        for symbol in symbols:
            try:
                response = await client.get(
                    KLINES_URL,
                    params={"symbol": symbol, "interval": "1d", "limit": limit},
                )
                response.raise_for_status()
                klines[symbol] = parse_daily_klines(response.json(), datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - per-symbol isolation
                errors[symbol] = type(exc).__name__
                logger.warning(
                    "binance public daily klines failed for %s: %s",
                    symbol,
                    type(exc).__name__,
                )
    finally:
        await client.aclose()
    return klines, datetime.now(UTC), errors
