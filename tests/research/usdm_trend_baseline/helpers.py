"""Synthetic fixtures for the USD-M baseline tests (no network, no real data)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import date
from pathlib import Path

import numpy as np

from research.binance_archive.archive import _append_manifest
from research.usdm_trend_baseline.constants import HOUR_MS
from research.usdm_trend_baseline.data import Panel, SymbolSeries

JAN_2024_MS = 1_704_067_200_000


def zip_bytes(csv_text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("fixture.csv", csv_text)
    return buffer.getvalue()


def publish(root: Path, kind: str, symbol: str, period: str, csv_text: str) -> None:
    path = root / "binance" / kind / symbol / f"{period}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = zip_bytes(csv_text)
    path.write_bytes(body)
    _append_manifest(
        root / "binance" / "manifest.jsonl",
        {
            "url": f"https://data.binance.vision/{kind}/{symbol}/{period}",
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body),
            "rows": None,
            "fetched_at": "2026-11-29T00:00:00+00:00",
            "kind": kind,
            "symbol": symbol,
            "period": period,
            "path": path.relative_to(root).as_posix(),
        },
    )


def kline_csv(hours: int, price: float = 100.0, *, skip: set[int] | None = None) -> str:
    skip = skip or set()
    lines = ["open_time,open,high,low,close,volume,close_time,quote_volume,count,t,u,v"]
    for h in range(hours):
        if h in skip:
            continue
        open_time = JAN_2024_MS + h * HOUR_MS
        lines.append(
            f"{open_time},{price},{price},{price},{price},1,{open_time + HOUR_MS - 1},1,5,0,0,0"
        )
    return "\n".join(lines) + "\n"


def funding_csv(hours_between: int = 8, *, skip_hours: set[int] | None = None) -> str:
    skip_hours = skip_hours or set()
    lines = ["calc_time,funding_interval_hours,last_funding_rate"]
    for h in range(0, 31 * 24, hours_between):
        if h in skip_hours:
            continue
        lines.append(f"{JAN_2024_MS + h * HOUR_MS},8,0.00010000")
    return "\n".join(lines) + "\n"


def make_panel(
    day_prices: np.ndarray,
    *,
    symbol: str = "BTCUSDT",
    lows: dict[int, float] | None = None,
    funding: float | None = None,
) -> Panel:
    """A one-symbol panel with flat hours inside each day.

    ``day_prices[d]`` is the open, high, low, close and mark of every hour of
    day ``d`` unless ``lows`` overrides the low of a given hour index. Mark
    equals trade price so funding tests see the same numbers.
    """
    days = len(day_prices)
    hours = days * 24
    open_ = np.repeat(np.asarray(day_prices, dtype=np.float64), 24)
    high = open_.copy()
    low = open_.copy()
    for hour, value in (lows or {}).items():
        low[hour] = value
    rate = np.full(hours, np.nan)
    if funding is not None:
        rate[:] = funding
    series = SymbolSeries(
        symbol=symbol,
        trade_open=open_,
        trade_high=high,
        trade_low=low,
        trade_close=open_.copy(),
        mark_open=open_.copy(),
        mark_close=open_.copy(),
        funding_rate=rate,
    )
    return Panel(
        start=date(2020, 10, 1),
        hours_ms=JAN_2024_MS + np.arange(hours, dtype=np.int64) * HOUR_MS,
        series={symbol: series},
        provenance=[],
    )


def rising_prices(
    days: int, *, start_day: int = 255, growth: float = 0.01
) -> np.ndarray:
    """Flat at 100 until ``start_day``, then compounding ``growth`` per day."""
    prices = np.full(days, 100.0)
    for d in range(days):
        if d > start_day:
            prices[d] = 100.0 * (1.0 + growth) ** (d - start_day)
    return prices
