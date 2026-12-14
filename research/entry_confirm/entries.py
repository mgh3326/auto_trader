"""Touch entry (arm T) vs bar-close confirmation entry (arm K), one signal at a time (hk 8853).

A *signal* is one level of one leg (``research.fib_reaction`` legs and
``level_of``). The level is the exact price, not a band. Prices are handled in
"long space": a down-leg is mirrored (``p -> -p``, highs and lows swap) so the
same code serves a long at a support and a short at a resistance.

A level is a valid signal when it was not already traded through during the two
bars between the end pivot and the leg's confirmation, and when the whole life of
the trade fits inside the data segment (otherwise the signal is *cut*; this rule
reads no outcome). Valid signals that never trade are unfilled and count as 0 R.

Within the window (``LEVEL_WINDOW_BARS`` bars after the confirmation bar):

* a bar that trades beyond the end pivot first (or in the same bar as the first
  touch) voids the level for both arms;
* the *touch bar* is the first bar whose low reaches the level; a bar that opens
  at or beyond the level is a gap through it and kills the level for both arms;
* **T** has a resting limit at the level and is filled at the level on the touch
  bar. Stop = level - ``T_STOP_ATR`` x ATR, so the risk is that distance;
* **K** acts only on the touch bar: it closes above the level (confirmed) or it
  does not (closed through, K is cancelled for that level for good). A confirmed
  K enters at the *next bar's open*; stop = the touch bar's low - ``K_STOP_PAD_ATR``
  x ATR; if that open is not above the stop the entry is skipped.

After entry both arms use the same management: target = entry + m x risk
(m = 1 and 2), stop-first when one bar reaches both, and a time exit at the close
of the bar ``EXPIRY_BARS`` after the confirmation bar (the same absolute bar for
both arms). T has two fill-bar models: ``Tc`` allows only the stop on the fill bar
(the order of the touch and the high inside that bar is unknown), ``To`` also lets
the target hit on it. Fees are ``FEE_PER_SIDE`` of the traded price on both sides.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from research.fib_reaction.bars import BarSeries
from research.fib_reaction.events import level_of
from research.fib_reaction.legs import Leg

from . import config as C

_BIG = 1 << 30


@dataclass(frozen=True)
class LongBars:
    """A series seen from the trade direction: highs are favourable, lows adverse."""

    sign: int
    o: np.ndarray
    hi: np.ndarray
    lo: np.ndarray
    c: np.ndarray


def long_bars(series: BarSeries, sign: int) -> LongBars:
    if sign > 0:
        return LongBars(1, series.o, series.h, series.lo, series.c)
    return LongBars(-1, -series.o, -series.lo, -series.h, -series.c)


def _manage(
    lb: LongBars,
    entry: float,
    stop: float,
    target: float,
    start: int,
    end: int,
    first_target_ok: bool,
) -> tuple[float, str, float]:
    """Walk bars ``start..end``; returns (exit price, kind, lowest low until exit)."""

    lo = lb.lo[start : end + 1]
    hi = lb.hi[start : end + 1]
    hit_stop = lo <= stop
    hit_tgt = hi >= target
    if not first_target_ok:
        hit_tgt = hit_tgt.copy()
        hit_tgt[0] = False
    i_s = int(np.argmax(hit_stop)) if hit_stop.any() else _BIG
    i_t = int(np.argmax(hit_tgt)) if hit_tgt.any() else _BIG
    if i_s == _BIG and i_t == _BIG:
        return float(lb.c[end]), "time", float(lo.min())
    if i_s <= i_t:  # a bar that reaches both counts as the stop
        return stop, "stop", float(lo[: i_s + 1].min())
    return target, "target", float(lo[: i_t + 1].min())


def _fill(
    lb: LongBars,
    entry: float,
    stop: float,
    atr: float,
    start: int,
    end: int,
    first_target_ok: bool,
    fee: float,
) -> dict[str, float | str]:
    risk = entry - stop
    out: dict[str, float | str] = {"risk_atr": risk / atr}
    for m in C.TARGETS_R:
        price, kind, min_lo = _manage(
            lb, entry, stop, entry + m * risk, start, end, first_target_ok
        )
        gross = price - entry - fee * (abs(entry) + abs(price))
        mae = 1.0 if kind == "stop" else min(max((entry - min_lo) / risk, 0.0), 1.0)
        key = f"{int(m)}"
        out[f"R{key}"] = gross / risk
        out[f"win{key}"] = 1.0 if kind == "target" else 0.0
        out[f"mae{key}"] = mae
        out[f"exit{key}"] = kind
    return out


def evaluate_signal(
    lb: LongBars, leg: Leg, ratio: float, *, fee: float = C.FEE_PER_SIDE
) -> tuple[dict | None, str]:
    """``(row, reason)``; ``row`` is None for a signal that is not valid at all."""

    sign = leg.direction
    if lb.sign != sign:
        raise ValueError("bars were built for the other direction")
    level = sign * level_of(leg, ratio)
    peak = sign * leg.end_price
    atr = leg.atr
    pre = slice(leg.end_i + 1, leg.conf_i + 1)
    if lb.lo[pre].min() <= level:
        return None, "pre_touched"
    expiry = leg.conf_i + C.EXPIRY_BARS
    if expiry >= leg.seg_end:
        return None, "cut"
    first = leg.conf_i + 1
    last = leg.conf_i + C.LEVEL_WINDOW_BARS
    win = slice(first, last + 1)
    touch = lb.lo[win] <= level
    void = lb.hi[win] > peak
    t = first + int(np.argmax(touch)) if touch.any() else None
    v = first + int(np.argmax(void)) if void.any() else None
    row: dict = {}
    for arm in C.ARMS:
        row[f"{arm}_fill"] = 0.0
        row[f"{arm}_risk"] = 0.0
        for m in C.TARGETS_R:
            k = int(m)
            row[f"{arm}{k}_R"] = 0.0
            row[f"{arm}{k}_win"] = 0.0
            row[f"{arm}{k}_mae"] = 0.0
            row[f"{arm}{k}_exit"] = ""
    if v is not None and (t is None or v <= t):
        row["status"] = row["k_status"] = "voided"
        return row, "voided"
    if t is None:
        row["status"] = row["k_status"] = "no_touch"
        return row, "no_touch"
    if lb.o[t] <= level:
        row["status"] = row["k_status"] = "gap_through"
        return row, "gap_through"
    row["status"] = "touched"
    stop_t = level - C.T_STOP_ATR * atr
    for arm, ok in (("Tc", False), ("To", True)):
        res = _fill(lb, level, stop_t, atr, t, expiry, ok, fee)
        _store(row, arm, res)
    # --- K: only the touch bar decides ---------------------------------------
    if lb.c[t] <= level:
        row["k_status"] = "close_through"
        return row, "touched"
    stop_k = float(lb.lo[t]) - C.K_STOP_PAD_ATR * atr
    e = t + 1
    entry = float(lb.o[e])
    if entry <= stop_k:
        row["k_status"] = "gap_stop"
        return row, "touched"
    row["k_status"] = "filled"
    _store(row, "K", _fill(lb, entry, stop_k, atr, e, expiry, True, fee))
    return row, "touched"


def _store(row: dict, arm: str, res: dict) -> None:
    row[f"{arm}_fill"] = 1.0
    row[f"{arm}_risk"] = res["risk_atr"]
    for m in C.TARGETS_R:
        k = int(m)
        row[f"{arm}{k}_R"] = res[f"R{k}"]
        row[f"{arm}{k}_win"] = res[f"win{k}"]
        row[f"{arm}{k}_mae"] = res[f"mae{k}"]
        row[f"{arm}{k}_exit"] = res[f"exit{k}"]
