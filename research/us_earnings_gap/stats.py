"""Policy selection, trade returns, tests and multiplicity control (pure).

Policies share candidates, entry prints, exit prints and costs. Only the
selection differs:

* ``A``   price-only: every measured session with |gap| >= theta.
* ``B``   price + event: A restricted to sessions where a usable release is
          mapped to that session (one provider per run).
* ``C``   price-only, matched count: per calendar year, the same number of
          trades as B, chosen by largest |gap| among all measured sessions.
          It is a price filter pre-set to B's entry count, not an event rule.
* ``cash``: zero return (the comparison in every test).

Tests use a normal approximation (one-sided for "mean > 0", two-sided for
differences). They are exploration statistics; the family is controlled with
Holm over all declared tests in `holm_adjust`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from math import sqrt
from statistics import NormalDist, mean, median, stdev

from .sessions import Measured

_NORMAL = NormalDist()


@dataclass(frozen=True)
class Trade:
    symbol: str
    day: date
    gap: float
    raw_return: float
    gap_held: bool

    @property
    def year(self) -> int:
        return self.day.year


def trades_from(measured: Iterable[Measured]) -> list[Trade]:
    return [
        Trade(
            symbol=m.symbol,
            day=m.day,
            gap=m.gap,
            raw_return=m.raw_return,
            gap_held=m.gap_held,
        )
        for m in measured
        if m.side != 0
    ]


def _key(trade: Trade) -> tuple[str, date]:
    return (trade.symbol, trade.day)


def select_price_only(trades: Iterable[Trade], theta: float) -> list[Trade]:
    """Policy A: |gap| >= theta, sorted for determinism."""
    picked = [t for t in trades if abs(t.gap) >= theta]
    return sorted(picked, key=lambda t: (t.day, t.symbol))


def select_event(
    trades: Iterable[Trade], event_keys: set[tuple[str, date]], theta: float
) -> list[Trade]:
    """Policy B: A restricted to sessions with a usable release mapped to them."""
    picked = [t for t in trades if abs(t.gap) >= theta and _key(t) in event_keys]
    return sorted(picked, key=lambda t: (t.day, t.symbol))


def select_matched_price(
    trades: Iterable[Trade], counts_by_year: Mapping[int, int]
) -> list[Trade]:
    """Policy C: per year, the largest |gap| sessions in number equal to B's count."""
    by_year: dict[int, list[Trade]] = {}
    for trade in trades:
        by_year.setdefault(trade.year, []).append(trade)
    picked: list[Trade] = []
    for year in sorted(by_year):
        n = counts_by_year.get(year, 0)
        if n <= 0:
            continue
        ranked = sorted(by_year[year], key=lambda t: (-abs(t.gap), t.symbol, t.day))
        picked.extend(ranked[:n])
    return sorted(picked, key=lambda t: (t.day, t.symbol))


def counts_per_year(trades: Iterable[Trade]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for trade in trades:
        counts[trade.year] = counts.get(trade.year, 0) + 1
    return counts


def net_return(raw: float, cost_bp: float) -> float:
    """Round-trip cost deducted once per trade (equal capital per trade)."""
    return raw - cost_bp / 10_000.0


@dataclass(frozen=True)
class Summary:
    n: int
    mean_net: float | None
    median_net: float | None
    hit_rate: float | None
    sd_net: float | None
    t_stat: float | None
    p_mean_gt_zero: float | None  # one-sided normal approximation vs cash

    def as_dict(self) -> dict[str, float | int | None]:
        return {
            "n": self.n,
            "mean_net": self.mean_net,
            "median_net": self.median_net,
            "hit_rate": self.hit_rate,
            "sd_net": self.sd_net,
            "t_stat": self.t_stat,
            "p_mean_gt_zero": self.p_mean_gt_zero,
        }


def summarize(trades: Iterable[Trade], cost_bp: float) -> Summary:
    values = [net_return(t.raw_return, cost_bp) for t in trades]
    n = len(values)
    if n == 0:
        return Summary(0, None, None, None, None, None, None)
    mu = mean(values)
    hit = sum(1 for v in values if v > 0) / n
    if n < 2:
        return Summary(n, mu, median(values), hit, None, None, None)
    sd = stdev(values)
    if sd == 0:
        return Summary(n, mu, median(values), hit, 0.0, None, None)
    t = mu / (sd / sqrt(n))
    p = 1.0 - _NORMAL.cdf(t)
    return Summary(n, mu, median(values), hit, sd, t, p)


def welch_difference(
    left: Iterable[Trade], right: Iterable[Trade], cost_bp: float
) -> dict[str, float | int | None]:
    """Mean difference of net returns, left minus right, with a two-sided p-value."""
    a = [net_return(t.raw_return, cost_bp) for t in left]
    b = [net_return(t.raw_return, cost_bp) for t in right]
    if len(a) < 2 or len(b) < 2:
        return {
            "n_left": len(a),
            "n_right": len(b),
            "diff": None,
            "t_stat": None,
            "p_two_sided": None,
        }
    va, vb = stdev(a) ** 2, stdev(b) ** 2
    se = sqrt(va / len(a) + vb / len(b))
    diff = mean(a) - mean(b)
    if se == 0:
        return {
            "n_left": len(a),
            "n_right": len(b),
            "diff": diff,
            "t_stat": None,
            "p_two_sided": None,
        }
    t = diff / se
    p = 2.0 * (1.0 - _NORMAL.cdf(abs(t)))
    return {
        "n_left": len(a),
        "n_right": len(b),
        "diff": diff,
        "t_stat": t,
        "p_two_sided": p,
    }


def per_year(
    trades: Iterable[Trade], cost_bp: float
) -> dict[int, dict[str, float | int | None]]:
    grouped: dict[int, list[float]] = {}
    for trade in trades:
        grouped.setdefault(trade.year, []).append(net_return(trade.raw_return, cost_bp))
    return {
        year: {"n": len(values), "mean_net": mean(values) if values else None}
        for year, values in sorted(grouped.items())
    }


def gap_held_rate(trades: Iterable[Trade]) -> float | None:
    rows = list(trades)
    if not rows:
        return None
    return sum(1 for t in rows if t.gap_held) / len(rows)


def holm_adjust(pvalues: Mapping[str, float | None]) -> dict[str, float | None]:
    """Holm step-down over the declared family; unavailable (None) tests still count."""
    present = sorted(
        ((name, p) for name, p in pvalues.items() if p is not None),
        key=lambda item: item[1],
    )
    # The family is every declared test, not only the ones that produced a p-value.
    m = len(pvalues)
    adjusted: dict[str, float | None] = dict.fromkeys(pvalues)
    running = 0.0
    for rank, (name, p) in enumerate(present):
        candidate = min(1.0, (m - rank) * p)
        running = max(running, candidate)
        adjusted[name] = running
    return adjusted
