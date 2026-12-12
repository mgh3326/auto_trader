"""Closed UTC 1h / 4h bars from the Binance 1-minute archive (hk 8846).

A bar is complete only when every one of its minutes is present once. A missing
minute makes the whole bar unknown (never filled, never zero); the series is cut
into *segments* of consecutive complete bars and nothing is built across a cut.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from research.binance_archive.reader import read_klines_1m

from . import config as C


@dataclass(frozen=True)
class BarSeries:
    """A dense grid of bars; ``ok[i]`` is False where a bar is missing/incomplete."""

    symbol: str
    tf: str
    minutes: int
    t0: int  # epoch seconds of bar 0's start
    ok: np.ndarray  # bool
    o: np.ndarray
    h: np.ndarray
    lo: np.ndarray
    c: np.ndarray
    window_start: int  # epoch seconds: events are counted from here
    window_end: int  # epoch seconds, exclusive

    def __len__(self) -> int:
        return len(self.ok)

    def start(self, i: int) -> int:
        return self.t0 + i * self.minutes * 60

    def end(self, i: int) -> int:
        return self.start(i) + self.minutes * 60

    def segments(self) -> list[tuple[int, int]]:
        """Maximal runs ``[a, b)`` of consecutive complete bars."""

        out: list[tuple[int, int]] = []
        a: int | None = None
        for i, good in enumerate(self.ok):
            if good and a is None:
                a = i
            elif not good and a is not None:
                out.append((a, i))
                a = None
        if a is not None:
            out.append((a, len(self.ok)))
        return out


def epoch(day: str) -> int:
    return int(pd.Timestamp(day, tz="UTC").timestamp())


def aggregate(frame: pd.DataFrame, minutes: int, lo_t: int, hi_t: int) -> dict:
    """Aggregate 1m rows to ``minutes`` bars on the UTC grid ``[lo_t, hi_t)``.

    ``frame`` has ``open_time`` (UTC) and string/float OHLC columns. Returns the
    dense arrays of a :class:`BarSeries`.
    """

    step = minutes * 60
    n = (hi_t - lo_t) // step
    ok = np.zeros(n, dtype=bool)
    arrs = {k: np.full(n, np.nan) for k in ("o", "h", "lo", "c")}
    if len(frame):
        # seconds since the epoch whatever datetime resolution pandas holds
        seconds = (frame["open_time"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(
            seconds=1
        )
        ts = np.asarray(seconds, dtype=np.int64)
        keep = (ts >= lo_t) & (ts < hi_t)
        ts = ts[keep]
        sub = frame.loc[keep]
        o = sub["open"].astype(float).to_numpy()
        h = sub["high"].astype(float).to_numpy()
        lo = sub["low"].astype(float).to_numpy()
        c = sub["close"].astype(float).to_numpy()
        idx = (ts - lo_t) // step
        df = pd.DataFrame({"i": idx, "t": ts, "o": o, "h": h, "lo": lo, "c": c})
        df = df.drop_duplicates(subset="t", keep="last").sort_values("t")
        g = df.groupby("i")
        count = g["t"].count()
        agg = pd.DataFrame(
            {
                "n": count,
                "o": g["o"].first(),
                "h": g["h"].max(),
                "lo": g["lo"].min(),
                "c": g["c"].last(),
            }
        )
        full = agg[agg["n"] == minutes]
        pos = full.index.to_numpy(dtype=np.int64)
        ok[pos] = True
        for k in ("o", "h", "lo", "c"):
            arrs[k][pos] = full[k].to_numpy()
    return {"ok": ok, **arrs}


def load_all_bars(
    root: Path, symbol: str, start: str, end: str, *, warmup_days: int | None = None
) -> dict[str, BarSeries]:
    """Bars of ``[start - warmup, end)`` for every timeframe from one 1m read.

    Events are counted from ``start``; the warm-up only feeds ATR and pivot state.
    """

    warm = C.WARMUP_DAYS if warmup_days is None else warmup_days
    w_start, w_end = epoch(start), epoch(end)
    lo_t = w_start - warm * 86400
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
    out: dict[str, BarSeries] = {}
    new_cache: dict[str, np.ndarray] = {}
    for tf, minutes in C.TIMEFRAMES.items():
        if cached is not None:
            parts = {k: cached[f"{tf}_{k}"] for k in ("ok", "o", "h", "lo", "c")}
        else:
            parts = aggregate(frame, minutes, lo_t, w_end)
            new_cache.update({f"{tf}_{k}": v for k, v in parts.items()})
        out[tf] = BarSeries(
            symbol=symbol,
            tf=tf,
            minutes=minutes,
            t0=lo_t,
            ok=parts["ok"],
            o=parts["o"],
            h=parts["h"],
            lo=parts["lo"],
            c=parts["c"],
            window_start=w_start,
            window_end=w_end,
        )
    if new_cache:
        _write_cache(cache, new_cache)
    return out


def _cache_path(root: Path, symbol: str, lo_t: int, hi_t: int) -> Path:
    """Aggregated bars cache, keyed by the archive records and this file's code."""

    records = []
    manifest = root / "binance" / "manifest.jsonl"
    for line in manifest.read_text().splitlines():
        row = json.loads(line)
        if row.get("kind") == "klines_1m" and row.get("symbol") == symbol:
            records.append((row["period"], row["sha256"]))
    code = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    key = hashlib.sha256(
        json.dumps(
            [sorted(records), lo_t, hi_t, code, sorted(C.TIMEFRAMES.items())]
        ).encode()
    ).hexdigest()[:24]
    return root / "derived" / f"{symbol}-{key}.npz"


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


def series_from_arrays(
    symbol: str,
    tf: str,
    o,
    h,
    lo,
    c,
    *,
    ok=None,
    t0: int = 0,
    window_start: int | None = None,
    window_end: int | None = None,
) -> BarSeries:
    """Build a series from arrays (tests, hand-built bars)."""

    minutes = C.TIMEFRAMES[tf]
    n = len(h)
    return BarSeries(
        symbol=symbol,
        tf=tf,
        minutes=minutes,
        t0=t0,
        ok=np.ones(n, dtype=bool) if ok is None else np.asarray(ok, dtype=bool),
        o=np.asarray(o, dtype=float),
        h=np.asarray(h, dtype=float),
        lo=np.asarray(lo, dtype=float),
        c=np.asarray(c, dtype=float),
        window_start=t0 if window_start is None else window_start,
        window_end=t0 + n * minutes * 60 if window_end is None else window_end,
    )
