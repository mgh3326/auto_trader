"""Pure point-in-time cross-sectional ranking and replay."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from app.core.percentile import midrank_percentiles

Side = Literal["buy", "sell"]


@dataclass(frozen=True)
class Observation:
    value: Decimal
    event_at: datetime
    first_observed_at: datetime
    source: str

    def unavailable_reason(self, cutoff: datetime) -> str | None:
        if (
            self.event_at.utcoffset() is None
            or self.first_observed_at.utcoffset() is None
        ):
            return "timestamp_unproven"
        if self.event_at >= cutoff:
            return "event_at_or_after_cutoff"
        if self.first_observed_at >= cutoff:
            return "observed_at_or_after_cutoff"
        if not self.value.is_finite():
            return "invalid_value"
        return None


@dataclass(frozen=True)
class FactorRule:
    weight: Decimal
    direction: Literal[-1, 1]

    def __post_init__(self) -> None:
        if not self.weight.is_finite() or self.weight <= 0:
            raise ValueError("factor weight must be finite and positive")
        if self.direction not in (-1, 1):
            raise ValueError("factor direction must be -1 or 1")


@dataclass(frozen=True)
class Candidate:
    symbol: str
    factors: Mapping[str, Observation]
    exclusion: Observation | None = None
    pending_news: int | None = 0


@dataclass(frozen=True)
class FactorResult:
    observation: Observation | None
    percentile: Fraction | None = None
    reason: str | None = None


@dataclass(frozen=True)
class CandidateResult:
    symbol: str
    factors: Mapping[str, FactorResult]
    exclusion: Observation | None
    score: Fraction | None
    rank: int | None
    market_risk: Observation | None
    pending_news: int | None


def rank_candidates(
    candidates: Sequence[Candidate],
    cutoff: datetime,
    rules: Mapping[str, FactorRule],
) -> list[CandidateResult]:
    """Rank one market and side. Store exact scores and explicit missing reasons."""
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must include a timezone")
    if len({candidate.symbol for candidate in candidates}) != len(candidates):
        raise ValueError("symbols must be unique within a ranking")

    known_risk = {
        candidate.symbol: candidate.exclusion
        for candidate in candidates
        if candidate.exclusion is not None
        and candidate.exclusion.unavailable_reason(cutoff) is None
    }
    exclusions = {symbol: risk for symbol, risk in known_risk.items() if risk.value > 0}
    factors: dict[str, dict[str, FactorResult]] = {c.symbol: {} for c in candidates}
    for name, rule in rules.items():
        eligible = {}
        for candidate in candidates:
            symbol = candidate.symbol
            observation = candidate.factors.get(name)
            reason = (
                "missing"
                if observation is None
                else observation.unavailable_reason(cutoff)
            )
            if reason is not None:
                factors[symbol][name] = FactorResult(None, reason=reason)
            elif observation is not None:
                factors[symbol][name] = FactorResult(
                    observation,
                    reason="excluded"
                    if symbol in exclusions
                    else "insufficient_coverage",
                )
                if symbol not in exclusions:
                    eligible[symbol] = Fraction(observation.value) * rule.direction
        for symbol, percentile in midrank_percentiles(eligible).items():
            factors[symbol][name] = FactorResult(
                factors[symbol][name].observation, percentile
            )

    scores: dict[str, Fraction] = {}
    for symbol, breakdown in factors.items():
        weighted = Fraction(0)
        weight_sum = Fraction(0)
        for name, result in breakdown.items():
            if result.percentile is not None:
                weight = Fraction(rules[name].weight)
                weighted += weight * result.percentile
                weight_sum += weight
        if weight_sum:
            scores[symbol] = weighted / weight_sum

    order = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))
    ranks: dict[str, int] = {}
    for index, symbol in enumerate(order):
        previous = order[index - 1]
        ranks[symbol] = (
            ranks[previous]
            if index and scores[previous] == scores[symbol]
            else index + 1
        )
    pending_news = {
        candidate.symbol: candidate.pending_news for candidate in candidates
    }
    return [
        CandidateResult(
            symbol,
            factors[symbol],
            exclusions.get(symbol),
            scores.get(symbol),
            ranks.get(symbol),
            known_risk.get(symbol),
            pending_news[symbol],
        )
        for symbol in order + sorted(factors.keys() - scores.keys())
    ]
