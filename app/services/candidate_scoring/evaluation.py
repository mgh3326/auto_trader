"""Forward-return attachment and cross-sectional rank diagnostics."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import sqrt

from app.core.percentile import midrank_percentiles
from app.services.candidate_scoring.ranking import Side


@dataclass(frozen=True)
class Diagnostics:
    sample_size: int
    rank_ic: float | None
    decile_spread: Fraction | None


def net_returns(
    prices: Mapping[str, tuple[Decimal, Decimal]],
    side: Side,
    round_trip_bps: Decimal,
) -> dict[str, Fraction]:
    """Compute signed close-to-close returns, net of round-trip cost."""
    if not round_trip_bps.is_finite() or round_trip_bps < 0:
        raise ValueError("round-trip cost must be finite and nonnegative")
    sign = 1 if side == "buy" else -1
    cost = Fraction(round_trip_bps) / 10_000
    return {
        symbol: sign * (Fraction(end) / Fraction(start) - 1) - cost
        for symbol, (start, end) in prices.items()
        if start.is_finite() and end.is_finite() and start > 0 and end > 0
    }


def diagnostics(
    scores: Mapping[str, Fraction], returns: Mapping[str, Fraction]
) -> Diagnostics:
    symbols = sorted(scores.keys() & returns.keys())
    count = len(symbols)
    if count < 2:
        return Diagnostics(count, None, None)
    ranked_scores = midrank_percentiles({s: scores[s] for s in symbols})
    ranked_returns = midrank_percentiles({s: returns[s] for s in symbols})
    # Cross-sectional midranks always have mean 1/2, including ties.
    half = Fraction(1, 2)
    x = [ranked_scores[s] - half for s in symbols]
    y = [ranked_returns[s] - half for s in symbols]
    variance = sum(value * value for value in x) * sum(value * value for value in y)
    ic = (
        float(sum(a * b for a, b in zip(x, y, strict=True))) / sqrt(float(variance))
        if variance
        else None
    )
    ordered = sorted(symbols, key=scores.__getitem__)
    decile = count // 10
    spread = None
    if decile and scores[ordered[decile - 1]] < scores[ordered[-decile]]:
        low_boundary = scores[ordered[decile - 1]]
        high_boundary = scores[ordered[-decile]]
        low = [returns[s] for s in ordered if scores[s] <= low_boundary]
        high = [returns[s] for s in ordered if scores[s] >= high_boundary]
        spread = sum(high) / len(high) - sum(low) / len(low)
    return Diagnostics(count, ic, spread)
