#!/usr/bin/env python3
"""Read-only TradingView ↔ AT TREND-TSMOM BTCUSDT 4h signal comparison.

    uv run python -m scripts.compare_tradingview_signals \
        --from 2026-11-01T00:00:00Z --to 2026-11-15T00:00:00Z

AT signals are recomputed with the sealed TREND-TSMOM-v1 evaluator over Binance
USD-M 1m market data aggregated by the same complete-only 1m → UTC 4h builder as
the runner. Database access is SELECT-only and market-data requests are public
reads. The CLI does not inspect order or broker-fill tables. TradingView
virtual strategy tester fills are called out separately and are never treated
as broker fills.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.services.brokers.binance.demo_strategy_loop import bars as bars_reader
from app.services.brokers.binance.trend.constants import SEAL_LOOKBACK_DAYS
from app.services.brokers.binance.trend.strategy import required_close_times
from app.services.brokers.binance.trend.tradingview_comparison import (
    compare_signals,
    evaluate_at_signals,
)
from research.nautilus_scalping.rob974_features import FOUR_HOUR_MS, MINUTE_MS

_ALERTS = text(
    """SELECT signal_id, strategy, strategy_version, symbol, timeframe,
              bar_close, side, price, alert_fired_at, received_at
       FROM research.tradingview_alerts
       WHERE bar_close >= :start_at AND bar_close < :end_at
         AND strategy = 'TREND-TSMOM' AND strategy_version = 'v1'
         AND symbol = 'BINANCE:BTCUSDT.P'
         AND lower(timeframe) IN ('4h', '240')
       ORDER BY bar_close, signal_id"""
)
_DUPLICATES = text(
    """SELECT d.signal_id, d.received_at
       FROM research.tradingview_alert_duplicates AS d
       JOIN research.tradingview_alerts AS a ON a.signal_id = d.signal_id
       WHERE a.bar_close >= :start_at AND a.bar_close < :end_at
         AND a.strategy = 'TREND-TSMOM' AND a.strategy_version = 'v1'
         AND a.symbol = 'BINANCE:BTCUSDT.P'
         AND lower(a.timeframe) IN ('4h', '240')
       ORDER BY d.received_at, d.id"""
)
_MAX_WINDOW_DAYS = 31
_MINUTE_PAGE = 500


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a timezone")
    if parsed.microsecond % 1000:
        raise argparse.ArgumentTypeError(
            "timestamps must have millisecond precision or less"
        )
    return parsed.astimezone(UTC)


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="start_at", required=True, type=_timestamp)
    parser.add_argument("--to", dest="end_at", required=True, type=_timestamp)
    args = parser.parse_args(argv)
    if args.end_at <= args.start_at:
        parser.error("--to must be later than --from")
    if (args.end_at - args.start_at).total_seconds() > _MAX_WINDOW_DAYS * 86400:
        parser.error(f"window must not exceed {_MAX_WINDOW_DAYS} days")
    return args


def _close_times_between(start_at: datetime, end_at: datetime) -> tuple[int, ...]:
    """Return UTC 4h closes in the exact half-open datetime window."""
    start_at = start_at.astimezone(UTC)
    end_at = end_at.astimezone(UTC)
    first_hour = (start_at.hour // 4) * 4
    close_at = start_at.replace(hour=first_hour, minute=0, second=0, microsecond=0)
    if close_at < start_at:
        close_at += timedelta(hours=4)
    close_times: list[int] = []
    while close_at < end_at:
        if close_at >= start_at:
            close_times.append(int(close_at.timestamp() * 1000))
        close_at += timedelta(hours=4)
    return tuple(close_times)


async def _read_alerts(
    engine: AsyncEngine, start_at: datetime, end_at: datetime
) -> tuple[list[dict], list[dict]]:
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(text("SET LOCAL statement_timeout = '8s'"))
            alerts = [
                dict(row)
                for row in (
                    await connection.execute(
                        _ALERTS, {"start_at": start_at, "end_at": end_at}
                    )
                ).mappings()
            ]
            duplicates = [
                dict(row)
                for row in (
                    await connection.execute(
                        _DUPLICATES,
                        {"start_at": start_at, "end_at": end_at},
                    )
                ).mappings()
            ]
    return alerts, duplicates


async def _read_at_signals(
    start_at: datetime, end_at: datetime
) -> tuple[list[dict], list[datetime]]:
    """Fetch 1m market data and apply the same complete-only 4h strategy path."""
    close_times = _close_times_between(start_at, end_at)
    if not close_times:
        return [], []
    required_closes = sorted(
        {
            required
            for close_ts in close_times
            for required in required_close_times(close_ts, 60)
        }
    )
    fetch_start = required_closes[0] - FOUR_HOUR_MS
    fetch_end = required_closes[-1]
    raw_prices: dict[int, tuple[str, str, str, str]] = {}

    def keep_prices(ts: int, prices: tuple[str, str, str, str]) -> None:
        raw_prices[ts] = prices

    async with bars_reader.build_bars_client() as client:
        minutes_by_time = {}
        for cursor in range(fetch_start, fetch_end, _MINUTE_PAGE * MINUTE_MS):
            stop = min(cursor + _MINUTE_PAGE * MINUTE_MS, fetch_end)
            rows = await bars_reader.fetch_1m_minute_bars(
                client,
                "BTCUSDT",
                limit=_MINUTE_PAGE,
                start_time_ms=cursor,
                end_time_ms=stop - 1,
                raw_price_sink=keep_prices,
            )
            minutes_by_time.update(
                {row.ts: row for row in rows if cursor <= row.ts < stop}
            )
    minute_bars = tuple(minutes_by_time[ts] for ts in sorted(minutes_by_time))
    complete_closes = {
        bar.close_ts for bar in bars_reader.build_complete_4h(minute_bars)
    }
    available_closes = tuple(
        close_ts
        for close_ts in close_times
        if set(required_close_times(close_ts, SEAL_LOOKBACK_DAYS)) <= complete_closes
    )
    unavailable = [
        datetime.fromtimestamp(close_ts / 1000, tz=UTC)
        for close_ts in close_times
        if close_ts not in available_closes
    ]
    signals = evaluate_at_signals(minute_bars, available_closes, raw_prices)
    return signals, unavailable


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    from app.core.cli import setup_logging_and_sentry
    from app.core.db import engine

    setup_logging_and_sentry(service_name="compare-tradingview-signals")

    async def run() -> int:
        try:
            alerts, duplicates = await _read_alerts(engine, args.start_at, args.end_at)
            signals, unavailable_closes = await _read_at_signals(
                args.start_at, args.end_at
            )
        except Exception as exc:  # noqa: BLE001 - report only the exception class
            print(
                json.dumps({"status": "unavailable", "error_class": type(exc).__name__})
            )
            return 1
        finally:
            await engine.dispose()
        report = compare_signals(
            alerts, signals, duplicates, unavailable_closes=unavailable_closes
        )
        report["window"] = {"from": args.start_at, "to": args.end_at}
        print(json.dumps(report, sort_keys=True, default=str))
        return 0

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
