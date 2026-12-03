"""Binance USD-M closed daily klines for candidate scoring (hk 7584).

Unsigned GETs on the Futures Demo data host only, the same surface
``demo_strategy_loop.bars`` reads. This module parses and fetches; it has no
database access, no signing, no account and no order path. Storage lives in
``app.services.candidate_scoring.usdm_daily``.

Demo-host note: the bars come from the Futures Demo host, which Binance
documents as serving the same market data without credentials. That the
demo series equals the production USD-M series is not verified here.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.services.brokers.binance.futures_demo.host_allowlist import (
    assert_futures_demo_host,
)

QUOTE_ASSET = "USDT"
DEMO_BASE_URL = "https://demo-fapi.binance.com"
EXCHANGE_INFO_PATH = "/fapi/v1/exchangeInfo"
TICKER_PATH = "/fapi/v1/ticker/24hr"
KLINES_PATH = "/fapi/v1/klines"
DAY_MS = 86_400_000

__all__ = [
    "UsdmDailyBar",
    "collect_usdm_daily",
    "parse_usdm_daily_klines",
    "select_usdm_symbols",
    "usdm_tradable_symbols",
]


@dataclass(frozen=True, slots=True)
class UsdmDailyBar:
    """One closed USDⓈ-M daily bar. ``open_time`` is the stored bar time."""

    symbol: str
    base_asset: str
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    base_volume: Decimal
    quote_volume: Decimal


def _decimal(value: object) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("bad_kline_number") from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("bad_kline_number")
    return parsed


def usdm_tradable_symbols(payload: object) -> dict[str, str]:
    """USDT-margined perpetuals that are trading, as ``symbol -> baseAsset``."""
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise ValueError("bad_exchange_info")
    tradable: dict[str, str] = {}
    for item in payload["symbols"]:
        if not isinstance(item, dict):
            raise ValueError("bad_exchange_info")
        if (
            item.get("status") == "TRADING"
            and item.get("contractType") == "PERPETUAL"
            and item.get("quoteAsset") == QUOTE_ASSET
            and isinstance(item.get("symbol"), str)
            and isinstance(item.get("baseAsset"), str)
        ):
            tradable[item["symbol"]] = item["baseAsset"]
    return tradable


def select_usdm_symbols(
    tradable: dict[str, str],
    quote_volumes: dict[str, Decimal],
    *,
    max_symbols: int,
) -> list[str]:
    """Largest ``max_symbols`` tradable symbols by 24h quote volume.

    A symbol without a quote-volume figure ranks last, then by name, so the
    choice is deterministic.
    """
    if max_symbols <= 0:
        raise ValueError("max_symbols must be positive")
    ordered = sorted(
        tradable,
        key=lambda symbol: (
            symbol not in quote_volumes,
            -quote_volumes.get(symbol, Decimal(0)),
            symbol,
        ),
    )
    return ordered[:max_symbols]


def parse_usdm_daily_klines(
    symbol: str, base_asset: str, rows: object, now: datetime
) -> tuple[UsdmDailyBar, ...]:
    """Closed daily bars from one ``/fapi/v1/klines`` payload.

    Binance includes the in-progress bar. Only rows whose close time is at or
    before ``now`` are kept. A malformed row raises ``ValueError`` so the
    caller records the symbol as failed instead of storing a short series.
    """
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if not isinstance(rows, list):
        raise ValueError("bad_klines_payload")
    closed: list[UsdmDailyBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 8:
            raise ValueError("bad_kline_row")
        try:
            open_ms = int(row[0])
            close_ms = int(row[6])
        except (TypeError, ValueError) as exc:
            raise ValueError("bad_kline_time") from exc
        if open_ms % DAY_MS != 0 or close_ms < open_ms:
            raise ValueError("unaligned_kline")
        close_time = datetime.fromtimestamp(close_ms / 1000, tz=UTC)
        if close_time > now:
            continue
        closed.append(
            UsdmDailyBar(
                symbol=symbol,
                base_asset=base_asset,
                open_time=datetime.fromtimestamp(open_ms / 1000, tz=UTC),
                close_time=close_time,
                open=_decimal(row[1]),
                high=_decimal(row[2]),
                low=_decimal(row[3]),
                close=_decimal(row[4]),
                base_volume=_decimal(row[5]),
                quote_volume=_decimal(row[7]),
            )
        )
    return tuple(closed)


async def _enforce_demo_host(request: httpx.Request) -> None:
    assert_futures_demo_host(request.url.host)


def _build_demo_client() -> httpx.AsyncClient:
    """Unsigned client pinned to the Futures Demo host, checked per request.

    Built here instead of importing the demo strategy-loop package, which the
    strategy-loop boundary guard reserves for its own entry points.
    """
    assert_futures_demo_host(httpx.URL(DEMO_BASE_URL).host)
    return httpx.AsyncClient(
        base_url=DEMO_BASE_URL,
        timeout=httpx.Timeout(10.0),
        follow_redirects=False,
        event_hooks={"request": [_enforce_demo_host]},
    )


async def _get_json(
    client: httpx.AsyncClient, path: str, params: dict[str, Any]
) -> Any:
    response = await client.get(path, params=params)
    response.raise_for_status()
    return response.json()


async def collect_usdm_daily(
    *,
    max_symbols: int,
    limit: int,
    now: datetime,
    spacing_seconds: float = 0.1,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch closed daily bars for the USDT USD-M perpetuals.

    Returns ``{"bars": {symbol: [UsdmDailyBar]}, "errors": {symbol: class},
    "selected": [...], "discovered": n, "fetch_started_at": datetime}``. A
    symbol that fails is reported in ``errors`` and has no bars; it is never
    silently dropped. ``limit`` is the kline count per symbol (1..100, weight
    1 each).
    """
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1, 100]")
    started = datetime.now(UTC)
    client = _build_demo_client()
    bars: dict[str, list[UsdmDailyBar]] = {}
    errors: dict[str, str] = {}
    selected: list[str] = []
    async with client:
        tradable = usdm_tradable_symbols(
            await _get_json(client, EXCHANGE_INFO_PATH, {})
        )
        if symbols:
            wanted = sorted({symbol.strip().upper() for symbol in symbols if symbol})
            selected = [symbol for symbol in wanted if symbol in tradable]
            for missing in sorted(set(wanted) - set(selected)):
                errors[missing] = "not_tradable_usdt_perpetual"
        else:
            volumes: dict[str, Decimal] = {}
            for item in await _get_json(client, TICKER_PATH, {}):
                if isinstance(item, dict) and item.get("symbol") in tradable:
                    try:
                        volumes[item["symbol"]] = _decimal(item.get("quoteVolume"))
                    except ValueError:
                        continue
            selected = select_usdm_symbols(tradable, volumes, max_symbols=max_symbols)
        for index, symbol in enumerate(selected):
            if index:
                await asyncio.sleep(spacing_seconds)
            try:
                payload = await _get_json(
                    client,
                    KLINES_PATH,
                    {"symbol": symbol, "interval": "1d", "limit": limit},
                )
                bars[symbol] = list(
                    parse_usdm_daily_klines(symbol, tradable[symbol], payload, now)
                )
            except (httpx.HTTPError, ValueError) as exc:
                errors[symbol] = type(exc).__name__
    return {
        "bars": bars,
        "errors": errors,
        "selected": selected,
        "discovered": len(tradable),
        "fetch_started_at": started,
    }
