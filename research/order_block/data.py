"""One symbol's closed 1h/4h bars and its dense 1-minute grid (hk 8862).

The 1h/4h bars come from the hk 8846 builder (``research.fib_reaction.bars``):
a bar is complete only when every minute of it is present. The dense 1m arrays are
read from the same archive read and are NaN where a minute is missing, so a trade
simulated on them can never run across a hole (candidates whose life contains a
missing minute are cut before any outcome is computed).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from research.binance_archive.reader import read_klines_1m
from research.fib_reaction import config as FC
from research.fib_reaction.bars import BarSeries, aggregate, epoch

from . import config as C


@dataclass(frozen=True)
class Minutes:
    """Dense 1m OHLC on ``[t0, t0 + 60 n)``; NaN where a minute is absent."""

    t0: int
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray

    def __len__(self) -> int:
        return len(self.o)

    def view(self, sign: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """``(o, hi, lo, c)`` in the trade's direction: a short is mirrored (p -> -p)."""

        if sign > 0:
            return self.o, self.h, self.lo, self.c
        return -self.o, -self.lo, -self.h, -self.c


def dense_minutes(frame: pd.DataFrame, lo_t: int, hi_t: int) -> Minutes:
    n = (hi_t - lo_t) // 60
    arrs = {k: np.full(n, np.nan) for k in ("o", "h", "lo", "c")}
    if len(frame):
        seconds = (frame["open_time"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(
            seconds=1
        )
        ts = np.asarray(seconds, dtype=np.int64)
        keep = (ts >= lo_t) & (ts < hi_t)
        sub = frame.loc[keep]
        idx = (ts[keep] - lo_t) // 60
        for key, col in (("o", "open"), ("h", "high"), ("lo", "low"), ("c", "close")):
            arrs[key][idx] = sub[col].astype(float).to_numpy()
    return Minutes(lo_t, arrs["o"], arrs["h"], arrs["lo"], arrs["c"])


def load_symbol(
    root: Path, symbol: str, start: str, end: str
) -> tuple[dict[str, BarSeries], Minutes]:
    """Bars of ``[start - warm-up, end)`` for every timeframe plus the dense 1m grid."""

    w_start, w_end = epoch(start), epoch(end)
    lo_t = w_start - C.WARMUP_DAYS * 86400
    cache = _cache_path(root, symbol, lo_t, w_end)
    cached = _read_cache(cache)
    frame = None
    if cached is None:
        frame = read_klines_1m(
            root,
            symbol,
            pd.Timestamp(lo_t, unit="s", tz="UTC"),
            pd.Timestamp(w_end, unit="s", tz="UTC"),
        )
        minutes = dense_minutes(frame, lo_t, w_end)
    else:
        minutes = Minutes(lo_t, *(cached[f"m_{k}"] for k in ("o", "h", "lo", "c")))
    series: dict[str, BarSeries] = {}
    fresh: dict[str, np.ndarray] = {}
    if cached is None:
        fresh.update({f"m_{k}": getattr(minutes, k) for k in ("o", "h", "lo", "c")})
    for tf, mins in C.TIMEFRAMES.items():
        if cached is not None:
            parts = {k: cached[f"{tf}_{k}"] for k in ("ok", "o", "h", "lo", "c")}
        else:
            parts = aggregate(frame, mins, lo_t, w_end)
            fresh.update({f"{tf}_{k}": v for k, v in parts.items()})
        series[tf] = BarSeries(
            symbol=symbol,
            tf=tf,
            minutes=mins,
            t0=lo_t,
            ok=parts["ok"],
            o=parts["o"],
            h=parts["h"],
            lo=parts["lo"],
            c=parts["c"],
            window_start=w_start,
            window_end=w_end,
        )
    if fresh:
        _write_cache(cache, fresh)
    return series, minutes


def _cache_path(root: Path, symbol: str, lo_t: int, hi_t: int) -> Path:
    """Derived-array cache keyed by the archive records and this file's code."""

    records = []
    manifest = root / "binance" / "manifest.jsonl"
    for line in manifest.read_text().splitlines():
        row = json.loads(line)
        if row.get("kind") == "klines_1m" and row.get("symbol") == symbol:
            records.append((row["period"], row["sha256"]))
    code = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    key = hashlib.sha256(
        json.dumps(
            [
                sorted(records),
                lo_t,
                hi_t,
                code,
                sorted(C.TIMEFRAMES.items()),
                FC.WARMUP_DAYS,
            ]
        ).encode()
    ).hexdigest()[:24]
    return root / "derived" / f"ob-{symbol}-{key}.npz"


def _read_cache(path: Path) -> dict[str, np.ndarray] | None:
    if not path.exists():
        return None
    with np.load(path) as z:
        return {k: z[k] for k in z.files}


def _write_cache(path: Path, arrays: dict[str, np.ndarray]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, **arrays)
    tmp.replace(path)
