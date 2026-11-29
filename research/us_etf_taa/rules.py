"""Four allocation rules of hk 7339, as pure functions of the signal-day view.

Rule text is taken from the hk doc ``results/2026-11-29/at-m1-quantus-details``
(Quantus reference page, read-only). Tickers, canary and defense sets follow
that text and its published asset lists; the original papers are cross-checked
in ``research/us_etf_taa/README.md``.

Every function takes ``views`` mapping ticker -> :class:`AssetView` and returns
target weights summing to 1.0. Ties are broken by the order a set is listed in
this module (first listed wins); that rule is fixed and tested.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

Weights = dict[str, float]
Views = Mapping[str, "AssetView"]

# HAA balanced (Keller & Keuning, SSRN 4346906 as cited by Quantus).
HAA_ATTACK = ("SPY", "IWM", "VEA", "VWO", "VNQ", "DBC", "IEF", "TLT")
HAA_CANARY = "TIP"
HAA_DEFENSE = ("BIL", "IEF")

# HAA simple: TIP and SPY must both be positive, otherwise the defense asset.
HAA_SIMPLE_CANARY = ("TIP", "SPY")
HAA_SIMPLE_DEFENSE = ("BIL", "IEF")

# BAA-G12 (Keller, SSRN 4166845 as cited by Quantus).
BAA_CANARY = ("SPY", "VWO", "VEA", "BND")
BAA_ATTACK = (
    "SPY",
    "QQQ",
    "IWM",
    "VGK",
    "EWJ",
    "VWO",
    "VNQ",
    "DBC",
    "GLD",
    "TLT",
    "HYG",
    "LQD",
)
BAA_DEFENSE = ("TIP", "DBC", "GLD", "IEF", "TLT", "LQD", "HYG")
BAA_SWAP = "BIL"

# DAA (Keller & Keuning, SSRN 3212862 as cited by Quantus).
DAA_CANARY = ("VWO", "BND")
DAA_RISK = (
    "SPY",
    "QQQ",
    "IWM",
    "VGK",
    "EWJ",
    "VWO",
    "VNQ",
    "GSG",
    "GLD",
    "TLT",
    "HYG",
    "LQD",
)
DAA_DEFENSE = ("SHY", "IEF", "LQD")

HAA_TOP_N = 4
BAA_TOP_N_ATTACK = 6
BAA_TOP_N_DEFENSE = 3
DAA_TOP_N_RISK = 6

# Every ticker any rule reads, plus the benchmarks.
RULE_TICKERS: dict[str, tuple[str, ...]] = {
    "haa-balanced": tuple(dict.fromkeys(("TIP", *HAA_ATTACK, *HAA_DEFENSE))),
    "haa-simple": tuple(dict.fromkeys((*HAA_SIMPLE_CANARY, "BIL", "IEF"))),
    "baa-g12": tuple(dict.fromkeys((*BAA_CANARY, *BAA_ATTACK, *BAA_DEFENSE, BAA_SWAP))),
    "daa": tuple(dict.fromkeys((*DAA_CANARY, *DAA_RISK, *DAA_DEFENSE))),
    "benchmark-spy": ("SPY",),
    "benchmark-60-40": ("SPY", "IEF"),
}
ALL_TICKERS: tuple[str, ...] = tuple(
    dict.fromkeys(t for tickers in RULE_TICKERS.values() for t in tickers)
)


@dataclass(frozen=True)
class AssetView:
    """Prices of one asset visible on a signal day.

    ``signal`` is the close on the signal day. ``month_end_back[k]`` is the
    close on the last trading day of the month ``k`` months before the signal
    month, for ``k`` in 1..12. Returns are over those month-end references, so
    no price after the signal day is read.
    """

    signal: float
    month_end_back: Mapping[int, float]

    def ret(self, k: int) -> float:
        return self.signal / self.month_end_back[k] - 1.0

    def mean_momentum(self) -> float:
        """Equal-weight mean of the 1, 3, 6 and 12 month returns (HAA)."""
        return (self.ret(1) + self.ret(3) + self.ret(6) + self.ret(12)) / 4.0

    def weighted_momentum(self) -> float:
        """Score 12*r1 + 4*r3 + 2*r6 + 1*r12 (BAA canaries, DAA)."""
        return 12.0 * self.ret(1) + 4.0 * self.ret(3) + 2.0 * self.ret(6) + self.ret(12)

    def sma13_ratio(self) -> float:
        """Signal price over the mean of 13 month-end prices.

        The 13 points are the 12 prior month-end closes plus the signal price,
        so at a month-end signal the signal price is the current month-end.
        """
        points = [self.month_end_back[k] for k in range(1, 13)] + [self.signal]
        return self.signal / (sum(points) / 13.0)


def _ranked(
    names: tuple[str, ...], score: Callable[[str], float], top_n: int
) -> list[str]:
    """Top ``top_n`` by score, ties resolved by listing order."""
    order = sorted(names, key=lambda t: (-score(t), names.index(t)))
    return order[:top_n]


def _best(names: tuple[str, ...], score: Callable[[str], float]) -> str:
    return _ranked(names, score, 1)[0]


def _add(weights: Weights, ticker: str, amount: float) -> None:
    weights[ticker] = weights.get(ticker, 0.0) + amount


def haa_balanced(views: Views) -> Weights:
    """HAA balanced: TIP canary on mean momentum, top 4 of 8, defense max(BIL, IEF)."""
    defense = _best(HAA_DEFENSE, lambda t: views[t].mean_momentum())
    if views[HAA_CANARY].mean_momentum() <= 0:
        return {defense: 1.0}
    weights: Weights = {}
    for ticker in _ranked(HAA_ATTACK, lambda t: views[t].mean_momentum(), HAA_TOP_N):
        if views[ticker].mean_momentum() > 0:
            _add(weights, ticker, 1.0 / HAA_TOP_N)
        else:
            _add(weights, defense, 1.0 / HAA_TOP_N)
    return weights


def haa_simple(views: Views) -> Weights:
    """HAA simple: 100% SPY when TIP and SPY are both positive, else max(BIL, IEF)."""
    if all(views[t].mean_momentum() > 0 for t in HAA_SIMPLE_CANARY):
        return {"SPY": 1.0}
    defense = _best(HAA_SIMPLE_DEFENSE, lambda t: views[t].mean_momentum())
    return {defense: 1.0}


def baa_g12(views: Views) -> Weights:
    """BAA-G12: 13612W canaries; attack top 6 of 12, defense top 3 of 7 with BIL swap."""
    if any(views[c].weighted_momentum() <= 0 for c in BAA_CANARY):
        weights: Weights = {}
        for ticker in _ranked(
            BAA_DEFENSE,
            lambda t: views[t].sma13_ratio(),
            BAA_TOP_N_DEFENSE,
        ):
            target = BAA_SWAP if views[ticker].sma13_ratio() <= 1.0 else ticker
            _add(weights, target, 1.0 / BAA_TOP_N_DEFENSE)
        return weights
    selected = _ranked(BAA_ATTACK, lambda t: views[t].sma13_ratio(), BAA_TOP_N_ATTACK)
    return dict.fromkeys(selected, 1.0 / BAA_TOP_N_ATTACK)


def daa(views: Views) -> Weights:
    """DAA: canary count sets the defense share (0, 50 or 100%), top 6 of 12 risk assets."""
    negatives = sum(1 for c in DAA_CANARY if views[c].weighted_momentum() <= 0)
    defense_share = (0.0, 0.5, 1.0)[negatives]
    weights: Weights = {}
    risk_share = (1.0 - defense_share) / DAA_TOP_N_RISK
    for ticker in _ranked(
        DAA_RISK, lambda t: views[t].weighted_momentum(), DAA_TOP_N_RISK
    ):
        _add(weights, ticker, risk_share)
    if defense_share > 0.0:
        defense = _best(DAA_DEFENSE, lambda t: views[t].weighted_momentum())
        _add(weights, defense, defense_share)
    return weights


def spy_passive(views: Views) -> Weights:
    """Benchmark: 100% SPY, rebalanced monthly (identical to buy and hold)."""
    del views
    return {"SPY": 1.0}


def sixty_forty(views: Views) -> Weights:
    """Benchmark: 60% SPY / 40% IEF, rebalanced monthly."""
    del views
    return {"SPY": 0.6, "IEF": 0.4}


RULES: dict[str, Callable[[Views], Weights]] = {
    "haa-balanced": haa_balanced,
    "haa-simple": haa_simple,
    "baa-g12": baa_g12,
    "daa": daa,
}
BENCHMARKS: dict[str, Callable[[Views], Weights]] = {
    "spy": spy_passive,
    "60-40-spy-ief": sixty_forty,
}
