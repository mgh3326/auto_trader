"""Narrow, read-only host/path allowlists for USD-M quote observation."""

from __future__ import annotations

from typing import Final
from urllib.parse import parse_qs, urlsplit

from app.services.brokers.binance.errors import BinanceLiveHostBlocked

USDM_PUBLIC_QUOTE_STREAM_HOSTS: Final[frozenset[str]] = frozenset(
    {"fstream.binance.com"}
)
USDM_PUBLIC_QUOTE_REST_HOSTS: Final[frozenset[str]] = frozenset({"fapi.binance.com"})
USDM_PUBLIC_QUOTE_STREAM_URL: Final[str] = "wss://fstream.binance.com"
USDM_PUBLIC_QUOTE_REST_URL: Final[str] = (
    "https://fapi.binance.com/fapi/v1/ticker/bookTicker"
)
USDM_PUBLIC_QUOTE_STREAM_PATHS: Final[frozenset[str]] = frozenset(
    {"/public/stream", "/market/stream"}
)
USDM_PUBLIC_QUOTE_REST_PATH: Final[str] = "/fapi/v1/ticker/bookTicker"
_ALLOWED_PORTS: Final[frozenset[int]] = frozenset({443, 9443})


def assert_quote_stream_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname or "", parsed.port
    except ValueError as exc:
        raise BinanceLiveHostBlocked("malformed public quote stream URL") from exc
    if (
        parsed.scheme != "wss"
        or host not in USDM_PUBLIC_QUOTE_STREAM_HOSTS
        or parsed.path not in USDM_PUBLIC_QUOTE_STREAM_PATHS
        or (port is not None and port not in _ALLOWED_PORTS)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not parsed.query
    ):
        raise BinanceLiveHostBlocked("USD-M public quote stream URL blocked")
    try:
        query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
        streams = query.get("streams", [])
    except ValueError as exc:
        raise BinanceLiveHostBlocked("malformed public stream query") from exc
    expected_channel = "bookTicker" if parsed.path == "/public/stream" else "aggTrade"
    if set(query) != {"streams"} or len(streams) != 1:
        raise BinanceLiveHostBlocked("USD-M public stream/channel mismatch")
    for item in streams[0].split("/"):
        parts = item.split("@")
        if (
            len(parts) != 2
            or parts[0] not in {"btcusdt", "ethusdt", "solusdt", "xrpusdt"}
            or parts[1] != expected_channel
        ):
            raise BinanceLiveHostBlocked("USD-M public stream/channel mismatch")


def assert_quote_rest_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise BinanceLiveHostBlocked("malformed public quote REST URL") from exc
    if (
        parsed.scheme != "https"
        or host not in USDM_PUBLIC_QUOTE_REST_HOSTS
        or parsed.path != USDM_PUBLIC_QUOTE_REST_PATH
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise BinanceLiveHostBlocked("USD-M public quote REST URL blocked")
