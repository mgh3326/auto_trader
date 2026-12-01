"""Pure point-in-time cross-sectional ranking and replay."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from app.core.percentile import midrank_percentiles

Side = Literal["buy", "sell"]
# Boards of one run. ``sell`` reduces confirmed non-parking holdings; parking
# instruments rank only on ``cash_raising`` as funding for ranked buys; on the
# USD-M futures market, closing a confirmed position and opening a new short
# are separate boards.
Board = Literal["buy", "sell", "cash_raising", "futures_close", "futures_short"]
BOARDS: tuple[Board, ...] = (
    "buy",
    "sell",
    "cash_raising",
    "futures_close",
    "futures_short",
)
AssetExclusionReason = Literal["leveraged_or_inverse_etf", "stablecoin"]


@dataclass(frozen=True)
class Observation:
    value: Decimal
    event_at: datetime
    first_observed_at: datetime
    source: str
    include_receipt_at_cutoff: bool = False
    stale: bool = False

    def unavailable_reason(self, cutoff: datetime) -> str | None:
        if (
            self.event_at.utcoffset() is None
            or self.first_observed_at.utcoffset() is None
        ):
            return "timestamp_unproven"
        if self.event_at >= cutoff:
            return "event_at_or_after_cutoff"
        if self.first_observed_at > cutoff or (
            self.first_observed_at == cutoff and not self.include_receipt_at_cutoff
        ):
            return "observed_at_or_after_cutoff"
        if not self.value.is_finite():
            return "invalid_value"
        return "missing" if self.stale else None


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
    asset_exclusion: AssetExclusionReason | None = None
    # Why a factor the candidate has no value for is unused; one of the
    # provisional reasons. Provisional factors only (hk 7904).
    factor_reasons: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FactorResult:
    observation: Observation | None
    percentile: Fraction | None = None
    reason: str | None = None
    usage: Literal["used", "present_but_stale", "missing"] = "used"


def _unavailable_factor(observation: Observation | None, reason: str) -> FactorResult:
    return FactorResult(
        None,
        reason=reason,
        usage="present_but_stale"
        if reason == "missing" and observation is not None and observation.stale
        else "missing",
    )


@dataclass(frozen=True)
class CandidateResult:
    symbol: str
    factors: Mapping[str, FactorResult]
    exclusion: Observation | None
    score: Fraction | None
    rank: int | None
    market_risk: Observation | None
    pending_news: int | None
    asset_exclusion: AssetExclusionReason | None = None
    readiness: Fraction | None = None
    score_unavailable_reason: str | None = None


def rank_candidates(
    candidates: Sequence[Candidate],
    cutoff: datetime,
    rules: Mapping[str, FactorRule],
    *,
    applicable: set[str] | None = None,
    minimum_readiness: Decimal = Decimal(0),
    required_factors: Sequence[str] = (),
    held_reason: str | None = None,
) -> list[CandidateResult]:
    """Rank one market and side. Store exact scores and explicit missing reasons.

    ``held_reason`` keeps every row unranked with that reason; factors and
    readiness are still recorded.
    """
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
    exclusions_by_asset = {
        candidate.symbol: candidate.asset_exclusion
        for candidate in candidates
        if candidate.asset_exclusion is not None
    }
    excluded = exclusions.keys() | exclusions_by_asset.keys()
    applicable = set(rules) if applicable is None else applicable
    factors: dict[str, dict[str, FactorResult]] = {c.symbol: {} for c in candidates}
    for name, rule in rules.items():
        eligible = {}
        for candidate in candidates:
            symbol = candidate.symbol
            observation = candidate.factors.get(name)
            reason = (
                candidate.factor_reasons.get(name, "missing")
                if observation is None
                else observation.unavailable_reason(cutoff)
            )
            if reason is not None:
                factors[symbol][name] = _unavailable_factor(observation, reason)
            elif observation is not None:
                factors[symbol][name] = FactorResult(
                    observation,
                    reason="excluded"
                    if symbol in excluded
                    else "insufficient_coverage",
                )
                if symbol not in excluded:
                    eligible[symbol] = Fraction(observation.value) * rule.direction
        for symbol, percentile in midrank_percentiles(eligible).items():
            factors[symbol][name] = FactorResult(
                factors[symbol][name].observation, percentile
            )

    scores: dict[str, Fraction] = {}
    readiness: dict[str, Fraction] = {}
    unavailable: dict[str, str] = {}
    for candidate in candidates:
        symbol = candidate.symbol
        breakdown = factors[symbol]
        if candidate.pending_news is not None:
            total = len(applicable) + candidate.pending_news
            if total:
                present = sum(
                    breakdown[name].observation is not None for name in applicable
                )
                readiness[symbol] = Fraction(present, total)
        if held_reason is not None:
            unavailable[symbol] = held_reason
            continue
        if symbol in excluded:
            unavailable[symbol] = "excluded"
            continue
        missing_required = next(
            (name for name in required_factors if breakdown[name].observation is None),
            None,
        )
        if missing_required is not None:
            unavailable[symbol] = f"required_factor_missing:{missing_required}"
            continue
        if minimum_readiness and symbol not in readiness:
            unavailable[symbol] = "readiness_unknown"
            continue
        if readiness.get(symbol, Fraction(0)) < minimum_readiness:
            unavailable[symbol] = "below_minimum_readiness"
            continue
        weighted = Fraction(0)
        weight_sum = Fraction(0)
        for name, result in breakdown.items():
            if result.percentile is not None:
                weight = Fraction(rules[name].weight)
                weighted += weight * result.percentile
                weight_sum += weight
        if weight_sum:
            scores[symbol] = weighted / weight_sum
        else:
            unavailable[symbol] = "no_comparable_factors"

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
            exclusions_by_asset.get(symbol),
            readiness.get(symbol),
            unavailable.get(symbol),
        )
        for symbol in order + sorted(factors.keys() - scores.keys())
    ]


def rank_funding(
    candidates: Sequence[Candidate],
    cutoff: datetime,
    order_factor: str,
    *,
    held_reason: str | None = None,
) -> list[CandidateResult]:
    """Order parking holdings as funding sources, highest order factor first.

    The score is the order factor's value at the cutoff, never a trend view.
    Rows without a usable value, or with known market risk, stay unranked.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must include a timezone")
    if len({candidate.symbol for candidate in candidates}) != len(candidates):
        raise ValueError("symbols must be unique within a ranking")
    results: dict[str, CandidateResult] = {}
    scores: dict[str, Fraction] = {}
    for candidate in candidates:
        observation = candidate.factors.get(order_factor)
        reason = (
            "missing" if observation is None else observation.unavailable_reason(cutoff)
        )
        risk = candidate.exclusion
        known_risk = (
            risk
            if risk is not None and risk.unavailable_reason(cutoff) is None
            else None
        )
        excluded = (
            known_risk if known_risk is not None and known_risk.value > 0 else None
        )
        unavailable = held_reason
        if unavailable is None and excluded is not None:
            unavailable = "excluded"
        if unavailable is None and reason is not None:
            unavailable = f"required_factor_missing:{order_factor}"
        if unavailable is None and observation is not None:
            scores[candidate.symbol] = Fraction(observation.value)
        results[candidate.symbol] = CandidateResult(
            candidate.symbol,
            {
                order_factor: FactorResult(observation)
                if reason is None
                else _unavailable_factor(observation, reason)
            },
            excluded,
            None,
            None,
            known_risk,
            0,
            None,
            Fraction(int(reason is None)),
            unavailable,
        )
    order = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))
    ranked: list[CandidateResult] = []
    for index, symbol in enumerate(order):
        rank = (
            ranked[-1].rank
            if index and scores[order[index - 1]] == scores[symbol]
            else index + 1
        )
        row = results[symbol]
        ranked.append(
            CandidateResult(
                row.symbol,
                row.factors,
                row.exclusion,
                scores[symbol],
                rank,
                row.market_risk,
                row.pending_news,
                row.asset_exclusion,
                row.readiness,
                None,
            )
        )
    return ranked + [
        results[symbol] for symbol in sorted(results.keys() - scores.keys())
    ]
