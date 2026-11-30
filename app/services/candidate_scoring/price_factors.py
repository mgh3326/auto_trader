"""Price factors from admissible, closed daily candles."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.services.candidate_scoring.ranking import Observation


@dataclass(frozen=True)
class Bar:
    close: Decimal
    low: Decimal
    turnover: Decimal | None
    event_at: datetime
    first_observed_at: datetime
    source: str


def price_factors(bars: Sequence[Bar], cutoff: datetime) -> dict[str, Observation]:
    """Latest close vs prior closes, 20-bar support and 14-change simple RSI."""
    eligible = sorted(
        (
            bar
            for bar in bars
            if bar.event_at.utcoffset() is not None
            and bar.first_observed_at.utcoffset() is not None
            and bar.event_at < cutoff
            and bar.first_observed_at < cutoff
            and bar.close.is_finite()
            and bar.close > 0
            and bar.low.is_finite()
            and bar.low > 0
        ),
        key=lambda bar: bar.event_at,
    )
    if not eligible:
        return {}
    if len({bar.event_at for bar in eligible}) != len(eligible):
        raise ValueError("daily bars must be unique per session")
    latest = eligible[-1]
    result: dict[str, Observation] = {}

    def record(name: str, value: Decimal, window: Sequence[Bar]) -> None:
        result[name] = Observation(
            value,
            latest.event_at,
            max(bar.first_observed_at for bar in window),
            ",".join(sorted({bar.source for bar in window})),
        )

    if (
        latest.turnover is not None
        and latest.turnover.is_finite()
        and latest.turnover >= 0
    ):
        record("turnover", latest.turnover, [latest])
    if len(eligible) >= 6:
        window = eligible[-6:]
        record("momentum", latest.close / window[0].close - 1, window)
    if len(eligible) >= 15:
        window = eligible[-15:]
        changes = [
            right.close - left.close
            for left, right in zip(window[:-1], window[1:], strict=True)
        ]
        absolute = sum(abs(change) for change in changes)
        if absolute:
            gains = sum(change for change in changes if change > 0)
            record("rsi", Decimal(100) * gains / absolute, window)
        else:
            record("rsi", Decimal(50), window)
    if len(eligible) >= 20:
        window = eligible[-20:]
        record(
            "distance_to_support",
            latest.close / min(bar.low for bar in window) - 1,
            window,
        )
        returns = [
            right.close / left.close - 1
            for left, right in zip(window[:-1], window[1:], strict=True)
        ]
        mean = sum(returns) / len(returns)
        variance = sum((value - mean) ** 2 for value in returns) / len(returns)
        record("volatility", variance.sqrt(), window)
    return result
