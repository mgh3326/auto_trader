"""The ladder trade of one candidate, resolved on 1-minute bars (hk 8862).

Long space throughout (a short is mirrored). Orders rest from the minute the
engulfing bar closes for ``EXPIRY_BARS`` bars. Ladder 25% top / 25% mid / 50% bottom
of the box, stop at the wick end (below every level, so a stop-out means all three
rungs were filled), first target T1 = the last confirmed swing high. On T1 half of
what is filled is sold, the stop moves to the filled average and the unfilled rungs
are cancelled; the rest leaves at T2 = average + ``T2_MULT`` x (T1 - average), at the
stop (the average) or at the expiry close.

Order inside a minute is unknown; every unknown is settled against the trade and
counted (``amb_*``):

* a limit buy fills at ``min(level, open)`` on the first minute whose low reaches it;
* a target is credited only from the minute *after* the first fill, never on it;
* a minute that reaches both the stop and a target is a stop;
* after T1 a minute that also reaches the new stop (the average) is a stop;
* a stop fills at ``min(stop, open)``, T1/T2 at ``max(target, open)``.
"""

from __future__ import annotations

import numpy as np

from . import config as C

INF = 1 << 60
WEIGHTS = tuple(w for _, w in C.LADDER)


def _first(mask: np.ndarray) -> int:
    return int(np.argmax(mask)) if mask.any() else INF


def simulate(view, cand, start: int, minutes: int) -> dict:
    """Outcome of one candidate. ``view`` = ``Minutes.view(sign)``; ``start`` = first minute."""

    mo, mh, ml, mc = view
    size = C.EXPIRY_BARS * minutes
    o, h, lo, c = (a[start : start + size] for a in (mo, mh, ml, mc))
    if len(c) != size or not np.isfinite(c).all() or not np.isfinite(lo).all():
        return {"status": "gap_minutes"}
    levels = (cand.top, cand.mid, cand.bottom)
    risk = cand.risk
    first = [_first(lo <= lv) for lv in levels]
    out = {
        "status": "ok",
        "retest": first[0] < INF,
        "deepest": 0,
        "stopped": False,
        "t1": False,
        "exit": "unfilled",
        "gross_R": 0.0,
        "net_R": 0.0,
        "amb_fill_stop": False,
        "amb_fill_target": False,
        "amb_stop_target": False,
        "amb_t1_stop": False,
    }
    if first[0] == INF:
        return out
    out["amb_fill_target"] = bool(h[first[0]] >= cand.t1)
    stop_i = _first(lo <= cand.stop)
    t1_i = INF
    if first[0] + 1 < size:
        t1_i = _first(h[first[0] + 1 :] >= cand.t1)
        t1_i = t1_i + first[0] + 1 if t1_i < INF else INF
    fills = [
        (w, min(lv, float(o[f])))
        for w, lv, f in zip(WEIGHTS, levels, first, strict=True)
        if f < INF
    ]
    exits: list[tuple[float, float]] = []  # (qty, price)
    if stop_i < INF and stop_i <= t1_i:
        # a stop below every rung: all rungs are filled by then
        out["stopped"], out["exit"] = True, "stopped"
        out["amb_fill_stop"] = stop_i == first[2]
        out["amb_stop_target"] = stop_i == t1_i
        exits.append((1.0, min(cand.stop, float(o[stop_i]))))
    elif t1_i < INF:
        taken = [
            (w, min(lv, float(o[f])))
            for w, lv, f in zip(WEIGHTS, levels, first, strict=True)
            if f < t1_i
        ]
        q1 = sum(w for w, _ in taken)
        avg = sum(w * p for w, p in taken) / q1
        fills = taken
        out["t1"] = True
        exits.append((q1 / 2, max(cand.t1, float(o[t1_i]))))
        t2 = avg + C.T2_MULT * (cand.t1 - avg)
        stop_after = _first(lo[t1_i:] <= avg)  # relative to t1_i; 0 = the same minute
        t2_after = _first(h[t1_i:] >= t2)
        end = size - 1 - t1_i
        rest = q1 / 2
        if stop_after == 0:
            out["amb_t1_stop"] = True
        if stop_after <= t2_after and stop_after < INF:
            m = t1_i + stop_after
            price = avg if stop_after == 0 else min(avg, float(o[m]))
            out["exit"] = "t1_be"
        elif t2_after < INF:
            m = t1_i + t2_after
            price = t2 if t2_after == 0 else max(t2, float(o[m]))
            out["exit"] = "t1_t2"
        else:
            price = float(c[t1_i + end])
            out["exit"] = "t1_expiry"
        exits.append((rest, price))
    else:
        out["exit"] = "expiry_open"
        exits.append((sum(w for w, _ in fills), float(c[-1])))
    out["deepest"] = len(fills)  # rungs actually filled (rungs after T1 are cancelled)
    spent = sum(w * p for w, p in fills)
    gross = sum(q * p for q, p in exits) - spent
    fees = C.FEE_PER_SIDE * (
        sum(w * abs(p) for w, p in fills) + sum(q * abs(p) for q, p in exits)
    )
    out["gross_R"] = gross / risk
    out["net_R"] = (gross - fees) / risk
    return out


def rule_state(bars, cand) -> str:
    """The board's bar-level state of the box over its life (hk 8861 ``walkOrderBlock``).

    ``bars`` = long-space ``(o, hi, lo, c)`` of the timeframe bars. A bar that closes
    below the box bottom while no earlier bar touched it invalidates the box (even
    if that same bar passed through it); otherwise the stop, otherwise the expiry.
    """

    _, _, lo, c = bars
    a, b = cand.formed_i + 1, cand.formed_i + C.EXPIRY_BARS + 1
    lo, c = lo[a:b], c[a:b]
    kc = _first(c < cand.bottom)
    kt = _first(lo <= cand.top)
    ks = _first(lo <= cand.stop)
    if kc < INF and (kt == INF or kc <= kt):
        return "invalidated"
    if ks < INF:
        return "stopped"
    return "expired_touched" if kt < INF else "expired_untouched"
