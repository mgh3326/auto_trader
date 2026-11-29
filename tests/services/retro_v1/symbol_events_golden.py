"""Scenarios behind ``golden/retro_symbol_events_pre_7095.json`` (hk 7095).

Rows without the first-receipt column must read exactly as before hk 7095. The
golden was written by the reader at origin/main 8094842d6 from these inputs.
Only ``as_of`` (the generation time) is replaced. The window ends before the
generation date, so the ``collection`` block does not move with the clock.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.services.retro_v1 import read_retro_symbol_events
from tests.services.retro_v1.support import operational_error
from tests.services.retro_v1.symbol_events_support import (
    AFTER,
    BEFORE,
    CUTOFF,
    DAY,
    bar,
    event,
    session,
)

_PREVIOUS = date(2026, 11, 19)
_WEEKEND = date(2026, 11, 21)


def _bars_kr() -> list[dict[str, Any]]:
    forming = datetime(2026, 11, 20, 3, 0, tzinfo=UTC)
    return [
        bar(_PREVIOUS, venue="KRX"),
        bar(DAY, venue="KRX", close="70600"),
        bar(DAY, venue="NTX", stored_at=AFTER, close="999999"),
        bar(_PREVIOUS, venue="NTX", stored_at=forming - timedelta(days=1)),
        bar(DAY, venue="KRX", stored_at=None, close="1"),
        bar(_WEEKEND, venue="KRX"),
        bar(DAY, venue="NTX", stored_at=forming, close="2"),
        bar(DAY, venue="KRX", stored_at=CUTOFF, close="70700.1000"),
    ]


def _bars_us() -> list[dict[str, Any]]:
    return [
        bar(DAY, venue="NASD", symbol="NVDA", close="180.25"),
        bar(_PREVIOUS, venue="NASD", symbol="NVDA", stored_at=AFTER),
        bar(_WEEKEND, venue="NASD", symbol="NVDA"),
    ]


def _bars_coin() -> list[dict[str, Any]]:
    return [
        bar(DAY, venue="upbit", symbol="KRW-BTC", stored_at=BEFORE + timedelta(1)),
        bar(_PREVIOUS, venue="upbit", symbol="KRW-BTC", stored_at=AFTER),
        bar(_PREVIOUS - timedelta(days=1), venue="upbit", symbol="KRW-BTC"),
    ]


def _scenarios() -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    kr = {"symbol": "005930", "from_": _PREVIOUS, "to": _WEEKEND}
    return {
        "kr_mixed": (kr, {"events": [event(1)], "bars": _bars_kr()}),
        "us_mixed": (
            {"symbol": "NVDA", "from_": _PREVIOUS, "to": _WEEKEND},
            {"bars": _bars_us(), "bar_table": "public.us_candles_1d"},
        ),
        "crypto_mixed": (
            {
                "symbol": "KRW-BTC",
                "from_": _PREVIOUS - timedelta(days=1),
                "to": DAY,
            },
            {"bars": _bars_coin(), "bar_table": "public.crypto_candles_1d"},
        ),
        "bar_read_failed": (kr, {"events": [event(1)], "bars": operational_error()}),
        "no_bar": (kr, {}),
    }


async def render(*, with_null_column: bool = False) -> str:
    """The golden text. ``with_null_column`` adds ``first_received_at: None``."""
    out: dict[str, Any] = {}
    for name, (query, routes) in _scenarios().items():
        bars = routes.get("bars")
        if with_null_column and isinstance(bars, list):
            routes = {
                **routes,
                "bars": [{**row, "first_received_at": None} for row in bars],
            }
        response = await read_retro_symbol_events(
            session(**routes), known_cutoff="2026-11-23T00:00:00Z", **query
        )
        response["as_of"] = "<generation time>"
        out[name] = response
    return json.dumps(out, ensure_ascii=False, indent=1) + "\n"
