"""hk 7464 — public Binance daily kline parsing (no network)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.brokers.binance.public_daily import KLINES_URL, parse_daily_klines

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
    bars = parse_daily_klines(
        [_row(closed, closed + day - 1), _row(forming, forming + day - 1)], NOW
    )

    assert len(bars) == 1
    assert bars[0].open_time == datetime(2026, 11, 26, tzinfo=UTC)
    assert bars[0].close == Decimal("100")
    assert bars[0].volume == Decimal("12.5")


def test_a_non_list_payload_is_a_failed_read() -> None:
    with pytest.raises(ValueError):
        parse_daily_klines({"error": "x"}, NOW)


def test_the_reader_targets_the_public_demo_data_host() -> None:
    assert KLINES_URL.startswith("https://demo-api.binance.com/")
    assert "/api/v3/klines" in KLINES_URL
