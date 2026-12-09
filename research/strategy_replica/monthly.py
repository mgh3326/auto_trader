"""Published allocation rules and point-in-time macro inputs."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial

import numpy as np
import pandas as pd

from research.us_etf_taa.engine import (
    build_calendar,
    check_no_gaps,
    decision_schedule,
    simulate,
)
from research.us_etf_taa.rules import (
    BAA_ATTACK,
    BAA_CANARY,
    DAA_DEFENSE,
    DAA_RISK,
    RULE_TICKERS,
    AssetView,
    Views,
    Weights,
    daa,
    haa_balanced,
    haa_simple,
)

BAA_DEFENSE = ("BIL", "IEF", "TLT", "LQD", "TIP", "DBC", "BND")
VAA_G4 = ("SPY", "VEA", "VWO", "BND")
DBA_BONDS = ("SHY", "IEF", "TLT", "TIP", "LQD", "HYG", "BNDX", "EMB")
LAA_CORE = ("IWD", "GLD", "IEF")
RAA_CORE = ("QQQ", "IWN", "GLD", "IEF", "TLT")
Score = Callable[[str], float]


def top(names: tuple[str, ...], score: Score, count: int) -> list[str]:
    """Take the highest scores, breaking ties by published/configured order."""
    return sorted(names, key=score, reverse=True)[:count]


def allocate(
    members: list[str], total: float = 1.0, replace: Callable[[str], str] = str
) -> Weights:
    weights: Weights = {}
    for name in members:
        ticker = replace(name)
        weights[ticker] = weights.get(ticker, 0.0) + total / len(members)
    return weights


def baa(views: Views, attack: tuple[str, ...], count: int) -> Weights:
    def score(ticker: str) -> float:
        return views[ticker].sma13_ratio()

    if any(views[t].weighted_momentum() <= 0 for t in BAA_CANARY):
        return allocate(
            top(BAA_DEFENSE, score, 3),
            replace=lambda t: t if score(t) > 1 else "BIL",
        )
    return allocate(top(attack, score, count))


def offensive_defensive(
    attack: tuple[str, ...],
    defense: tuple[str, ...],
    count: int,
    breadth: int,
    score: Score,
    threshold: float,
) -> Weights:
    defensive = min(1.0, sum(score(t) <= threshold for t in attack) / breadth)
    weights = allocate(top(defense, score, 1), defensive) if defensive else {}
    if defensive < 1:
        for t, w in allocate(top(attack, score, count), 1 - defensive).items():
            weights[t] = weights.get(t, 0.0) + w
    return weights


def vaa(views: Views, attack: tuple[str, ...], count: int, breadth: int) -> Weights:
    return offensive_defensive(
        attack, DAA_DEFENSE, count, breadth, lambda t: views[t].weighted_momentum(), 0
    )


def paa(views: Views) -> Weights:
    return offensive_defensive(
        BAA_ATTACK, ("IEF", "BIL"), 6, 6, lambda t: views[t].sma13_ratio(), 1
    )


def gem(views: Views) -> Weights:
    spy, vea, bil = (views[t].ret(12) for t in ("SPY", "VEA", "BIL"))
    if spy <= bil:
        return {"BND": 1.0}
    return {"SPY" if spy > vea else "VEA": 1.0}


def adm(views: Views) -> Weights:
    def score(ticker: str) -> float:
        return sum(views[ticker].ret(k) for k in (1, 3, 6)) / 3

    equity = top(("SPY", "SCZ"), score, 1)[0]
    if score(equity) > 0:
        return {equity: 1.0}
    return {top(("TIP", "TLT"), lambda t: views[t].ret(1), 1)[0]: 1.0}


def dba(views: Views) -> Weights:
    def score(ticker: str) -> float:
        return views[ticker].ret(6)

    return allocate(
        top(DBA_BONDS, score, 3),
        replace=lambda t: t if score(t) > max(0, score("BIL")) else "BIL",
    )


@dataclass(frozen=True)
class Unemployment:
    latest: float
    mean13: float
    lag12: float


def laa(views: Views, unemployment: Unemployment) -> Weights:
    spy = views["SPY"]
    mean11 = (spy.signal + sum(spy.month_end_back[k] for k in range(1, 11))) / 11
    risk_off = unemployment.latest > unemployment.mean13 and spy.signal < mean11
    return allocate([*LAA_CORE, "SHY" if risk_off else "QQQ"])


def raa(views: Views, unemployment: Unemployment) -> Weights:
    weak = any(views[t].weighted_momentum() <= 0 for t in ("VWO", "BND"))
    if unemployment.latest > unemployment.lag12 and weak:
        return allocate(["IEF", "TLT"])
    return allocate(list(RAA_CORE))


BAA_G4 = ("QQQ", "VEA", "VWO", "BND")


@dataclass(frozen=True)
class Strategy:
    tickers: tuple[str, ...]
    rule: Callable[[Views], Weights]


STRATEGIES = {
    "haa-balanced": Strategy(RULE_TICKERS["haa-balanced"], haa_balanced),
    "haa-simple": Strategy(RULE_TICKERS["haa-simple"], haa_simple),
    "baa-g12": Strategy(
        (*BAA_ATTACK, *BAA_CANARY, *BAA_DEFENSE), lambda v: baa(v, BAA_ATTACK, 6)
    ),
    "baa-g4": Strategy(
        (*BAA_G4, *BAA_CANARY, *BAA_DEFENSE), lambda v: baa(v, BAA_G4, 1)
    ),
    "daa": Strategy(RULE_TICKERS["daa"], daa),
    "vaa-g12": Strategy((*DAA_RISK, *DAA_DEFENSE), lambda v: vaa(v, DAA_RISK, 5, 4)),
    "vaa-g4": Strategy((*VAA_G4, *DAA_DEFENSE), lambda v: vaa(v, VAA_G4, 1, 1)),
    "paa": Strategy((*BAA_ATTACK, "IEF", "BIL"), paa),
    "gem": Strategy(("SPY", "VEA", "BIL", "BND"), gem),
    "adm": Strategy(("SPY", "SCZ", "TIP", "TLT"), adm),
    "dba": Strategy((*DBA_BONDS, "BIL"), dba),
}
MACRO_STRATEGIES = {
    "laa": ((*LAA_CORE, "SPY", "QQQ", "SHY"), laa),
    "raa": ((*RAA_CORE, "VWO", "BND"), raa),
}


def replay(
    prices: pd.DataFrame,
    slug: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
    unemployment: Mapping[pd.Timestamp, Unemployment],
) -> tuple[pd.Series, list[dict[str, object]]]:
    """Allocate from month-end closes and trade at the following close."""
    macro = MACRO_STRATEGIES.get(slug)
    tickers = tuple(dict.fromkeys(macro[0] if macro else STRATEGIES[slug].tickers))
    frame = prices.loc[start - pd.DateOffset(months=13) : end, list(tickers)]
    calendar = build_calendar(frame.index)
    first = check_no_gaps(frame, tickers)
    if first is None:
        raise ValueError(f"no shared price history for {slug}")

    usable = frame.iloc[first:].to_numpy()
    if not np.isfinite(usable).all() or (usable <= 0).any():
        raise ValueError(f"invalid prices for {slug}")

    lookback = {"adm": 6, "dba": 6, "laa": 10}.get(slug, 12)
    last_positions = {
        pd.Period(year=y, month=m, freq="M"): i
        for (y, m), i in calendar.month_end_pos.items()
    }
    rebalances = {}
    audit = []
    for decision in decision_schedule(calendar, 0):
        signal, trade = decision.signal_pos, decision.trade_pos
        if trade >= len(frame):
            continue
        date = frame.index[signal]
        month = date.to_period("M")
        positions = {
            k: last_positions.get(month - k, -1) for k in range(1, lookback + 1)
        }
        if min(positions.values()) < first:
            continue
        views = {
            ticker: AssetView(
                float(frame[ticker].iloc[signal]),
                {k: float(frame[ticker].iloc[pos]) for k, pos in positions.items()},
            )
            for ticker in tickers
        }
        rule = (
            partial(macro[1], unemployment=unemployment[date])
            if macro
            else STRATEGIES[slug].rule
        )
        weights = {ticker: weight for ticker, weight in rule(views).items() if weight}
        rebalances[trade] = weights
        audit.append({"signal": date, "trade": frame.index[trade], "weights": weights})
    if not rebalances:
        raise ValueError(f"insufficient price history for {slug}")
    start_pos = max(frame.index.searchsorted(start), min(rebalances))
    run = simulate(frame, calendar, rebalances, int(start_pos), len(frame) - 1, 30)
    return run.nav, audit
