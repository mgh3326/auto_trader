"""Level entries and reaction / break / none outcomes (hk 8846).

For a leg ``S -> E`` (size ``|E - S|``) and a ratio ``r`` the level is
``E - direction * r * size``: an up-leg retraces down onto a support, a
down-leg retraces up onto a resistance. Everything is measured in the leg's
ATR taken at the end pivot's confirmation bar, so a level is fully known when
the leg is.

*Entry.* The first bar after the confirmation bar whose range reaches the level
band ``level +- BAND_ATR x ATR`` while the band had not been touched before the
leg was known, within ``LEVEL_WINDOW_BARS`` bars, and before any bar trades
beyond the end pivot (that bar extends the leg and voids the untouched levels).
A bar that opens beyond the band (a gap through it) is not an entry.

*Outcome.* ``reaction`` when price moves ``REACT_ATR`` away from the level in the
reversal direction (judged on highs/lows) before a bar closes ``REACT_ATR`` beyond
it; ``break`` for the opposite; ``none`` when neither happens in the following
``HORIZON_BARS`` bars. The entry bar contributes only its close (the order of its
high and low is unknown); a later bar that does both is ``ambiguous``.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

import numpy as np

from . import config as C
from .bars import BarSeries
from .legs import Leg


@dataclass(frozen=True)
class Entry:
    arm: str
    ratio: float
    level: float
    index: int  # entry bar


def level_of(leg: Leg, ratio: float) -> float:
    return leg.end_price - leg.direction * ratio * leg.size


def placebo_ratios(leg_id: str) -> list[float]:
    """Deterministic uniform placebo ratios for one leg (order-independent)."""

    digest = hashlib.sha256(f"{C.PLACEBO_SEED}|{leg_id}".encode()).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))
    return [float(x) for x in rng.uniform(C.PLACEBO_LOW, C.PLACEBO_HIGH, C.PLACEBO_N)]


def arm_ratios(leg: Leg) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = [("F", r) for r in C.FIB]
    out += [("C", r) for r in C.CONTROL]
    out += [("P", r) for r in placebo_ratios(leg.leg_id)]
    return out


def detect_entry(series: BarSeries, leg: Leg, ratio: float) -> tuple[int | None, str]:
    """Entry bar index for one ratio, or ``(None, reason)``."""

    d = leg.direction
    level = level_of(leg, ratio)
    band_lo = level - C.BAND_ATR * leg.atr
    band_hi = level + C.BAND_ATR * leg.atr
    h, lo = series.h, series.lo
    pre = slice(leg.end_i + 1, leg.conf_i + 1)
    # The band was already traded into while the level was still unknown.
    if d > 0 and lo[pre].min() <= band_hi:
        return None, "pre_touched"
    if d < 0 and h[pre].max() >= band_lo:
        return None, "pre_touched"
    first = leg.conf_i + 1
    last = min(leg.conf_i + C.LEVEL_WINDOW_BARS, leg.seg_end - 1)
    if first > last:
        return None, "window_cut"
    sl = slice(first, last + 1)
    if d > 0:
        enter = lo[sl] <= band_hi
        void = h[sl] > leg.end_price
    else:
        enter = h[sl] >= band_lo
        void = lo[sl] < leg.end_price
    e = int(np.argmax(enter)) if enter.any() else None
    v = int(np.argmax(void)) if void.any() else None
    if e is None:
        if v is not None:
            return None, "voided"
        if last < leg.conf_i + C.LEVEL_WINDOW_BARS:
            return None, "window_cut"
        return None, "no_entry"
    if v is not None and v <= e:
        return None, "voided"
    j = first + e
    gap = h[j] < band_lo if d > 0 else lo[j] > band_hi
    if gap:
        return None, "gap_through"
    return j, "entry"


def leg_entries(series: BarSeries, leg: Leg) -> tuple[list[Entry], Counter]:
    """Every entry of a leg across the three arms; no outcome is computed."""

    entries: list[Entry] = []
    skips: Counter = Counter()
    for arm, ratio in arm_ratios(leg):
        j, reason = detect_entry(series, leg, ratio)
        if j is None:
            skips[f"{arm}/{reason}"] += 1
            continue
        entries.append(Entry(arm, ratio, level_of(leg, ratio), j))
        skips[f"{arm}/entry"] += 1
    return entries, skips


def resolve(series: BarSeries, leg: Leg, entry: Entry) -> tuple[str, float] | None:
    """``(outcome, forward_return_atr)`` or ``None`` when the horizon is cut."""

    j, hz, s = entry.index, C.HORIZON_BARS, leg.direction
    if j + hz >= leg.seg_end:
        return None
    level, ra = entry.level, C.REACT_ATR * leg.atr
    away = series.h if s > 0 else series.lo
    close = series.c
    fwd = float(s * (close[j + hz] - level) / leg.atr)
    dev = s * (close[j] - level)
    if dev >= ra:
        return "reaction", fwd
    if dev <= -ra:
        return "break", fwd
    for k in range(j + 1, j + hz + 1):
        up = s * (away[k] - level) >= ra
        dn = s * (close[k] - level) <= -ra
        if up and dn:
            return "ambiguous", fwd
        if up:
            return "reaction", fwd
        if dn:
            return "break", fwd
    return "none", fwd


def _week(epoch_s: int) -> str:
    iso = datetime.fromtimestamp(epoch_s, UTC).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def leg_events(series: BarSeries, leg: Leg) -> tuple[list[dict], Counter]:
    """Resolved events of one leg plus entry/skip counters."""

    entries, skips = leg_entries(series, leg)
    rows: list[dict] = []
    for en in entries:
        res = resolve(series, leg, en)
        if res is None:
            skips[f"{en.arm}/horizon_cut"] += 1
            continue
        outcome, fwd = res
        rows.append(
            {
                "symbol": leg.symbol,
                "tf": leg.tf,
                "leg_id": leg.leg_id,
                "direction": leg.direction,
                "arm": en.arm,
                "ratio": en.ratio,
                "entry_t": series.start(en.index),
                "conf_t": leg.conf_end_t,
                "week": _week(leg.conf_end_t),
                "size_atr": leg.size / leg.atr,
                "outcome": outcome,
                "fwd_atr": fwd,
            }
        )
    return rows, skips
