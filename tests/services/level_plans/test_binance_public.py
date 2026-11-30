"""hk 7464 — Binance public kline parsing (no network)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.level_plans import binance_public

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)


def _row(open_ms: int, close_ms: int, price: str = "100") -> list:
    """One ``/api/v3/klines`` row: open time, O, H, L, C, volume, close time."""
    return [
        open_ms,
        price,
        price,
        price,
        price,
        "12.5",
        close_ms,
        "0",
        0,
        "0",
        "0",
        "0",
    ]


def test_only_closed_daily_bars_are_kept() -> None:
    day = 86_400_000
    closed = int(datetime(2026, 11, 26, tzinfo=UTC).timestamp() * 1000)
    forming = int(datetime(2026, 11, 27, tzinfo=UTC).timestamp() * 1000)
    bars = binance_public.closed_bars(
        [_row(closed, closed + day - 1), _row(forming, forming + day - 1)], NOW
    )

    assert len(bars) == 1
    assert bars[0].time == datetime(2026, 11, 26, tzinfo=UTC)
    assert bars[0].close == Decimal("100")
    assert bars[0].volume == Decimal("12.5")


def test_the_host_is_the_public_demo_data_host() -> None:
    assert binance_public.KLINES_URL.startswith("https://demo-api.binance.com/")
    assert "/api/v3/klines" in binance_public.KLINES_URL
