"""Dense minute and 15-minute panels from the hashed candle files (hk 8590).

The 15-minute signal bars are built from the 1-minute candles: open = first
minute's open, close = last minute's close, high/low = extremes, volume = sum.
A 15-minute slot with no 1-minute candle has no bar (NaN), exactly as Upbit
creates no candle for a slot without trades; nothing is filled. Every indicator
below reads only slots that have *closed* at the decision time.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from . import config as C

MINUTE = 60
SLOT = C.SIGNAL_MINUTES * MINUTE
_EPOCH0 = pd.Timestamp("1970-01-01", tz="UTC")


class DatasetError(RuntimeError):
    pass


def _epoch(series: pd.Series) -> np.ndarray:
    stamps = pd.to_datetime(series, format="%Y-%m-%dT%H:%M:%S", utc=True)
    return ((stamps - _EPOCH0) // pd.Timedelta(seconds=1)).to_numpy(dtype=np.int64)


def read_minutes(path: Path) -> pd.DataFrame:
    raw = path.read_bytes()
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        frame = pd.read_csv(gz, dtype=str)
    return frame


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class Panel:
    """One market on a dense 1-minute grid and a dense 15-minute slot grid."""

    market: str
    t0: int  # epoch seconds of minute 0 and slot 0 (aligned to a slot start)
    m_open: np.ndarray
    m_high: np.ndarray
    m_low: np.ndarray
    m_close: np.ndarray
    s_open: np.ndarray
    s_high: np.ndarray
    s_low: np.ndarray
    s_close: np.ndarray
    s_count: np.ndarray  # number of 1-minute candles inside the slot
    atr: np.ndarray  # Wilder ATR(14) on 15-minute bars, NaN until seeded
    atr_base: np.ndarray  # median ATR over the previous ATR_BASE_LOOKBACK slots

    @property
    def n_slots(self) -> int:
        return len(self.s_close)

    @property
    def n_minutes(self) -> int:
        return len(self.m_close)

    def slot_start(self, slot: int) -> int:
        return self.t0 + slot * SLOT

    def slot_end(self, slot: int) -> int:
        return self.t0 + (slot + 1) * SLOT

    def slot_of(self, epoch: int) -> int:
        return (epoch - self.t0) // SLOT

    def minute_of(self, epoch: int) -> int:
        return (epoch - self.t0) // MINUTE


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Wilder ATR(14) over the *present* bars; NaN slots carry the last value.

    The true range of a bar uses the previous *present* bar's close. The seed is
    the plain mean of the first 14 true ranges. A slot without a bar reports NaN
    (the value is not used to decide anything at that slot).
    """

    n = len(close)
    out = np.full(n, np.nan)
    period = C.ATR_PERIOD
    prev_close = np.nan
    trs: list[float] = []
    atr = np.nan
    for i in range(n):
        if np.isnan(close[i]):
            continue
        if np.isnan(prev_close):
            tr = high[i] - low[i]
        else:
            tr = max(
                high[i] - low[i], abs(high[i] - prev_close), abs(low[i] - prev_close)
            )
        prev_close = close[i]
        if np.isnan(atr):
            trs.append(tr)
            if len(trs) == period:
                atr = float(np.mean(trs))
                out[i] = atr
        else:
            atr = (atr * (period - 1) + tr) / period
            out[i] = atr
    return out


def atr_baseline(atr: np.ndarray) -> np.ndarray:
    """Median ATR over the previous ``ATR_BASE_LOOKBACK`` slots (excl. current)."""

    series = pd.Series(atr)
    base = series.rolling(C.ATR_BASE_LOOKBACK, min_periods=C.ATR_BASE_MIN).median()
    return base.shift(1).to_numpy()


def build_panel(
    market: str,
    minute_epochs: np.ndarray,
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    *,
    t0: int | None = None,
    end_epoch: int | None = None,
) -> Panel:
    """Build a panel from present minute candles (ascending epochs)."""

    if len(minute_epochs) == 0:
        raise DatasetError(f"{market}: no candles")
    if np.any(np.diff(minute_epochs) <= 0):
        raise DatasetError(f"{market}: candle times are not strictly increasing")
    first = int(minute_epochs[0])
    start = (first // SLOT) * SLOT if t0 is None else t0
    last = int(minute_epochs[-1])
    stop = ((last // SLOT) + 1) * SLOT if end_epoch is None else end_epoch
    if (stop - start) % SLOT or (start % MINUTE):
        raise DatasetError(f"{market}: window is not slot aligned")
    n_min = (stop - start) // MINUTE
    n_slot = n_min // C.SIGNAL_MINUTES
    idx = (minute_epochs - start) // MINUTE
    keep = (idx >= 0) & (idx < n_min)
    idx = idx[keep]
    m_o = np.full(n_min, np.nan)
    m_h = np.full(n_min, np.nan)
    m_l = np.full(n_min, np.nan)
    m_c = np.full(n_min, np.nan)
    m_o[idx], m_h[idx], m_l[idx], m_c[idx] = o[keep], h[keep], low[keep], c[keep]

    grid_o = m_o.reshape(n_slot, C.SIGNAL_MINUTES)
    grid_h = m_h.reshape(n_slot, C.SIGNAL_MINUTES)
    grid_l = m_l.reshape(n_slot, C.SIGNAL_MINUTES)
    grid_c = m_c.reshape(n_slot, C.SIGNAL_MINUTES)
    present = ~np.isnan(grid_c)
    count = present.sum(axis=1)
    s_o = np.full(n_slot, np.nan)
    s_h = np.full(n_slot, np.nan)
    s_l = np.full(n_slot, np.nan)
    s_c = np.full(n_slot, np.nan)
    rows = np.nonzero(count > 0)[0]
    if len(rows):
        first_pos = present[rows].argmax(axis=1)
        last_pos = C.SIGNAL_MINUTES - 1 - present[rows][:, ::-1].argmax(axis=1)
        s_o[rows] = grid_o[rows, first_pos]
        s_c[rows] = grid_c[rows, last_pos]
        s_h[rows] = np.nanmax(grid_h[rows], axis=1)
        s_l[rows] = np.nanmin(grid_l[rows], axis=1)
    atr = wilder_atr(s_h, s_l, s_c)
    return Panel(
        market=market,
        t0=start,
        m_open=m_o,
        m_high=m_h,
        m_low=m_l,
        m_close=m_c,
        s_open=s_o,
        s_high=s_h,
        s_low=s_l,
        s_close=s_c,
        s_count=count.astype(np.int64),
        atr=atr,
        atr_base=atr_baseline(atr),
    )


def load_panels(
    root: Path, markets: list[str], *, verify: bool = True
) -> dict[str, Panel]:
    """Load hashed 1-minute files; refuse a file whose hash differs from the manifest."""

    manifest = json.loads((root / "manifest.json").read_text())
    window = manifest["window"]
    start = int(pd.Timestamp(window["start_utc"]).tz_convert("UTC").timestamp())
    end = int(pd.Timestamp(window["end_exclusive_utc"]).tz_convert("UTC").timestamp())
    if end > int(pd.Timestamp(C.DATA_END).timestamp()):
        raise DatasetError(
            "the performance dataset must end by KST 2026-12-05 00:00; "
            "bars of the event day are only read by the reproduction loader"
        )
    panels: dict[str, Panel] = {}
    for market in markets:
        entry = manifest["markets"].get(market)
        if entry is None:
            raise DatasetError(f"{market}: not in manifest")
        path = root / entry["file"]
        if verify and file_sha256(path) != entry["sha256"]:
            raise DatasetError(f"{market}: file hash differs from the manifest")
        frame = read_minutes(path)
        if len(frame) != entry["rows"]:
            raise DatasetError(f"{market}: row count differs from the manifest")
        epochs = _epoch(frame["time_utc"])
        arr = {
            k: frame[k].astype(float).to_numpy()
            for k in ("open", "high", "low", "close")
        }
        panels[market] = build_panel(
            market,
            epochs,
            arr["open"],
            arr["high"],
            arr["low"],
            arr["close"],
            t0=(start // SLOT) * SLOT,
            end_epoch=end,
        )
    return panels
