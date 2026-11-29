"""Load the aligned USD-M hourly panel from the checksum-verified archive.

Fails closed: a missing hour, a funding gap, a non-positive price or a window
that reaches the sealed 2025+ corpus stops the run. Nothing is filled.
Trade-price klines, mark-price klines and funding are kept as separate arrays.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from research.binance_archive.reader import (
    read_um_funding,
    read_um_klines_1h,
    read_um_mark_klines_1h,
)

from .constants import (
    FUNDING_MAX_GAP_HOURS,
    FUNDING_SNAP_TOLERANCE_MS,
    HOUR_MS,
    SYMBOLS,
    VERIFIED_WINDOW_START,
    WINDOW_END_EXCLUSIVE,
)

_EPOCH = pd.Timestamp(0, tz="UTC")


class DataGap(RuntimeError):
    """A required archive series is incomplete; the run is unverified."""


class SealedWindowRefused(ValueError):
    """The requested window reaches the sealed 2025+ corpus."""


def refuse_sealed(end: date) -> None:
    if end > WINDOW_END_EXCLUSIVE:
        raise SealedWindowRefused(
            f"window end {end.isoformat()} is past the sealed boundary "
            f"{WINDOW_END_EXCLUSIVE.isoformat()}; this exploration never reads 2025+"
        )


def _ms(values: pd.Series) -> np.ndarray:
    return (
        ((values - _EPOCH) // pd.Timedelta(milliseconds=1)).astype("int64").to_numpy()
    )


def expected_hours(start: date, end: date) -> np.ndarray:
    start_ms = int(pd.Timestamp(start, tz="UTC").value // 1_000_000)
    end_ms = int(pd.Timestamp(end, tz="UTC").value // 1_000_000)
    return np.arange(start_ms, end_ms, HOUR_MS, dtype=np.int64)


def _require_hourly(
    frame: pd.DataFrame, expected: np.ndarray, label: str
) -> np.ndarray:
    if frame.empty:
        raise DataGap(f"{label}: no rows in the window")
    ms = _ms(frame["open_time"])
    if len(ms) != len(expected) or not np.array_equal(ms, expected):
        have = set(ms.tolist())
        missing = [int(x) for x in expected.tolist() if x not in have]
        raise DataGap(
            f"{label}: {len(missing)} missing hourly bars of {len(expected)}"
            + (f", first missing ms={missing[0]}" if missing else "")
        )
    return ms


def _ohlc(frame: pd.DataFrame, column: str, label: str) -> np.ndarray:
    values = frame[column].astype("float64").to_numpy()
    if not np.all(np.isfinite(values)) or np.any(values <= 0):
        raise DataGap(f"{label}: non-positive or non-finite {column}")
    return values


def _funding_array(frame: pd.DataFrame, expected: np.ndarray, label: str) -> np.ndarray:
    rates = np.full(len(expected), np.nan)
    if frame.empty:
        raise DataGap(f"{label}: no funding settlements in the window")
    raw = _ms(frame["calc_time"])
    snapped = np.round(raw / HOUR_MS).astype(np.int64) * HOUR_MS
    if np.any(np.abs(raw - snapped) > FUNDING_SNAP_TOLERANCE_MS):
        raise DataGap(f"{label}: funding calc_time not within 1s of an hour boundary")
    ms = snapped
    max_gap = FUNDING_MAX_GAP_HOURS * HOUR_MS
    if ms[0] - expected[0] > max_gap or expected[-1] - ms[-1] > max_gap:
        raise DataGap(f"{label}: funding series starts or ends too late")
    if np.any(np.diff(ms) > max_gap):
        raise DataGap(f"{label}: funding gap longer than {FUNDING_MAX_GAP_HOURS}h")
    index = (ms - expected[0]) // HOUR_MS
    if np.any(index < 0) or np.any(index >= len(expected)):
        raise DataGap(f"{label}: funding outside the hourly grid")
    rates[index] = frame["last_funding_rate"].astype("float64").to_numpy()
    if not np.all(np.isfinite(rates[index])):
        raise DataGap(f"{label}: non-finite funding rate")
    return rates


@dataclass(frozen=True)
class SymbolSeries:
    symbol: str
    trade_open: np.ndarray
    trade_high: np.ndarray
    trade_low: np.ndarray
    trade_close: np.ndarray
    mark_open: np.ndarray
    mark_close: np.ndarray
    #: Per hour: the settlement rate at that hour, NaN when no settlement.
    funding_rate: np.ndarray


@dataclass(frozen=True)
class Panel:
    start: date
    hours_ms: np.ndarray
    series: dict[str, SymbolSeries]
    provenance: list[dict[str, object]]

    @property
    def days(self) -> int:
        return len(self.hours_ms) // 24


def _provenance(
    root: Path, symbols: tuple[str, ...], start: date, end: date
) -> list[dict[str, object]]:
    manifest = root / "binance" / "manifest.jsonl"
    kinds = {"um_klines_1h", "um_markPriceKlines_1h", "fundingRate"}
    records: list[dict[str, object]] = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(row, dict)
            and row.get("kind") in kinds
            and row.get("symbol") in symbols
            and str(row.get("period", "")) <= end.strftime("%Y-%m")
            and str(row.get("period", "")) >= start.strftime("%Y-%m")
        ):
            records.append(
                {
                    "kind": row["kind"],
                    "symbol": row["symbol"],
                    "period": row["period"],
                    "sha256": row["sha256"],
                    "url": row["url"],
                }
            )
    return sorted(
        records, key=lambda r: (str(r["kind"]), str(r["symbol"]), str(r["period"]))
    )


def load_panel(
    root: Path,
    *,
    symbols: tuple[str, ...] = SYMBOLS,
    start: date = VERIFIED_WINDOW_START,
    end: date = WINDOW_END_EXCLUSIVE,
) -> Panel:
    refuse_sealed(end)
    if start >= end:
        raise ValueError("start must be before end")
    expected = expected_hours(start, end)
    start_ts = pd.Timestamp(start, tz="UTC")
    end_ts = pd.Timestamp(end, tz="UTC")
    series: dict[str, SymbolSeries] = {}
    for symbol in symbols:
        klines = read_um_klines_1h(root, symbol, start_ts, end_ts)
        _require_hourly(klines, expected, f"{symbol} trade klines")
        mark = read_um_mark_klines_1h(root, symbol, start_ts, end_ts)
        _require_hourly(mark, expected, f"{symbol} mark klines")
        funding = read_um_funding(root, symbol, start_ts, end_ts)
        series[symbol] = SymbolSeries(
            symbol=symbol,
            trade_open=_ohlc(klines, "open", f"{symbol} trade"),
            trade_high=_ohlc(klines, "high", f"{symbol} trade"),
            trade_low=_ohlc(klines, "low", f"{symbol} trade"),
            trade_close=_ohlc(klines, "close", f"{symbol} trade"),
            mark_open=_ohlc(mark, "open", f"{symbol} mark"),
            mark_close=_ohlc(mark, "close", f"{symbol} mark"),
            funding_rate=_funding_array(funding, expected, f"{symbol} funding"),
        )
    return Panel(
        start=start,
        hours_ms=expected,
        series=series,
        provenance=_provenance(root, symbols, start, end),
    )
