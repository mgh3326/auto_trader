"""Fill simulation of the four arms on 1-minute bars (hk 8590).

Signals come from closed 15-minute slots: a slot that ends at time T is acted on
no earlier than the 1-minute bar that opens at T or later. A resting buy limit
fills only when a later 1-minute bar *trades through* it (``low < limit``); a
touch (``low == limit``) is not a fill. A fill, a stop exit and a mark never
share a 1-minute bar: the stop exits at the open of a bar after its signal, and
the last minute of each horizon is reserved as the mark bar (no fill in it).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from . import config as C
from .bars import Panel
from .events import Event

ARMS = ("a", "b", "c", "d")
ARM_NAMES = {
    "a": "resting ladder",
    "b": "recovery tranches",
    "c": "cash",
    "d": "small resting first + recovery rest",
}
INTERVAL = C.SIGNAL_MINUTES
N_INTERVALS = C.H24_MINUTES // INTERVAL


@dataclass(frozen=True)
class Fill:
    tranche: int
    minute: int  # 1-minute grid index of the bar the fill happened in
    price: float
    qty: float
    cost: float  # price * qty * (1 + FEE)
    kind: str  # "limit" | "market"


@dataclass(frozen=True)
class Snap:
    net: float  # net P&L / budget if everything held is liquidated at the mark
    deployed: float  # fee-inclusive buy cost / budget
    n_filled: int
    missed: float  # P&L / budget the unfilled tranches would have made buying at p0 now


@dataclass
class ArmRun:
    arm: str
    h1: Snap
    h24: Snap
    worst_dd: float | None  # min equity / budget over the 24 h after the first fill
    fills: list[Fill] = field(default_factory=list)
    stop_minute: int | None = None  # minute the stop exit executed
    stop_signal_slot: int | None = None
    halt_slot: int | None = None
    release_slots: list[int] = field(default_factory=list)


def _first_present(arr: np.ndarray, start: int, stop: int) -> int | None:
    for m in range(start, min(stop, len(arr))):
        if not np.isnan(arr[m]):
            return m
    return None


def _last_close(panel: Panel, upto: int, default: float) -> float:
    m = min(upto, panel.n_minutes - 1)
    while m >= 0:
        v = panel.m_close[m]
        if not np.isnan(v):
            return float(v)
        m -= 1
    return default


def _snap(
    panel: Panel,
    ev: Event,
    weights: tuple[float, ...],
    fills: list[Fill],
    exit_minute: int | None,
    exit_proceeds: float,
    end_minute: int,
    slip: float,
) -> Snap:
    """State at ``end_minute`` (exclusive): only minutes <= end_minute - 2 count."""

    last_ok = end_minute - 2
    counted = [f for f in fills if f.minute <= last_ok]
    cost = sum(f.cost for f in counted)
    qty = sum(f.qty for f in counted)
    mark = _last_close(panel, end_minute - 1, ev.p0)
    exited = exit_minute is not None and exit_minute <= last_ok
    if exited:
        proceeds = exit_proceeds
    else:
        proceeds = qty * mark * (1.0 - slip) * (1.0 - C.FEE)
    done = {f.tranche for f in counted}
    ref = (
        mark * (1.0 - slip) * (1.0 - C.FEE) / (ev.p0 * (1.0 + slip) * (1.0 + C.FEE))
        - 1.0
    )
    missed = sum(w * ref for i, w in enumerate(weights) if i not in done)
    return Snap(net=proceeds - cost, deployed=cost, n_filled=len(done), missed=missed)


def simulate(
    panel: Panel, ev: Event, arm: str, *, slip: float = C.SLIP_TAKER
) -> ArmRun:
    """Run one arm over the 24 hours after the decision time."""

    n = ev.n
    weights = C.WEIGHTS[n]
    m0 = panel.minute_of(ev.t_decision)
    end24 = m0 + C.H24_MINUTES
    end1 = m0 + C.H1_MINUTES
    last_ok = end24 - 2
    live: dict[int, float] = {}
    release_order: list[int] = []
    if arm == "a":
        live = {i: ev.limits[i] for i in range(n)}
    elif arm == "b":
        release_order = list(range(n))
    elif arm == "d":
        live = {0: ev.limits[0]}
        release_order = list(range(1, n))
    elif arm != "c":
        raise ValueError(arm)

    fills: list[Fill] = []
    pending: list[str] = []  # "buy" | "sell_all"; executes at the next interval start
    pending_tranche: list[int] = []
    exit_minute: int | None = None
    exit_proceeds = 0.0
    stopped = False
    halted = False
    pointer = 0
    trough = float(panel.s_low[ev.slot])
    trough_ref = float("nan")
    last_release = -1
    run = ArmRun(arm=arm, h1=Snap(0, 0, 0, 0), h24=Snap(0, 0, 0, 0), worst_dd=None)

    def execute_pending(a: int) -> None:
        nonlocal exit_minute, exit_proceeds, pending, pending_tranche
        todo, tranches = pending, pending_tranche
        pending, pending_tranche = [], []
        for action in todo:
            mx = _first_present(panel.m_open, a, a + INTERVAL)
            if mx is None or mx > last_ok:
                continue
            price = float(panel.m_open[mx])
            if action == "buy":
                tr = tranches.pop(0)
                buy_price = price * (1.0 + slip)
                qty = weights[tr] / (buy_price * (1.0 + C.FEE))
                fills.append(
                    Fill(
                        tr, mx, buy_price, qty, buy_price * qty * (1 + C.FEE), "market"
                    )
                )
            else:
                qty = sum(f.qty for f in fills if f.minute < mx)
                if qty > 0:
                    exit_minute = mx
                    exit_proceeds = qty * price * (1.0 - slip) * (1.0 - C.FEE)
                    run.stop_minute = mx

    for k in range(N_INTERVALS):
        a = m0 + k * INTERVAL
        b = a + INTERVAL
        execute_pending(a)
        if not stopped:
            for m in range(a, min(b, last_ok + 1)):
                low = panel.m_low[m]
                if np.isnan(low):
                    continue
                for i in sorted(live):
                    if low < live[i]:
                        price = live.pop(i)
                        qty = weights[i] / (price * (1.0 + C.FEE))
                        fills.append(
                            Fill(i, m, price, qty, price * qty * (1 + C.FEE), "limit")
                        )
        j = ev.slot + 1 + k
        if j >= panel.n_slots or np.isnan(panel.s_close[j]) or k == N_INTERVALS - 1:
            continue
        close, open_, lowj = panel.s_close[j], panel.s_open[j], panel.s_low[j]
        trough = min(trough, float(lowj))
        if stopped:
            continue
        if close < ev.stop_level:
            stopped = True
            live.clear()
            pending, pending_tranche = [], []
            if any(f.minute <= last_ok for f in fills):
                pending = ["sell_all"]
            run.stop_signal_slot = j
            continue
        if halted or pointer >= len(release_order):
            continue
        prev_high = panel.s_high[j - 1]
        green = close > open_ and not np.isnan(prev_high) and close > prev_high
        if last_release < 0:
            if green and close >= trough + C.REC_BOUNCE * ev.ab:
                pending, pending_tranche = ["buy"], [release_order[pointer]]
                pointer += 1
                trough_ref = trough
                last_release = j
                run.release_slots.append(j)
        else:
            if close < trough_ref:
                halted = True
                run.halt_slot = j
                continue
            seg = panel.s_low[last_release + 1 : j + 1]
            hi = panel.s_high[last_release:j]
            if np.all(np.isnan(seg)) or np.all(np.isnan(hi)):
                continue
            pb_low = float(np.nanmin(seg))
            hi_since = float(np.nanmax(hi))
            if (
                green
                and pb_low > trough_ref
                and hi_since - pb_low >= C.PB_DEPTH * ev.ab
            ):
                pending, pending_tranche = ["buy"], [release_order[pointer]]
                pointer += 1
                last_release = j
                run.release_slots.append(j)

    run.fills = sorted(fills, key=lambda f: (f.minute, f.tranche))
    run.h1 = _snap(
        panel, ev, weights, run.fills, exit_minute, exit_proceeds, end1, slip
    )
    run.h24 = _snap(
        panel, ev, weights, run.fills, exit_minute, exit_proceeds, end24, slip
    )
    run.worst_dd = _worst_drawdown(
        panel, ev, run.fills, exit_minute, exit_proceeds, end24
    )
    return run


def _worst_drawdown(
    panel: Panel,
    ev: Event,
    fills: list[Fill],
    exit_minute: int | None,
    exit_proceeds: float,
    end24: int,
) -> float | None:
    counted = [f for f in fills if f.minute <= end24 - 2]
    if not counted:
        return None
    first = min(f.minute for f in counted)
    by_minute: dict[int, list[Fill]] = {}
    for f in counted:
        by_minute.setdefault(f.minute, []).append(f)
    cost = 0.0
    qty = 0.0
    proceeds = 0.0
    worst = 0.0
    last = _last_close(panel, first - 1, ev.p0)
    for m in range(first, end24):
        for f in by_minute.get(m, ()):
            cost += f.cost
            qty += f.qty
        if exit_minute is not None and m == exit_minute:
            proceeds, qty = exit_proceeds, 0.0
        low = panel.m_low[m]
        if np.isnan(low):
            value = last
        else:
            value = float(low)
            last = float(panel.m_close[m])
        worst = min(worst, proceeds + qty * value - cost)
    return worst
