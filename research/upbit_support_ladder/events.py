"""Drop / range / re-drop events, support candidates and clustering (hk 8590).

All of it reads closed 15-minute slots up to and including the trigger slot;
nothing after the decision time. The decision time of an event is the *end* of
its trigger slot. Windows (dev, test) are applied to the decision time after one
detection pass over the whole panel, so the lockout and re-drop context never
depend on where a window starts.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import config as C
from .bars import SLOT, Panel
from .ticks import floor_to_tick

REGIMES = ("drop", "re_drop", "range")


@dataclass(frozen=True)
class Support:
    kind: str  # "swing_low" | "range_low"
    level: float
    slot: int  # slot holding the low


@dataclass(frozen=True)
class Event:
    market: str
    slot: int  # trigger slot (its close is the decision price)
    t_decision: int  # epoch seconds, end of the trigger slot
    regime: str
    p0: float
    ab: float  # ATR_BASE at the trigger slot
    depth: float  # (24 h high - close) / ATR_BASE
    tol: float  # support band half-width w = TOL * ATR_BASE
    supports: tuple[Support, ...]
    limits: tuple[float, ...]  # buy limit per support, on the price tick
    stop_level: float  # close below this stops everything

    @property
    def n(self) -> int:
        return len(self.supports)


@dataclass(frozen=True)
class Skip:
    market: str
    slot: int
    t_decision: int
    regime: str
    reason: str


def swing_low_mask(low: np.ndarray, k: int = C.SWING_K) -> np.ndarray:
    """True where a slot's low is below the k slots before and <= the k after.

    The flag at slot j reads slots up to j + k, so it only becomes known once
    slot j + k has closed; ``find_supports`` enforces that.
    """

    ls = pd.Series(low)
    left = ls.shift(1).rolling(k, min_periods=k).min()
    rev = ls.iloc[::-1].reset_index(drop=True)
    right = (
        rev.shift(1).rolling(k, min_periods=k).min().iloc[::-1].reset_index(drop=True)
    )
    return ((ls < left) & (ls <= right)).to_numpy(dtype=bool)


def find_supports(
    panel: Panel, i0: int, ab: float, swing: np.ndarray
) -> tuple[Support, ...]:
    """Up to N_MAX unbroken supports below the decision price, nearest first."""

    low = panel.s_low
    p0 = float(panel.s_close[i0])
    w = C.TOL * ab
    lo = max(0, i0 - C.SUPPORT_LOOKBACK)
    cands: list[Support] = []
    for j in range(i0 - C.SWING_K, lo - 1, -1):
        if not swing[j]:
            continue
        level = float(low[j])
        if level + 2 * w > p0:
            continue
        if float(np.nanmin(low[j + 1 : i0 + 1])) < level - w:
            continue  # pierced deeper than the band: broken
        cands.append(Support("swing_low", level, j))
    window = low[lo : i0 + 1]
    if not np.all(np.isnan(window)):
        jr = lo + int(np.nanargmin(window))
        level = float(low[jr])
        if jr < i0 and level + 2 * w <= p0:
            cands.append(Support("range_low", level, jr))
    cands.sort(key=lambda s: (-s.level, s.kind))
    chosen: list[Support] = []
    for cand in cands:
        if not chosen or chosen[-1].level - cand.level >= C.SEP * w:
            chosen.append(cand)
        if len(chosen) == C.N_MAX:
            break
    return tuple(chosen)


def _redrop(panel: Panel, i: int, prior: list[tuple[int, float]]) -> bool:
    """A prior trigger of this coin 96..672 slots back and a bounce since its trough."""

    for p, h96 in reversed(prior):
        gap = i - p
        if gap < C.LOCKOUT:
            continue
        if gap > C.REDROP_WINDOW:
            return False
        seg = panel.s_low[p : p + C.LOCKOUT]
        if np.all(np.isnan(seg)):
            return False
        tp = p + int(np.nanargmin(seg))
        trough = float(panel.s_low[tp])
        depth_abs = h96 - trough
        if tp + 1 >= i or depth_abs <= 0:
            return False
        after = panel.s_high[tp + 1 : i]
        if np.all(np.isnan(after)):
            return False
        return float(np.nanmax(after)) - trough >= C.REDROP_BOUNCE * depth_abs
    return False


def detect(panel: Panel) -> tuple[list[Event], list[Skip]]:
    """One pass over the whole panel; windows are applied by the caller.

    A trigger is the first closed slot whose ``depth`` reaches ``D_TRIGGER``
    while the coin is armed. The coin is armed again once ``depth`` has fallen
    below ``D_REARM`` and ``LOCKOUT`` slots have passed since the last trigger,
    so one long decline is one event. The regime is a label of the context the
    trigger came out of (known at the trigger), not of what happens next.
    """

    c, h, low = panel.s_close, panel.s_high, panel.s_low
    hs = pd.Series(h)
    ls = pd.Series(low)
    h96 = (
        hs.rolling(C.DROP_LOOKBACK, min_periods=C.DROP_LOOKBACK_MIN)
        .max()
        .shift(1)
        .to_numpy()
    )
    rng_hi = (
        hs.rolling(C.RANGE_WINDOW, min_periods=C.RANGE_WINDOW_MIN)
        .max()
        .shift(1)
        .to_numpy()
    )
    rng_lo = (
        ls.rolling(C.RANGE_WINDOW, min_periods=C.RANGE_WINDOW_MIN)
        .min()
        .shift(1)
        .to_numpy()
    )
    ab = panel.atr_base
    swing = swing_low_mask(low)
    end_slot = panel.n_slots - 1 - C.H24_MINUTES // C.SIGNAL_MINUTES

    events: list[Event] = []
    skips: list[Skip] = []
    prior: list[tuple[int, float]] = []
    locked_until = -1
    armed = True
    for i in range(C.ATR_BASE_LOOKBACK, panel.n_slots):
        if np.isnan(c[i]) or np.isnan(ab[i]) or np.isnan(h96[i]):
            continue
        depth = (h96[i] - c[i]) / ab[i]
        if depth < C.D_REARM:
            armed = True
        if i < locked_until or not armed or depth < C.D_TRIGGER:
            continue
        if _redrop(panel, i, prior):
            regime = "re_drop"
        elif not np.isnan(rng_hi[i]) and (rng_hi[i] - rng_lo[i]) / ab[i] <= C.RANGE_MAX:
            regime = "range"
        else:
            regime = "drop"
        locked_until = i + C.LOCKOUT
        armed = False
        prior.append((i, float(h96[i])))
        t_dec = panel.slot_end(i)
        if i > end_slot:
            skips.append(Skip(panel.market, i, t_dec, regime, "horizon_beyond_data"))
            continue
        supports = find_supports(panel, i, float(ab[i]), swing)
        if not supports:
            skips.append(Skip(panel.market, i, t_dec, regime, "no_support"))
            continue
        w = C.TOL * float(ab[i])
        limits = tuple(floor_to_tick(s.level + w) for s in supports)
        events.append(
            Event(
                market=panel.market,
                slot=i,
                t_decision=t_dec,
                regime=regime,
                p0=float(c[i]),
                ab=float(ab[i]),
                depth=float(depth),
                tol=w,
                supports=supports,
                limits=limits,
                stop_level=supports[-1].level - w,
            )
        )
    return events, skips


@dataclass(frozen=True)
class Cluster:
    cluster_id: int
    regime: str  # regime of the earliest member (ties: market order)
    start: int
    end: int
    members: tuple[Event, ...]

    @property
    def markets(self) -> tuple[str, ...]:
        return tuple(sorted({m.market for m in self.members}))


def cluster_events(events: list[Event]) -> list[Cluster]:
    """Anchor clustering: events of any coin within 24 h of the earliest event.

    The earliest not-yet-clustered event (ties: market order, BTC first) opens a
    cluster; every event whose decision time lies in ``[anchor, anchor + 24 h)``
    joins it. The next cluster opens at the first event after that. Co-moving
    signals of other coins on the same drop therefore count once. The window is
    measured from the anchor, never extended by later members, so a long down
    week still yields several clusters.
    """

    span = C.H24_MINUTES * 60
    order = {m: i for i, m in enumerate(C.MARKETS)}
    ordered = sorted(events, key=lambda e: (e.t_decision, order.get(e.market, 99)))
    groups: list[list[Event]] = []
    end = -1
    for ev in ordered:
        if groups and ev.t_decision < end:
            groups[-1].append(ev)
        else:
            groups.append([ev])
            end = ev.t_decision + span
    out: list[Cluster] = []
    for n, members in enumerate(groups):
        first = members[0]
        out.append(
            Cluster(
                cluster_id=n,
                regime=first.regime,
                start=first.t_decision,
                end=first.t_decision + span,
                members=tuple(members),
            )
        )
    return out


def in_window(events: list[Event], start_epoch: int, end_epoch: int) -> list[Event]:
    return [e for e in events if start_epoch <= e.t_decision < end_epoch]


__all__ = [
    "REGIMES",
    "SLOT",
    "Cluster",
    "Event",
    "Skip",
    "Support",
    "cluster_events",
    "detect",
    "find_supports",
    "in_window",
    "swing_low_mask",
]
