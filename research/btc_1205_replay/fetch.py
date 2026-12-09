"""Public REST bars for the 2026-12-05 KRW-BTC replay (hk 8591).

Only unauthenticated GETs of Upbit candles and Binance spot klines, through the
``research.crypto_universe.public_http`` allow-list machinery with an endpoint
map of our own (the shared map is left untouched). Nothing here reads a
recording file or a database.

``timestamp`` in an Upbit candle is the exchange's last-trade time inside that
candle. Our fetch time is *not* the first-receipt time of anything: a REST
re-read made days later says only that the exchange still reports this bar.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from research.crypto_universe.public_http import (
    Fetch,
    check_url,
    make_urllib_fetch,
    with_retries,
)

#: Exact paths this module may GET. Everything else is refused before a socket.
ENDPOINTS: dict[str, tuple[str, ...]] = {
    "api.upbit.com": ("/v1/candles/minutes/1", "/v1/candles/minutes/15"),
    "data-api.binance.vision": ("/api/v3/klines",),
}

UPBIT_PAGE = 200
BINANCE_PAGE = 1000
MAX_PAGES = 120


class FetchError(RuntimeError):
    pass


@dataclass(frozen=True)
class Bar:
    """One bar. ``open_utc`` is the bar start; prices are exact decimals."""

    open_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal
    last_tick_stored_ms: (
        int | None
    )  # Upbit ``timestamp`` = when the last tick was stored (documented), not a trade time; None for Binance


def real_fetch() -> Fetch:
    return with_retries(make_urllib_fetch(timeout=30.0, endpoints=ENDPOINTS))


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def upbit_url(market: str, unit: int, to: datetime) -> str:
    q = {"market": market, "count": str(UPBIT_PAGE), "to": _iso_z(to)}
    url = f"https://api.upbit.com/v1/candles/minutes/{unit}?" + urllib.parse.urlencode(
        q
    )
    check_url(url, ENDPOINTS)
    return url


def binance_url(symbol: str, start: datetime, end_exclusive: datetime) -> str:
    q = {
        "symbol": symbol,
        "interval": "1m",
        "startTime": str(int(start.timestamp() * 1000)),
        "endTime": str(int(end_exclusive.timestamp() * 1000) - 1),
        "limit": str(BINANCE_PAGE),
    }
    url = "https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode(q)
    check_url(url, ENDPOINTS)
    return url


def parse_upbit_page(market: str, unit: int, body: bytes) -> list[Bar]:
    try:
        payload = json.loads(body, parse_float=str, parse_int=str)
    except ValueError as exc:
        raise FetchError("upbit response is not JSON") from exc
    if not isinstance(payload, list):
        raise FetchError("upbit candles response is not a list")
    bars = []
    for item in payload:
        if (
            not isinstance(item, dict)
            or item.get("market") != market
            or str(item.get("unit")) != str(unit)
        ):
            raise FetchError(f"malformed upbit candle {item!r}")
        try:
            when = datetime.fromisoformat(item["candle_date_time_utc"]).replace(
                tzinfo=UTC
            )
            ts = int(item["timestamp"])
            bar = Bar(
                open_utc=when,
                open=Decimal(item["opening_price"]),
                high=Decimal(item["high_price"]),
                low=Decimal(item["low_price"]),
                close=Decimal(item["trade_price"]),
                volume=Decimal(item["candle_acc_trade_volume"]),
                quote_volume=Decimal(item["candle_acc_trade_price"]),
                last_tick_stored_ms=ts,
            )
        except (KeyError, ValueError, ArithmeticError, TypeError) as exc:
            raise FetchError(f"malformed upbit candle {item!r}") from exc
        if int(when.timestamp()) % (unit * 60):
            raise FetchError(f"candle {when} is off the {unit}-minute boundary")
        bars.append(bar)
    return bars


def parse_binance_page(body: bytes) -> list[Bar]:
    try:
        payload = json.loads(body, parse_float=str, parse_int=int)
    except ValueError as exc:
        raise FetchError("binance response is not JSON") from exc
    if not isinstance(payload, list):
        raise FetchError("binance klines response is not a list")
    bars = []
    for row in payload:
        if not isinstance(row, list) or len(row) < 8:
            raise FetchError(f"malformed binance kline {row!r}")
        try:
            bars.append(
                Bar(
                    open_utc=datetime.fromtimestamp(row[0] / 1000, tz=UTC),
                    open=Decimal(row[1]),
                    high=Decimal(row[2]),
                    low=Decimal(row[3]),
                    close=Decimal(row[4]),
                    volume=Decimal(row[5]),
                    quote_volume=Decimal(row[7]),
                    last_tick_stored_ms=None,
                )
            )
        except (ValueError, ArithmeticError, TypeError) as exc:
            raise FetchError(f"malformed binance kline {row!r}") from exc
    return bars


def fetch_upbit(
    fetch: Fetch,
    market: str,
    unit: int,
    start: datetime,
    end_exclusive: datetime,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[Bar], list[str]]:
    """Bars with ``start <= open < end_exclusive`` ascending, and page sha256s."""
    found: dict[datetime, Bar] = {}
    hashes: list[str] = []
    to = end_exclusive
    for _ in range(MAX_PAGES):
        sleep(0.15)
        resp = fetch(upbit_url(market, unit, to))
        if resp.status != 200:
            raise FetchError(f"upbit {market} {unit}m: HTTP {resp.status}")
        hashes.append(hashlib.sha256(resp.body).hexdigest())
        page = parse_upbit_page(market, unit, resp.body)
        if not page:
            break
        for bar in page:
            if bar.open_utc >= to:
                raise FetchError("page is not strictly before 'to'")
            if start <= bar.open_utc < end_exclusive:
                found[bar.open_utc] = bar
        earliest = min(b.open_utc for b in page)
        if earliest <= start or len(page) < UPBIT_PAGE:
            break
        to = earliest
    else:
        raise FetchError(f"upbit {market} {unit}m: more than {MAX_PAGES} pages")
    return [found[k] for k in sorted(found)], hashes


def fetch_binance(
    fetch: Fetch,
    symbol: str,
    start: datetime,
    end_exclusive: datetime,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[Bar], list[str]]:
    found: dict[datetime, Bar] = {}
    hashes: list[str] = []
    cursor = start
    for _ in range(MAX_PAGES):
        sleep(0.15)
        resp = fetch(binance_url(symbol, cursor, end_exclusive))
        if resp.status != 200:
            raise FetchError(f"binance {symbol}: HTTP {resp.status}")
        hashes.append(hashlib.sha256(resp.body).hexdigest())
        page = parse_binance_page(resp.body)
        if not page:
            break
        for bar in page:
            if start <= bar.open_utc < end_exclusive:
                found[bar.open_utc] = bar
        last = max(b.open_utc for b in page)
        if len(page) < BINANCE_PAGE or last + timedelta(minutes=1) >= end_exclusive:
            break
        cursor = last + timedelta(minutes=1)
    else:
        raise FetchError(f"binance {symbol}: more than {MAX_PAGES} pages")
    return [found[k] for k in sorted(found)], hashes


def bars_to_json(bars: list[Bar]) -> list[dict]:
    return [
        {
            "open_utc": b.open_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "open": str(b.open),
            "high": str(b.high),
            "low": str(b.low),
            "close": str(b.close),
            "volume": str(b.volume),
            "quote_volume": str(b.quote_volume),
            "last_tick_stored_ms": b.last_tick_stored_ms,
        }
        for b in bars
    ]


def bars_from_json(rows: list[dict]) -> list[Bar]:
    return [
        Bar(
            open_utc=datetime.fromisoformat(r["open_utc"].replace("Z", "+00:00")),
            open=Decimal(r["open"]),
            high=Decimal(r["high"]),
            low=Decimal(r["low"]),
            close=Decimal(r["close"]),
            volume=Decimal(r["volume"]),
            quote_volume=Decimal(r["quote_volume"]),
            last_tick_stored_ms=r.get("last_tick_stored_ms", r.get("last_trade_ms")),
        )
        for r in rows
    ]
