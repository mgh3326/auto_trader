"""Read-only Upbit public orderbook GET for the candidate snapshot (hk 7356).

One host, one path, no credentials, no redirects. Numbers are decoded as text so
prices and sizes stay exact. A failed read is reported, never retried into an
order path; every market in a failed batch is ``book_unavailable``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

HOST = "api.upbit.com"
ORDERBOOK_URL = f"https://{HOST}/v1/orderbook"
BATCH_SIZE = 30
TIMEOUT_SECONDS = 10.0
USER_AGENT = "auto-trader-upbit-exec-candidates/1 (public data)"


class OrderbookReadError(RuntimeError):
    """A sanitized orderbook read failure (no response body is kept)."""


def _check_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != HOST
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or parsed.path != "/v1/orderbook"
        or parsed.fragment
    ):
        raise OrderbookReadError("orderbook URL is outside the allowlist")


def parse_orderbook_body(body: bytes) -> list[dict[str, Any]]:
    try:
        payload = json.loads(body, parse_float=str, parse_int=str)
    except (ValueError, UnicodeDecodeError):
        raise OrderbookReadError("orderbook: invalid JSON") from None
    if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
        raise OrderbookReadError("orderbook: expected a JSON list of objects")
    return payload


async def fetch_orderbooks(
    markets: Sequence[str],
    *,
    client: httpx.AsyncClient | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[dict[str, tuple[dict[str, Any], datetime]], dict[str, str]]:
    """Rows by market with each batch's receipt time, and errors by market."""
    _check_url(ORDERBOOK_URL)
    rows: dict[str, tuple[dict[str, Any], datetime]] = {}
    errors: dict[str, str] = {}
    owned = client is None
    http = client or httpx.AsyncClient(
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        for offset in range(0, len(markets), BATCH_SIZE):
            batch = list(markets[offset : offset + BATCH_SIZE])
            try:
                # Market codes are validated KRW-<A-Z0-9> upstream; the comma
                # list is sent as Upbit documents it.
                response = await http.get(f"{ORDERBOOK_URL}?markets={','.join(batch)}")
                received_at = clock().astimezone(UTC)
                if response.status_code != 200:
                    raise OrderbookReadError(f"orderbook: HTTP {response.status_code}")
                payload = parse_orderbook_body(response.content)
            except (httpx.HTTPError, OrderbookReadError) as exc:
                for market in batch:
                    errors[market] = type(exc).__name__
                continue
            for row in payload:
                market = row.get("market")
                if isinstance(market, str) and market in batch and market not in rows:
                    rows[market] = (row, received_at)
    finally:
        if owned:
            await http.aclose()
    return rows, errors
