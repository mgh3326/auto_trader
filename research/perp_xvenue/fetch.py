"""Capture public perp REST responses as checksummed raw JSON artifacts.

Artifacts are deliberately stored under a caller-selected root; callers should
keep that root outside the git checkout. No authentication or trading calls are
available in this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

from research.crypto_universe.public_http import Fetch, FetchResponse, make_urllib_fetch

Provider = Literal["okx", "bitget", "binance"]
Series = Literal["trades", "book", "funding", "open_interest"]
_HOSTS = {
    "okx": "www.okx.com",
    "bitget": "api.bitget.com",
    "binance": "fapi.binance.com",
}
_ROUTES: dict[tuple[Provider, Series], str] = {
    ("okx", "trades"): "/api/v5/market/history-trades",
    ("okx", "book"): "/api/v5/market/books",
    ("okx", "funding"): "/api/v5/public/funding-rate-history",
    ("okx", "open_interest"): "/api/v5/rubik/stat/contracts/open-interest-history",
    ("bitget", "funding"): "/api/v3/market/history-fund-rate",
    ("bitget", "trades"): "/api/v3/market/fills",
    ("bitget", "open_interest"): "/api/v3/market/open-interest-history",
    ("bitget", "book"): "/api/v2/mix/market/merge-depth",
    ("binance", "trades"): "/fapi/v1/aggTrades",
    ("binance", "funding"): "/fapi/v1/fundingRate",
    ("binance", "book"): "/fapi/v1/depth",
    ("binance", "open_interest"): "/futures/data/openInterestHist",
}


class CaptureError(RuntimeError):
    """A public data request or artifact publication failed."""


@dataclass(frozen=True)
class Capture:
    provider: Provider
    symbol: str
    series: Series
    path: Path
    url: str
    sha256: str
    rows: int
    captured_at: str


def _instrument(provider: Provider, symbol: str) -> str:
    if symbol not in {"BTC", "ETH"}:
        raise ValueError("supported research symbols are BTC and ETH")
    if provider == "okx":
        return f"{symbol}-USDT-SWAP"
    return f"{symbol}USDT"


def _query(
    provider: Provider,
    series: Series,
    instrument: str,
    start_ms: int,
    end_ms: int,
    page: int | None = None,
) -> dict[str, str]:
    if provider == "okx":
        if series == "trades":
            return {"instId": instrument, "limit": "500"}
        if series == "book":
            return {"instId": instrument, "sz": "400"}
        if series == "funding":
            return {
                "instId": instrument,
                "after": str(end_ms),
                "before": str(start_ms),
                "limit": "100",
            }
        return {
            "instId": instrument,
            "period": "1H",
            "begin": str(start_ms),
            "end": str(end_ms),
        }
    if provider == "bitget":
        if series == "funding":
            params = {"category": "USDT-FUTURES", "symbol": instrument, "limit": "100"}
            if page is not None:
                params["cursor"] = str(page)
            return params
        if series == "trades":
            return {"category": "USDT-FUTURES", "symbol": instrument, "limit": "100"}
        if series == "open_interest":
            return {"symbol": instrument, "period": "1h"}
        if series == "book":
            return {"productType": "USDT-FUTURES", "symbol": instrument, "limit": "100"}
        raise ValueError(
            f"{provider} {series} history endpoint is not exposed by this fetcher"
        )
    params = {
        "symbol": instrument,
        "startTime": str(start_ms),
        "endTime": str(end_ms),
        "limit": "1000",
    }
    if series == "open_interest":
        params["period"] = "1h"
    elif series == "book":
        params = {"symbol": instrument, "limit": "1000"}
    elif series not in {"trades", "funding"}:
        raise ValueError(
            f"{provider} {series} history endpoint is not exposed by this fetcher"
        )
    return params


def _row_count(payload: object) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        data = payload.get("data", payload)
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            for key in ("list", "resultList", "items"):
                rows = data.get(key)
                if isinstance(rows, list):
                    return len(rows)
            if "bids" in data or "asks" in data:
                return len(data.get("bids", [])) + len(data.get("asks", []))
    return 0


def _publish(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".part", dir=path.parent
    )
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def capture(
    root: str | Path,
    provider: Provider,
    symbol: str,
    series: Series,
    start: datetime,
    end: datetime,
    *,
    fetch: Fetch | None = None,
    pause: float = 1.0,
    sleep=time.sleep,
    page: int | None = None,
) -> Capture:
    """Capture a public endpoint response once; existing artifacts are immutable."""
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise ValueError("start/end must be ordered timezone-aware datetimes")
    instrument = _instrument(provider, symbol)
    route = _ROUTES.get((provider, series))
    if route is None:
        raise ValueError(f"unsupported provider/series: {provider}/{series}")
    if page is not None and not (
        provider == "bitget" and series == "funding" and 1 <= page <= 100
    ):
        raise ValueError("--page is supported only for Bitget funding history (1..100)")
    params = _query(
        provider,
        series,
        instrument,
        int(start.timestamp() * 1000),
        int(end.timestamp() * 1000),
        page,
    )
    url = f"https://{_HOSTS[provider]}{route}?{urlencode(params)}"
    page_suffix = f"-page{page}" if page is not None else ""
    path = (
        Path(root)
        / provider
        / series
        / symbol
        / f"{start:%Y%m%dT%H%M}-{end:%Y%m%dT%H%M}{page_suffix}.json"
    )
    manifest = Path(root) / "manifest.jsonl"
    if path.exists():
        body = path.read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        records = (
            [json.loads(line) for line in manifest.read_text().splitlines()]
            if manifest.exists()
            else []
        )
        if not any(
            record.get("path") == path.relative_to(root).as_posix()
            and record.get("sha256") == digest
            for record in records
        ):
            raise CaptureError(
                f"existing artifact is missing a matching manifest entry: {path}"
            )
        payload = json.loads(body)
        return Capture(
            provider, symbol, series, path, url, digest, _row_count(payload), ""
        )
    if pause > 0:
        sleep(pause)
    response: FetchResponse = (fetch or make_urllib_fetch())(url)
    if response.status != 200:
        raise CaptureError(f"HTTP {response.status} from {provider} public market data")
    try:
        payload = json.loads(response.body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CaptureError("provider returned invalid JSON") from exc
    if isinstance(payload, dict) and payload.get("code") not in (None, "0", "00000"):
        raise CaptureError(f"provider API error code {payload.get('code')}")
    digest = hashlib.sha256(response.body).hexdigest()
    _publish(path, response.body)
    captured_at = datetime.now(UTC).isoformat()
    manifest.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "provider": provider,
        "symbol": symbol,
        "series": series,
        "url": url,
        "path": path.relative_to(root).as_posix(),
        "sha256": digest,
        "bytes": len(response.body),
        "rows": _row_count(payload),
        "captured_at": captured_at,
        "requested_start_ms": int(start.timestamp() * 1000),
        "requested_end_ms": int(end.timestamp() * 1000),
        "page": page,
    }
    with manifest.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return Capture(
        provider, symbol, series, path, url, digest, record["rows"], captured_at
    )
