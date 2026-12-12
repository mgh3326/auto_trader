"""Eligible Binance Spot Demo USDT pairs ranked by 24-hour quote volume."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from app.services.brokers.binance.demo_scalping.market_data import (
    assert_demo_data_host,
    build_demo_data_client,
)
from research.crypto_universe.universe import STABLE_BASES, is_leveraged_token

EXCHANGE_INFO_URL = "https://demo-api.binance.com/api/v3/exchangeInfo"
TICKER_24H_URL = "https://demo-api.binance.com/api/v3/ticker/24hr"


@dataclass(frozen=True, slots=True)
class BinanceSpotCandidate:
    symbol: str
    quote_volume: Decimal


def select_usdt_spot_candidates(
    ticker_rows: object, exchange_info: object, *, limit: int
) -> tuple[BinanceSpotCandidate, ...]:
    """Select eligible USDT spot symbols, ranked by 24-hour quote volume.

    Ties are ordered by symbol, making the selected prefix deterministic.
    Exchange metadata is the authority for quote asset and trading status.
    """
    if limit < 0:
        raise ValueError("limit must be non-negative")
    if not isinstance(ticker_rows, list) or not isinstance(exchange_info, Mapping):
        raise ValueError("bad_binance_universe_payload")
    raw_symbols = exchange_info.get("symbols")
    if not isinstance(raw_symbols, list):
        raise ValueError("bad_binance_exchange_info")

    eligible: dict[str, str] = {}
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
            and base not in STABLE_BASES
            and not is_leveraged_token(base)
        ):
            eligible[symbol] = base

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
    return tuple(BinanceSpotCandidate(symbol, volume) for symbol, volume in ranked[:limit])


async def fetch_usdt_spot_candidates(limit: int) -> tuple[BinanceSpotCandidate, ...]:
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


__all__ = [
    "BinanceSpotCandidate",
    "EXCHANGE_INFO_URL",
    "TICKER_24H_URL",
    "fetch_usdt_spot_candidates",
    "select_usdt_spot_candidates",
]
