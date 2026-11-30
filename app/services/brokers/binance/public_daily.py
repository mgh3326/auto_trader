"""Public Binance daily klines for planning readers (hk 7464).

Unsigned GETs against the Demo data host only (the same public market-data
surface ``demo_scalping.market_data`` already uses). No signing, credentials,
account or order endpoint is reachable from this module, and it defines no
consumer-specific type: callers convert the rows themselves.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from app.services.brokers.binance.demo_scalping.market_data import (
    assert_demo_data_host,
    build_demo_data_client,
)

logger = logging.getLogger(__name__)

#: Public klines path on the Demo data host.
KLINES_URL = "https://demo-api.binance.com/api/v3/klines"
__all__ = ["KLINES_URL", "DailyKline", "fetch_daily_klines", "parse_daily_klines"]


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
