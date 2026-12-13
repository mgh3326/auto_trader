"""Counts-only exploration and the frozen minute-resolution experiment."""

from collections import Counter
from dataclasses import dataclass

import numpy as np
import pandas as pd

from research.fib_reaction.bars import BarSeries, epoch
from research.order_block import config as C
from research.order_block import stats
from research.order_block.data import Minutes, load_symbol
from research.order_block.detect import _week, block_flags
from research.order_block.run import ROW_COLUMNS
from research.order_block.sim import simulate

from .detect import CONTACT_STATES, Box, contacts, detect, directional

COST_FLOOR = 3 * (2 * C.FEE_PER_SIDE)


@dataclass(frozen=True)
class Trade:
    top: float
    mid: float
    bottom: float
    stop: float
    risk: float
    t1: float


def target(box: Box, high: np.ndarray, low: np.ndarray) -> float:
    """Use closed bars through the bar before the first fill; never its own high."""

    first = box.formed_i + 1
    last = first + C.EXPIRY_BARS
    touched = np.flatnonzero(low[first:last] <= box.top)
    if touched.size:
        last = first + int(touched[0])
    return float(high[box.formed_i : last].max())


def resolve(
    series: BarSeries,
    view: tuple[np.ndarray, ...],
    minutes: Minutes,
    minute_view: tuple[np.ndarray, ...],
    box: Box,
) -> dict:
    high, low, _ = view
    t1 = target(box, high, low)
    if t1 <= box.top:
        return {"status": "target_not_above_box"}
    trade = Trade(box.top, box.mid, box.bottom, box.stop, box.risk, t1)
    start = (box.confirmed_at - minutes.t0) // 60
    return simulate(minute_view, trade, start, series.minutes)


def overlaps_order_block(series: BarSeries, flags: np.ndarray, box: Box) -> bool:
    """Positive overlap with an OB confirmed within its 48-bar life."""

    start = max(0, box.formed_i - C.EXPIRY_BARS)
    missing = np.flatnonzero(~series.ok[start : box.formed_i])
    if missing.size:
        start += int(missing[-1]) + 1
    for i in np.flatnonzero(flags[start : box.formed_i] != 0) + start:
        top = max(box.sign * series.o[i], box.sign * series.c[i])
        bottom = min(box.sign * series.o[i], box.sign * series.c[i])
        if max(bottom, box.bottom) < min(top, box.top):
            return True
    return False


def eligible(series: BarSeries, audit: Counter):
    for box, control, reason in detect(series):
        if not series.window_start <= box.confirmed_at < series.window_end:
            continue
        audit["boxes"] += 1
        if box.formed_i + C.EXPIRY_BARS >= box.segment_end:
            audit["cut"] += 1
            continue
        yield "E", box, box.anchor_i
        if control is None:
            audit[reason] += 1
        else:
            yield "C", control, box.anchor_i


def collect(
    root, start: str, end: str, *, counts_only: bool
) -> tuple[pd.DataFrame, dict]:
    rows = []
    audits = {}
    columns = [
        *ROW_COLUMNS,
        "EO",
        "W",
        *(f"contact_{state}" for state in CONTACT_STATES),
    ]
    for symbol in C.SYMBOLS:
        by_tf, minutes = load_symbol(root, symbol, start, end)
        minute_views = {} if counts_only else {s: minutes.view(s) for s in (1, -1)}
        for tf, series in by_tf.items():
            audit = Counter()
            flags = None if counts_only else block_flags(series)
            views = {sign: directional(series, sign) for sign in (1, -1)}
            for kind, box, anchor_i in eligible(series, audit):
                audit[f"{kind}/geometry"] += 1
                if counts_only:
                    continue
                view = views[box.sign]
                result = resolve(series, view, minutes, minute_views[box.sign], box)
                if result["status"] != "ok":
                    audit[f"{kind}/{result['status']}"] += 1
                    continue
                events = contacts(series, box, view)
                rows.append(
                    {
                        **result,
                        "symbol": symbol,
                        "tf": tf,
                        "kind": kind,
                        "sign": box.sign,
                        "week": _week(box.confirmed_at),
                        "anchor": f"{symbol}:{tf}:{box.sign}:{anchor_i}",
                        "formed_t": box.confirmed_at,
                        "swept": False,
                        "at_channel": False,
                        "state": next(
                            state
                            for state in reversed(CONTACT_STATES)
                            if state in events
                        ),
                        "EO": kind == "E" and overlaps_order_block(series, flags, box),
                        "W": kind == "E" and box.width_pct >= COST_FLOOR,
                        **{
                            f"contact_{state}": state in events
                            for state in CONTACT_STATES
                        },
                        "contact_untouched": "touched_top" not in events,
                    }
                )
            audits[f"{tf}/{symbol}"] = dict(audit)
    return pd.DataFrame(rows, columns=columns), audits


def summarize(rows: pd.DataFrame) -> dict:
    out = {}
    for tf in C.TIMEFRAMES:
        sub = rows[rows["tf"] == tf]
        e, c = sub[sub["kind"] == "E"], sub[sub["kind"] == "C"]
        week = stats.bootstrap(sub, "week")
        leg = stats.bootstrap(sub, "anchor")
        out[tf] = {
            "verdict": stats.verdict(week, len(e), len(c)),
            "week": {k: week[k] for k in ("n_clusters",)}
            | {
                metric: [week["point"][metric], *week["ci"][metric]]
                for metric in ("D.net", "E.net", "C.net")
            },
            "leg_D_ci": leg["ci"]["D.net"],
            "arms": {
                name: stats.arm_table(arm)
                for name, arm in (
                    ("E", e),
                    ("C", c),
                    ("EO", e[e["EO"].astype(bool)]),
                    ("W", e[e["W"].astype(bool)]),
                )
            },
            "contacts": {
                name: {
                    state: int(arm[f"contact_{state}"].sum())
                    for state in CONTACT_STATES
                }
                for name, arm in (("E", e), ("C", c))
            },
        }
    return out


def explore(root) -> dict:
    rows, audit = collect(root, C.EXPLORE_START, C.EXPLORE_END, counts_only=False)
    cut = epoch(C.DESIGN_END)
    return {
        "all": summarize(rows),
        "design": summarize(rows[rows["formed_t"] < cut]),
        "replicate": summarize(rows[rows["formed_t"] >= cut]),
        "audit": audit,
    }
