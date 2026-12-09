"""Point-in-time KR factor research and close-to-close portfolio simulation."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from math import fsum, isfinite
from typing import Literal
from zoneinfo import ZoneInfo

from app.services.kr_screener.catalog import METRICS

KST = ZoneInfo("Asia/Seoul")
Flag = Literal["financial", "holding", "managed", "deficit"]


def _check_timestamp(value: datetime) -> None:
    if value.utcoffset() is None:
        raise ValueError("Availability timestamps must include a timezone")


@dataclass(frozen=True)
class MetricObservation:
    symbol: str
    metric: str
    observed_on: date
    available_at: datetime
    value: float | None

    def __post_init__(self) -> None:
        _check_timestamp(self.available_at)
        if self.value is not None and not isfinite(self.value):
            raise ValueError("Metric values must be finite")


@dataclass(frozen=True)
class Membership:
    symbol: str
    available_at: datetime
    listed_on: date | None = None
    delisted_on: date | None = None
    sector: str | None = None
    flags: Mapping[Flag, bool] | None = None

    def __post_init__(self) -> None:
        _check_timestamp(self.available_at)


@dataclass(frozen=True)
class Universe:
    sectors: frozenset[str] = frozenset()
    exclude: frozenset[Flag] = frozenset()

    def includes(self, member: Membership, day: date) -> bool:
        return (
            (member.listed_on is None or member.listed_on <= day)
            and (member.delisted_on is None or day < member.delisted_on)
            and (not self.sectors or member.sector in self.sectors)
            and all((member.flags or {}).get(flag) is False for flag in self.exclude)
        )


@dataclass(frozen=True)
class Factor:
    metric: str
    direction: Literal["high", "low"]
    weight: float = 1.0

    def __post_init__(self) -> None:
        if self.metric not in METRICS or METRICS[self.metric].status == "unavailable":
            raise ValueError(f"Unsupported metric: {self.metric}")
        if self.direction not in ("high", "low") or not 0.01 <= self.weight <= 100:
            raise ValueError(
                "Factor requires high/low direction and weight from 0.01 to 100"
            )


@dataclass(frozen=True)
class Strategy:
    factors: tuple[Factor, ...]
    universe: Universe = Universe()
    rebalance_months: Literal[1, 3, 6, 12] = 1
    holding_count: int = 20
    cost_bps: float = 0.0

    def __post_init__(self) -> None:
        if not self.factors or len({f.metric for f in self.factors}) != len(
            self.factors
        ):
            raise ValueError("Select at least one factor and use each metric once")
        if self.rebalance_months not in (1, 3, 6, 12):
            raise ValueError(
                "Rebalance interval must be monthly, quarterly, semiannual or annual"
            )
        if not 1 <= self.holding_count <= 100 or not 0 <= self.cost_bps < 10_000:
            raise ValueError(
                "Holdings must be 1–100 and costs must be 0 to under 10,000 bp"
            )


@dataclass(frozen=True)
class Rebalance:
    day: date
    eligible_count: int
    holdings: tuple[str, ...]
    turnover: float
    cost: float


@dataclass(frozen=True)
class Result:
    nav: tuple[tuple[date, float], ...]
    rebalances: tuple[Rebalance, ...]

    @property
    def cagr(self) -> float | None:
        days = (self.nav[-1][0] - self.nav[0][0]).days
        return self.nav[-1][1] ** (365.25 / days) - 1 if days else None

    @property
    def max_drawdown(self) -> float:
        peak, worst = 1.0, 0.0
        for _, nav in self.nav:
            peak = max(peak, nav)
            worst = min(worst, nav / peak - 1)
        return worst

    @property
    def turnover(self) -> float:
        return fsum(event.turnover for event in self.rebalances)


class PointInTime:
    def __init__(
        self, members: Sequence[Membership], observations: Sequence[MetricObservation]
    ) -> None:
        self.members = sorted(members, key=lambda row: row.available_at)
        self.observations = sorted(
            observations, key=lambda row: (row.observed_on, row.available_at)
        )
        if len({(r.symbol, r.available_at) for r in members}) != len(members):
            raise ValueError("Duplicate membership version")
        if len(
            {(r.symbol, r.metric, r.observed_on, r.available_at) for r in observations}
        ) != len(observations):
            raise ValueError("Duplicate metric version")

    def rank(self, strategy: Strategy, cutoff: datetime) -> tuple[str, ...]:
        _check_timestamp(cutoff)
        day = cutoff.astimezone(KST).date()
        known = {r.symbol: r for r in self.members if r.available_at <= cutoff}
        candidates = {
            symbol
            for symbol, row in known.items()
            if strategy.universe.includes(row, day)
        }
        metrics = {factor.metric for factor in strategy.factors}
        values: dict[str, dict[str, float | None]] = defaultdict(dict)
        for row in self.observations:
            if row.observed_on > day:
                break
            if (
                row.available_at <= cutoff
                and row.symbol in candidates
                and row.metric in metrics
            ):
                values[row.symbol][row.metric] = row.value

        eligible = [
            symbol
            for symbol, row in values.items()
            if all(row.get(metric) is not None for metric in metrics)
            and ("per" not in metrics or ((row["per"] or 0) > 0))
        ]
        scores: dict[str, float] = defaultdict(float)
        for factor in strategy.factors:
            groups: dict[float, list[str]] = defaultdict(list)
            for symbol in eligible:
                value = values[symbol][factor.metric]
                assert value is not None
                groups[value].append(symbol)
            ahead = 0
            for value in sorted(groups, reverse=factor.direction == "high"):
                tied = groups[value]
                rank = (ahead + (len(tied) - 1) / 2) / max(len(eligible) - 1, 1)
                for symbol in tied:
                    scores[symbol] += factor.weight * rank
                ahead += len(tied)
        return tuple(sorted(eligible, key=lambda symbol: (scores[symbol], symbol)))


def _trade(
    positions: Mapping[str, float], selected: tuple[str, ...], nav: float, rate: float
) -> tuple[dict[str, float], float]:
    # Solve for post-cost NAV so fills plus fees never spend more than available cash.
    symbols = sorted(set(positions).union(selected))

    def traded(post_cost_nav: float) -> float:
        target = (
            dict.fromkeys(selected, post_cost_nav / len(selected)) if selected else {}
        )
        return fsum(abs(target.get(s, 0) - positions.get(s, 0)) for s in symbols)

    low, high = 0.0, nav
    if rate:
        for _ in range(54):
            mid = (low + high) / 2
            if mid + rate * traded(mid) > nav:
                high = mid
            else:
                low = mid
        post_cost_nav = (low + high) / 2
    else:
        post_cost_nav = nav
    targets = dict.fromkeys(selected, post_cost_nav / len(selected)) if selected else {}
    return targets, traded(post_cost_nav)


def _close(prices: Mapping[str, float], day: date, symbol: str) -> float:
    value = prices.get(symbol)
    if value is None or not isfinite(value) or value <= 0:
        raise ValueError(f"Missing or invalid close on {day} for {symbol}")
    return value


def backtest(
    strategy: Strategy,
    inputs: PointInTime,
    closes: Mapping[date, Mapping[str, float]],
) -> Result:
    """Use supplied XKRX sessions, signal at 09:00 KST and fill at the same close."""
    if not closes:
        raise ValueError("At least one market session is required")
    cash = 1.0
    shares: dict[str, float] = {}
    nav_history: list[tuple[date, float]] = []
    rebalances: list[Rebalance] = []
    last_period = None
    for day, prices in sorted(closes.items()):
        positions = {
            symbol: quantity * _close(prices, day, symbol)
            for symbol, quantity in shares.items()
        }
        nav = cash + fsum(positions.values())
        period = day.year, (day.month - 1) // strategy.rebalance_months
        if period != last_period:
            ranked = inputs.rank(strategy, datetime.combine(day, time(9), KST))
            selected = ranked[: strategy.holding_count]
            execution_prices = {
                symbol: _close(prices, day, symbol) for symbol in selected
            }
            targets, traded = _trade(
                positions, selected, nav, strategy.cost_bps / 10_000
            )
            cost = traded * strategy.cost_bps / 10_000
            shares = {
                symbol: target / execution_prices[symbol]
                for symbol, target in targets.items()
            }
            cash = 0.0 if selected else nav - cost
            rebalances.append(Rebalance(day, len(ranked), selected, traded / nav, cost))
            nav -= cost
            last_period = period
        nav_history.append((day, nav))
    return Result(tuple(nav_history), tuple(rebalances))
