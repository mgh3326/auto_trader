"""Page public Upbit/Binance candles into hashed raw files outside git.

Upbit makes no candle for a minute without trades; nothing here fills a gap.
Numbers are kept exactly as the provider sent them (JSON text, no float round
trip): rows are re-serialised with ``parse_float=str``.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .public_http import Fetch

UPBIT = "https://api.upbit.com/v1"
BINANCE = "https://fapi.binance.com"
PAGE = 200
UPBIT_UNITS = {"1m": "minutes/1", "15m": "minutes/15", "1d": "days"}
UNIT_SECONDS = {"1m": 60, "15m": 900, "1d": 86400}


class FetchError(RuntimeError):
    pass


def _loads(body: bytes) -> Any:
    return json.loads(body, parse_float=str)


def _get(fetch: Fetch, url: str, pause: float, sleep: Callable[[float], None]) -> Any:
    sleep(pause)
    resp = fetch(url)
    if resp.status != 200:
        raise FetchError(f"HTTP {resp.status} for {url}")
    return _loads(resp.body), hashlib.sha256(resp.body).hexdigest()


def fetch_upbit_candles(
    fetch: Fetch,
    market: str,
    unit: str,
    start: datetime,
    end: datetime,
    *,
    pause: float = 0.12,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Candles with start <= candle_date_time_utc < end, ascending, plus page hashes."""
    rows: dict[str, dict[str, Any]] = {}
    hashes: list[str] = []
    cursor = end
    while True:
        qs = urllib.parse.urlencode(
            {
                "market": market,
                "count": PAGE,
                "to": cursor.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        page, digest = _get(
            fetch, f"{UPBIT}/candles/{UPBIT_UNITS[unit]}?{qs}", pause, sleep
        )
        hashes.append(digest)
        if not page:
            break
        for row in page:
            rows[row["candle_date_time_utc"]] = row
        oldest = datetime.fromisoformat(page[-1]["candle_date_time_utc"]).replace(
            tzinfo=UTC
        )
        if oldest <= start or len(page) < PAGE:
            break
        cursor = oldest
    lo, hi = start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")
    return [rows[k] for k in sorted(rows) if lo <= k < hi], hashes


def fetch_binance_klines(
    fetch: Fetch,
    symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    pause: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[list[Any]], list[str]]:
    rows: list[list[Any]] = []
    hashes: list[str] = []
    cursor = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while cursor < end_ms:
        qs = urllib.parse.urlencode(
            {
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "endTime": end_ms - 1,
                "limit": 1500,
            }
        )
        page, digest = _get(fetch, f"{BINANCE}/fapi/v1/klines?{qs}", pause, sleep)
        hashes.append(digest)
        if not page:
            break
        rows.extend(page)
        cursor = int(page[-1][0]) + 1
        if len(page) < 1500:
            break
    return rows, hashes


def fetch_binance_funding(
    fetch: Fetch,
    symbol: str,
    start: datetime,
    end: datetime,
    *,
    pause: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    hashes: list[str] = []
    cursor = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while cursor < end_ms:
        qs = urllib.parse.urlencode(
            {
                "symbol": symbol,
                "startTime": cursor,
                "endTime": end_ms - 1,
                "limit": 1000,
            }
        )
        page, digest = _get(fetch, f"{BINANCE}/fapi/v1/fundingRate?{qs}", pause, sleep)
        hashes.append(digest)
        if not page:
            break
        rows.extend(page)
        cursor = int(page[-1]["fundingTime"]) + 1
        if len(page) < 1000:
            break
    return rows, hashes


def fetch_binance_open_interest(
    fetch: Fetch,
    symbol: str,
    period: str,
    start: datetime,
    end: datetime,
    *,
    pause: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], list[str]]:
    """openInterestHist keeps only the latest ~30 days; rows come back ascending."""
    rows: list[dict[str, Any]] = []
    hashes: list[str] = []
    cursor = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    while cursor < end_ms:
        qs = urllib.parse.urlencode(
            {
                "symbol": symbol,
                "period": period,
                "startTime": cursor,
                "endTime": end_ms - 1,
                "limit": 500,
            }
        )
        page, digest = _get(
            fetch, f"{BINANCE}/futures/data/openInterestHist?{qs}", pause, sleep
        )
        hashes.append(digest)
        if not page:
            break
        rows.extend(page)
        cursor = int(page[-1]["timestamp"]) + 1
        if len(page) < 500:
            break
    return rows, hashes


def write_raw(path: Path, payload: Any) -> str:
    """Write deterministic JSON; return its sha256."""
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def day_floor(ts: datetime) -> datetime:
    return ts.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


__all__ = [
    "FetchError",
    "day_floor",
    "fetch_binance_funding",
    "fetch_binance_klines",
    "fetch_binance_open_interest",
    "fetch_upbit_candles",
    "timedelta",
    "write_raw",
]
