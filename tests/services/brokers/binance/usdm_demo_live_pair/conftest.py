"""Synthetic fixtures for the demo live-pair shadow (hk 7516). No network, no DB."""

from __future__ import annotations

import copy
from typing import Any

BASE_MS = 1_764_464_400_000

EXCHANGE_INFO_BTCUSDT: dict[str, Any] = {
    "symbol": "BTCUSDT",
    "status": "TRADING",
    "quoteAsset": "USDT",
    "filters": [
        {
            "filterType": "PRICE_FILTER",
            "minPrice": "0.10",
            "maxPrice": "1000000",
            "tickSize": "0.10",
        },
        {
            "filterType": "LOT_SIZE",
            "minQty": "0.001",
            "maxQty": "1000",
            "stepSize": "0.001",
        },
        {"filterType": "MIN_NOTIONAL", "notional": "5"},
    ],
}

FP = "a" * 64
ENTRY_KEY = "p4-" + "1" * 30
EXIT_KEY = "p4-" + "2" * 30


def claim(
    key: str,
    side: str,
    *,
    exit_order: bool,
    qty: str = "0.001",
    entry_key: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": key,
        "signal_id": f"sig-{key[-4:]}",
        "symbol": "BTCUSDT",
        "side": side,
        "qty": qty,
        "exit": exit_order,
        "time": "2026-11-30T01:00:00+00:00"
        if not exit_order
        else "2026-11-30T05:00:00+00:00",
        "reference": "60000",
        "limit_price": "60120" if side == "BUY" else "59880",
    }
    if entry_key is not None:
        body["entry_key"] = entry_key
    return body


def filled_outcome(
    *,
    qty: str = "0.001",
    avg: str = "60010",
    update_ms: int = BASE_MS,
    order_id: int = 7001,
) -> dict[str, Any]:
    return {
        "qty": qty,
        "avg_price": avg,
        "notional": str(Decimal_mul(qty, avg)),
        "overrun": False,
        "order_id": order_id,
        "status": "FILLED",
        "executedQty": qty,
        "updateTime": update_ms,
        "response_sha256": "ab" * 32,
    }


def Decimal_mul(a: str, b: str) -> str:
    from decimal import Decimal

    return format(Decimal(a) * Decimal(b), "f")


def refusal_outcome(reason: str = "binance_-1021") -> dict[str, Any]:
    return {"qty": "0", "notional": "0", "overrun": False, "reason": reason}


def journal(
    *pairs: tuple[dict[str, Any], dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    events: dict[str, dict[str, Any]] = {}
    for body, outcome in pairs:
        events[f"claim:{body['key']}"] = copy.deepcopy(body)
        if outcome is not None:
            events[f"outcome:{body['key']}"] = copy.deepcopy(outcome)
    return events


async def no_trend_lane() -> Any:
    """TREND owns no symbol on the shared demo account (hk 7643)."""
    from app.services.brokers.binance.usdm_demo_live_pair.trend_lane import TrendLane

    return TrendLane(active_symbols=frozenset())
