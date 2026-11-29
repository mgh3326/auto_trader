"""Synthetic inputs for the hk 7356 candidate snapshot tests (no real data)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.upbit_exec_candidates.ranking import PriceInputs

NOW = datetime(2030, 3, 4, 9, 8, 30, tzinfo=UTC)
ANCHOR = datetime(2030, 3, 4, 9, 7, tzinfo=UTC)


def price_inputs(
    market: str,
    *,
    end: str | None,
    start_1h: str | None,
    start_24h: str | None,
    value: str | None = "100000000",
    null_quote_volume: int = 0,
) -> PriceInputs:
    def pair(delta: timedelta, close: str | None):
        return None if close is None else (ANCHOR - delta, Decimal(close))

    return PriceInputs(
        market=market,
        end_time=None if end is None else ANCHOR,
        end_close=None if end is None else Decimal(end),
        starts={
            "1h": pair(timedelta(hours=1), start_1h),
            "24h": pair(timedelta(hours=24), start_24h),
        },
        value_sum=None if value is None else Decimal(value),
        bar_count=1440,
        null_quote_volume=null_quote_volume,
    )


def book_row(
    market: str,
    *,
    bid: str,
    ask: str,
    size: str = "100",
    levels: int = 15,
    step: str = "1",
    timestamp: datetime = NOW,
) -> dict:
    """An Upbit-shaped orderbook row; numbers are text as the decoder keeps them."""
    units = []
    for level in range(levels):
        offset = Decimal(step) * level
        units.append(
            {
                "ask_price": str(Decimal(ask) + offset),
                "bid_price": str(Decimal(bid) - offset),
                "ask_size": size,
                "bid_size": size,
            }
        )
    return {
        "market": market,
        "timestamp": str(int(timestamp.timestamp() * 1000)),
        "total_ask_size": "0",
        "total_bid_size": "0",
        "orderbook_units": units,
        "level": "0",
    }
