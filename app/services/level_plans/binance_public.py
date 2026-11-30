"""Public Binance klines for level plans (hk 7464).

Reads the unsigned public market-data host the repository already allows for
demo market data (``demo-api.binance.com``), through the shared host-enforcing
client. Nothing here signs, authenticates, or reaches an account or order
endpoint; ``binance`` plans are therefore always ``mock_only``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

from app.services.brokers.binance.demo_scalping.market_data import (
    assert_demo_data_host,
    build_demo_data_client,
)
from app.services.level_plans.rules import Bar

logger = logging.getLogger(__name__)

KLINES_URL = "https://demo-api.binance.com/api/v3/klines"
__all__ = ["KLINES_URL", "closed_bars", "fetch_daily_bars"]


def closed_bars(rows: list, now: datetime) -> tuple[Bar, ...]:
    bars: list[Bar] = []
    for row in rows:
        open_ms, close_ms = int(row[0]), int(row[6])
        opened = datetime.fromtimestamp(open_ms / 1000, tz=UTC)
        closed = datetime.fromtimestamp(close_ms / 1000, tz=UTC)
        if closed >= now:
            continue
        bars.append(
            Bar(
                time=opened,
                open=Decimal(str(row[1])),
                high=Decimal(str(row[2])),
                low=Decimal(str(row[3])),
                close=Decimal(str(row[4])),
                volume=Decimal(str(row[5])),
            )
        )
    return tuple(bars)


async def fetch_daily_bars(
    symbols: list[str], *, limit: int = 120
) -> tuple[dict[str, tuple[Bar, ...]], datetime, dict[str, str], datetime]:
    """Fetch closed daily bars per symbol.

    Returns ``(bars, observed_at, errors, cut)`` where ``cut`` is the instant
    the first request began (the plan cutoff cannot precede any read) and
    ``observed_at`` is when all requests finished. A symbol that fails is
    reported in ``errors`` with its exception class and has no bars — it is
    never silently dropped.
    """
    client = build_demo_data_client()
    assert_demo_data_host("demo-api.binance.com")
    bars: dict[str, tuple[Bar, ...]] = {}
    errors: dict[str, str] = {}
    started = datetime.now(UTC)
    try:
        for symbol in symbols:
            try:
                response = await client.get(
                    KLINES_URL,
                    params={"symbol": symbol, "interval": "1d", "limit": limit},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, list):
                    raise ValueError("bad_klines_payload")
                bars[symbol] = closed_bars(payload, datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - per-symbol isolation
                errors[symbol] = type(exc).__name__
                logger.warning(
                    "level_plans binance bars failed for %s: %s",
                    symbol,
                    type(exc).__name__,
                )
    finally:
        await client.aclose()
    return bars, datetime.now(UTC), errors, started
