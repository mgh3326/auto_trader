"""Pure comparison of TradingView signals with AT's durable TREND signals."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.services.brokers.binance.trend.constants import (
    SEAL_HARD_STOP_FRACTION,
    SEAL_LOOKBACK_DAYS,
)
from app.services.brokers.binance.trend.strategy import TrendBar4h, TrendStrategy
from research.nautilus_scalping.rob974_features import (
    MINUTE_MS,
    Bar4h,
    MinuteBar,
    build_complete_4h,
)

STRATEGY = "TREND-TSMOM"
STRATEGY_VERSION = "v1"
TV_SYMBOL = "BINANCE:BTCUSDT.P"
AT_SYMBOL = "BTCUSDT"
TIMEFRAME = "4h"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("comparison timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _timeframe(value: str) -> str:
    return TIMEFRAME if value.lower() in {"4h", "240"} else value.lower()


def _key(row: dict[str, Any], *, tradingview: bool) -> tuple[datetime, str]:
    if tradingview:
        if (
            row["strategy"] != STRATEGY
            or row["strategy_version"] != STRATEGY_VERSION
            or row["symbol"] != TV_SYMBOL
            or _timeframe(row["timeframe"]) != TIMEFRAME
        ):
            raise ValueError(
                "TradingView row is outside the supported comparison contract"
            )
        return (_utc(row["bar_close"]), row["side"].upper())
    if row["symbol"] != AT_SYMBOL:
        raise ValueError("AT row is outside the supported comparison contract")
    return (
        datetime.fromtimestamp(row["decision_ts"] / 1000, tz=UTC),
        row["side"].upper(),
    )


def compare_signals(
    alerts: list[dict[str, Any]],
    at_signals: list[dict[str, Any]],
    duplicate_deliveries: list[dict[str, Any]] | None = None,
    *,
    unavailable_closes: list[datetime] | None = None,
) -> dict[str, Any]:
    """Compare the fixed BTCUSDT 4h contract and preserve delivery timing."""
    unavailable = {_utc(close) for close in unavailable_closes or []}
    excluded_alerts = [row for row in alerts if _utc(row["bar_close"]) in unavailable]
    compared_alerts = [
        row for row in alerts if _utc(row["bar_close"]) not in unavailable
    ]
    compared_at_signals = [
        row
        for row in at_signals
        if datetime.fromtimestamp(row["decision_ts"] / 1000, tz=UTC) not in unavailable
    ]
    alert_by_key: dict[tuple[datetime, str], list[dict[str, Any]]] = {}
    at_by_key: dict[tuple[datetime, str], list[dict[str, Any]]] = {}
    alert_counts: Counter[tuple[datetime, str]] = Counter()
    for row in alerts:
        key = _key(row, tradingview=True)
        alert_counts[key] += 1
        if _utc(row["bar_close"]) in unavailable:
            continue
        alert_by_key.setdefault(key, []).append(row)
    for row in compared_at_signals:
        key = _key(row, tradingview=False)
        at_by_key.setdefault(key, []).append(row)

    alert_keys = set(alert_by_key)
    at_keys = set(at_by_key)
    common = alert_keys & at_keys
    matched = [
        {
            "bar_close": key[0],
            "side": key[1],
            "signal_id": alert_by_key[key][0]["signal_id"],
            "tradingview_price": str(Decimal(str(alert_by_key[key][0]["price"]))),
            "at_signal_price": str(
                Decimal(str(at_by_key[key][0]["signal_price_text"]))
            ),
            "price_delta": str(
                Decimal(str(alert_by_key[key][0]["price"]))
                - Decimal(str(at_by_key[key][0]["signal_price_text"]))
            ),
        }
        for key in sorted(common)
    ]
    extras = [
        {
            "bar_close": key[0],
            "side": key[1],
            "signal_ids": [r["signal_id"] for r in alert_by_key[key]],
        }
        for key in sorted(alert_keys - at_keys)
    ]
    missing = [
        {"bar_close": key[0], "side": key[1]} for key in sorted(at_keys - alert_keys)
    ]
    mismatches = [
        {"bar_close": close, "tradingview_side": tv_side, "at_side": at_side}
        for close in sorted({k[0] for k in alert_keys} & {k[0] for k in at_keys})
        for tv_side in sorted(side for t, side in alert_keys if t == close)
        for at_side in sorted(side for t, side in at_keys if t == close)
        if tv_side != at_side
    ]

    duplicate_alerts = len(duplicate_deliveries or [])
    duplicate_signal_keys = sum(max(count - 1, 0) for count in alert_counts.values())
    latency = []
    for row in compared_alerts:
        close = _utc(row["bar_close"])
        fired = _utc(row["alert_fired_at"])
        received = _utc(row["received_at"])
        latency.append(
            {
                "signal_id": row["signal_id"],
                "bar_close_to_alert_ms": round(
                    (fired - close).total_seconds() * 1000, 3
                ),
                "alert_to_receive_ms": round(
                    (received - fired).total_seconds() * 1000, 3
                ),
            }
        )
    return {
        "contract": {
            "strategy": STRATEGY,
            "strategy_version": STRATEGY_VERSION,
            "tradingview_symbol": TV_SYMBOL,
            "at_symbol": AT_SYMBOL,
            "timeframe": TIMEFRAME,
        },
        "counts": {
            "tradingview_alerts": len(compared_alerts),
            "at_signals": len(compared_at_signals),
            "matched": len(matched),
            "missing_tradingview_alerts": len(missing),
            "extra_tradingview_alerts": len(extras),
            "direction_mismatches": len(mismatches),
            "duplicate_alerts": duplicate_alerts,
            "duplicate_signal_keys": duplicate_signal_keys,
            "alerts_excluded_due_to_incomplete_market_data": len(excluded_alerts),
        },
        "matched": matched,
        "missing_tradingview_alerts": missing,
        "extra_tradingview_alerts": extras,
        "direction_mismatches": mismatches,
        "incomplete_market_data_closes": sorted(unavailable),
        "excluded_alerts_due_to_incomplete_market_data": [
            {"signal_id": row["signal_id"], "bar_close": _utc(row["bar_close"])}
            for row in excluded_alerts
        ],
        "latency": latency,
        "duplicate_deliveries": duplicate_deliveries or [],
        "virtual_fills": {
            "tradingview": [],
            "broker_fills_included": False,
            "note": "TradingView strategy tester fills are virtual and are not broker fills.",
        },
    }


def evaluate_at_signals(
    minute_bars: tuple[MinuteBar, ...],
    close_times: tuple[int, ...],
    raw_prices: dict[int, tuple[str, str, str, str]],
) -> list[dict[str, Any]]:
    """Evaluate the sealed TREND strategy over complete-only UTC 4h bars."""
    complete = build_complete_4h(minute_bars)
    exact_bars: tuple[Bar4h, ...] = tuple(
        TrendBar4h(**asdict(bar), close_text=raw_prices[bar.close_ts - MINUTE_MS][3])
        for bar in complete
    )
    by_close = {bar.close_ts: bar for bar in exact_bars}
    strategy = TrendStrategy(
        lookback_days=SEAL_LOOKBACK_DAYS,
        hard_stop_fraction=SEAL_HARD_STOP_FRACTION,
    )
    signals: list[dict[str, Any]] = []
    for close_ts in close_times:
        signal = strategy.evaluate_symbol(AT_SYMBOL, exact_bars, decision_ts=close_ts)
        if signal is None:
            continue
        bar = by_close[close_ts]
        signals.append(
            {
                "symbol": AT_SYMBOL,
                "side": signal.side,
                "decision_ts": close_ts,
                "signal_price_text": bar.close_text,
            }
        )
    return signals


__all__ = ["compare_signals"]
