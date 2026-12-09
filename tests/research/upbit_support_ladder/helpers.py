"""Synthetic panels and events for the support-ladder tests."""

from __future__ import annotations

import numpy as np

from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.bars import Panel, build_panel
from research.upbit_support_ladder.events import Event, Support

T0 = 1_780_000_200  # divisible by 900
assert T0 % 900 == 0
DECISION_SLOT = 10
PRICE = 1000.0


def make_panel(
    n_slots: int = DECISION_SLOT + 1 + 96 + 3,
    price: float = PRICE,
    market: str = "KRW-BTC",
    t0: int = T0,
) -> tuple[Panel, dict[str, np.ndarray]]:
    """A flat panel; returns it plus the mutable minute arrays it was built from."""

    n_min = n_slots * 15
    arrs = {
        "o": np.full(n_min, price),
        "h": np.full(n_min, price),
        "l": np.full(n_min, price),
        "c": np.full(n_min, price),
    }
    return rebuild(arrs, market, t0), arrs


def rebuild(
    arrs: dict[str, np.ndarray], market: str = "KRW-BTC", t0: int = T0
) -> Panel:
    n = len(arrs["c"])
    present = ~np.isnan(arrs["c"])
    epochs = t0 + 60 * np.arange(n)[present]
    return build_panel(
        market,
        epochs.astype(np.int64),
        arrs["o"][present],
        arrs["h"][present],
        arrs["l"][present],
        arrs["c"][present],
        t0=t0,
        end_epoch=t0 + 60 * n,
    )


def series_panel(closes: list[float], market: str = "KRW-BTC", t0: int = T0) -> Panel:
    """One 15-minute slot per close, 15 identical 1-minute bars per slot."""

    n_slots = len(closes)
    arrs = {k: np.empty(n_slots * 15) for k in "ohlc"}
    prev = closes[0]
    for s, c in enumerate(closes):
        lo, hi = min(prev, c) - 0.5, max(prev, c) + 0.5
        for m in range(15):
            i = s * 15 + m
            arrs["o"][i] = prev if m == 0 else c
            arrs["c"][i] = c
            arrs["h"][i] = hi
            arrs["l"][i] = lo
        prev = c
    return rebuild(arrs, market, t0)


def set_minute(arrs: dict[str, np.ndarray], minute: int, o, h, low, c) -> None:
    arrs["o"][minute], arrs["h"][minute] = o, h
    arrs["l"][minute], arrs["c"][minute] = low, c


def set_slot(arrs: dict[str, np.ndarray], slot: int, o, h, low, c) -> None:
    """Make a 15-minute slot open at ``o``, close at ``c`` with the given extremes."""

    first, last = slot * 15, slot * 15 + 14
    for m in range(first, last + 1):
        set_minute(arrs, m, o, max(o, c), min(o, c), c)
    arrs["h"][first + 1] = h
    arrs["l"][first + 2] = low


def event(
    levels: tuple[float, ...] = (990.0,),
    *,
    tol: float = 2.0,
    ab: float = 1.0,
    stop_below: float | None = None,
    market: str = "KRW-BTC",
    regime: str = "drop",
    slot: int = DECISION_SLOT,
    p0: float = PRICE,
    t0: int = T0,
) -> Event:
    supports = tuple(
        Support("swing_low", lv - tol, 1 + i) for i, lv in enumerate(levels)
    )
    stop = supports[-1].level - tol if stop_below is None else stop_below
    return Event(
        market=market,
        slot=slot,
        t_decision=t0 + (slot + 1) * 900,
        regime=regime,
        p0=p0,
        ab=ab,
        depth=30.0,
        tol=tol,
        supports=supports,
        limits=tuple(levels),
        stop_level=stop,
    )


def decision_minute(ev: Event, panel: Panel) -> int:
    return panel.minute_of(ev.t_decision)


__all__ = [
    "C",
    "DECISION_SLOT",
    "PRICE",
    "T0",
    "decision_minute",
    "event",
    "make_panel",
    "rebuild",
    "series_panel",
    "set_minute",
    "set_slot",
]
