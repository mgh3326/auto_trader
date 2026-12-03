"""Outcome scoring: next-open entry, unfilled, D+k net, first touch, MFE/MAE.

Close-to-close fields (entry, ``d1/d5/d20``) and OHLC-triggered fields
(``touch``, ``mfe``, ``mae``) are scored side by side but reported apart: the
corpus drops tradeable-rounding sessions (``invalid_ohlc``), a directional
loss of strong up-days, so any target/stop/high/low logic is biased.

Nothing is read past ``e_end`` (the split's last session). A window that is
not complete by then is ``in_window``; an unknown bar is ``unknown``, never a
miss. A same-bar target+stop is ``unresolved`` (the corpus has no minutes).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from research.kr_boosting.panel import (
    NAT,
    STATE_INVALID,
    STATE_NO_TRADE,
    STATE_VALID,
    Panel,
    kst_us,
)
from research.kr_swing.config import (
    ENTRY_CAP,
    HORIZONS,
    ROUND_TRIP_COST,
    STOP,
    TARGET,
    WINDOW,
)

NAN = float("nan")


def _entry(panel: Panel, i: int, j: int, e_end: int) -> tuple[str, str, float]:
    """(status, reason, entry price) for a signal at session ``j``."""
    n = j + 1
    if n > e_end:
        return "in_window_before_entry", "next_session_after_split_end", NAN
    if panel.last_idx[i] < n:
        return "no_entry_bar", "listing_ended", NAN
    state = int(panel.state[i, n])
    if state != STATE_VALID:
        reason = {
            STATE_NO_TRADE: "no_trade",
            STATE_INVALID: "invalid_ohlc",
        }.get(state, "absent_session")
        return "no_entry_bar", reason, NAN
    price = float(panel.open[i, n])
    if not price > 0:
        return "no_entry_bar", "bad_open", NAN
    if price > round(ENTRY_CAP * float(panel.close[i, j]), 6):
        return "unfilled", "gap_above_cap", price
    return "entered", "", price


def _ended_by(panel: Panel, i: int, e_end: int, upto: int) -> bool:
    """The listing's end is observable at session ``min(upto, e_end)``.

    The export puts the terminal flag on the last membership row, but it is only
    knowable once ``terminal_available_at`` has passed; compare it with the
    publish time (16:00 KST) of the earlier of the metric horizon and the split
    cutoff, so nothing after the cutoff is used.
    """
    if int(panel.last_idx[i]) > e_end or int(panel.terminal_idx[i]) < 0:
        return False
    at = int(panel.terminal_available_at[i])
    if at == NAT:
        return False
    return at <= kst_us(panel.calendar[min(upto, e_end)], 16, 0)


def _settle_close(panel: Panel, i: int, first: int, last: int) -> float:
    """Last known close at or before ``last`` (>= ``first``): a delisting settles
    at the last close. The payout is an assumption, not a recorded amount."""
    for s in range(last, first - 1, -1):
        c = panel.close[i, s]
        if np.isfinite(c):
            return float(c)
    return NAN


def _horizon(
    panel: Panel, i: int, n: int, j: int, k: int, entry: float, e_end: int
) -> tuple[float, str]:
    idx = j + k
    last_avail = min(e_end, int(panel.last_idx[i]))
    if idx <= last_avail:
        c = float(panel.close[i, idx])
        if not math.isfinite(c):
            return NAN, "unknown_close"
        return c / entry - 1 - ROUND_TRIP_COST, "complete"
    if _ended_by(panel, i, e_end, idx):
        c = _settle_close(panel, i, n, int(panel.last_idx[i]))
        if not math.isfinite(c):
            return NAN, "unknown_close"
        return c / entry - 1 - ROUND_TRIP_COST, "terminal_settled"
    return NAN, "in_window"


def _touch(
    panel: Panel, i: int, n: int, j: int, entry: float, e_end: int
) -> dict[str, Any]:
    last_avail = min(e_end, int(panel.last_idx[i]))
    end = min(j + WINDOW, last_avail)
    highs = panel.high[i, n : end + 1]
    lows = panel.low[i, n : end + 1]
    known = np.isfinite(highs) & np.isfinite(lows)
    # Prices are integer KRW, so a touch exactly at +10% is common: round the
    # float thresholds so 11000 vs 10000 * 1.1 is not decided by float error.
    target, stop = round(entry * (1 + TARGET), 6), round(entry * (1 - STOP), 6)
    with np.errstate(invalid="ignore"):
        hit_t = known & (highs >= target)
        hit_s = known & (lows <= stop)
    hit = hit_t | hit_s
    if j + WINDOW <= last_avail:
        window_state = "complete"
    elif _ended_by(panel, i, e_end, j + WINDOW):
        window_state = "ended"
    else:
        window_state = "in_window"
    unknown_bars = int((~known).sum())
    out: dict[str, Any] = {
        "window_state": window_state,
        "unknown_bars": unknown_bars,
        "mfe": NAN,
        "mae": NAN,
    }
    if hit.any():
        first = int(np.argmax(hit))
        if not known[:first].all():
            out["touch"] = "unknown"
        elif hit_t[first] and hit_s[first]:
            out["touch"] = "unresolved"
        else:
            out["touch"] = "target" if hit_t[first] else "stop"
    elif unknown_bars:
        out["touch"] = "unknown"
    else:
        out["touch"] = {"complete": "none", "ended": "ended_no_touch"}.get(
            window_state, "pending"
        )
    if window_state == "complete" and unknown_bars == 0:
        out["mfe"] = float(np.max(highs)) / entry - 1
        out["mae"] = float(np.min(lows)) / entry - 1
    return out


def score_signal(panel: Panel, i: int, j: int, e_end: int) -> dict[str, Any]:
    status, reason, entry = _entry(panel, i, j, e_end)
    row: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "entry": entry,
        "close_signal": float(panel.close[i, j]),
    }
    for k in HORIZONS:
        row[f"d{k}"] = NAN
        row[f"d{k}_state"] = "no_entry"
    row.update(
        touch="no_entry", window_state="no_entry", unknown_bars=0, mfe=NAN, mae=NAN
    )
    if status != "entered":
        return row
    n = j + 1
    for k in HORIZONS:
        row[f"d{k}"], row[f"d{k}_state"] = _horizon(panel, i, n, j, k, entry, e_end)
    row.update(_touch(panel, i, n, j, entry, e_end))
    return row
