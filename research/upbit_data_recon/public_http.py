"""Allow-listed public GET for hk 8592 (no keys, no redirects, no account paths)."""

from __future__ import annotations

from research.crypto_universe.public_http import (
    DisallowedUrlError,
    Fetch,
    check_url,
    make_urllib_fetch,
    with_retries,
)

ENDPOINTS: dict[str, tuple[str, ...]] = {
    "api.upbit.com": (
        "/v1/market/all",
        "/v1/candles/days",
        "/v1/candles/minutes/1",
        "/v1/candles/minutes/15",
    ),
    "fapi.binance.com": (
        "/fapi/v1/klines",
        "/fapi/v1/fundingRate",
        "/futures/data/openInterestHist",
    ),
}

__all__ = ["ENDPOINTS", "DisallowedUrlError", "Fetch", "check_url", "make_fetch"]


def make_fetch(timeout: float = 60.0) -> Fetch:
    return with_retries(make_urllib_fetch(timeout, ENDPOINTS))
