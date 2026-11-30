"""Point-in-time features and outcome calculations for candidate detections."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.services.candidate_scoring.ranking import Observation

MINUTE = timedelta(minutes=1)
PAIR_MINUTES = 5
KR_AUCTION_COLLECTION = timedelta(minutes=30)
# Match the US pre-market forward recorder's allowance for delayed coverage.
LABEL_FINAL_AFTER = timedelta(days=5)
INTRADAY_FACTORS = frozenset(
    {"common_preferred_comovement", "traded_value_acceleration"}
)


@dataclass(frozen=True)
class Minute:
    start: datetime
    first_received_at: datetime
    source: str
    high: Decimal
    low: Decimal
    close: Decimal
    value: Decimal | None
    revised_at: datetime | None = None

    @property
    def observed_at(self) -> datetime:
        return self.revised_at or self.first_received_at


def known_bars(bars: list[Minute], as_of: datetime) -> dict[datetime, Minute]:
    return {
        bar.start: bar
        for bar in bars
        if bar.start + MINUTE <= as_of
        and bar.start <= bar.first_received_at <= bar.observed_at <= as_of
        and all(
            price.is_finite() and price > 0 for price in (bar.high, bar.low, bar.close)
        )
        and bar.low <= bar.close <= bar.high
    }


def minute_starts(start: datetime, end: datetime) -> list[datetime]:
    return [start + index * MINUTE for index in range((end - start) // MINUTE)]


def features(
    symbol: str,
    bars: Mapping[str, list[Minute]],
    partners: Mapping[str, Mapping[str, datetime]],
    opened: datetime,
    cutoff: datetime,
    pair_minutes: int,
) -> tuple[dict[str, Observation], dict]:
    # The scorer's cutoff is exclusive, including when it falls on a minute boundary.
    latest_end = (cutoff - timedelta(microseconds=1)).replace(second=0, microsecond=0)
    starts = minute_starts(opened, latest_end)
    known = {
        code: {
            k: v
            for k, v in known_bars(bars.get(code, []), cutoff).items()
            if v.observed_at < cutoff
        }
        for code in (symbol, *partners.get(symbol, {}))
    }
    observations: dict[str, Observation] = {}
    evidence: dict = {
        "traded_value_acceleration": {
            "value": None,
            "reason": "missing_session_values",
        },
        "common_preferred_comovement": {
            "value": None,
            "reason": "pair_bars_missing" if partners.get(symbol) else "pair_unknown",
        },
    }
    series = [known[symbol].get(start) for start in starts]
    values = [
        bar.value
        for bar in series
        if bar is not None
        and bar.value is not None
        and bar.value.is_finite()
        and bar.value >= 0
    ]
    if len(starts) >= 2 and len(values) == len(starts):
        total = sum(values[:-1])
        if total > 0:
            acceleration = values[-1] * (len(values) - 1) / total
            observations["traded_value_acceleration"] = Observation(
                acceleration,
                latest_end,
                max(bar.observed_at for bar in series if bar is not None),
                "session_minute_traded_value",
            )
            evidence["traded_value_acceleration"] = {
                "value": str(acceleration),
                "latest_value": str(values[-1]),
                "trailing_total": str(total),
                "trailing_minutes": len(values) - 1,
            }
        else:
            evidence["traded_value_acceleration"]["reason"] = "zero_trailing_value"

    move_starts = starts[-(pair_minutes + 1) :]
    pair_results = []
    receipts = []
    for partner, mapped_at in partners.get(symbol, {}).items():
        if len(move_starts) != pair_minutes + 1:
            break
        if mapped_at >= cutoff:
            continue
        legs = [
            [known[code][start] for start in move_starts if start in known[code]]
            for code in (symbol, partner)
        ]
        if any(len(leg) != len(move_starts) for leg in legs):
            continue
        moves = [leg[-1].close / leg[0].close - 1 for leg in legs]
        pair_results.append(
            {
                "partner": partner,
                "returns": [str(move) for move in moves],
                "same_direction": moves[0] * moves[1] > 0,
                "map_observed_at": mapped_at.isoformat(),
            }
        )
        receipts.extend([mapped_at, *(bar.observed_at for leg in legs for bar in leg)])
    # For a common share with several preferred classes, any known match fires;
    # a negative requires coverage of every class.
    if pair_results:
        matched = any(pair["same_direction"] for pair in pair_results)
        evidence["common_preferred_comovement"]["pairs"] = pair_results
        if matched or len(pair_results) == len(partners[symbol]):
            value = Decimal(int(matched))
            observations["common_preferred_comovement"] = Observation(
                value,
                latest_end,
                max(receipts),
                "kr_symbol_universe+session_minute_close",
            )
            evidence["common_preferred_comovement"].update(
                value=str(value), reason=None
            )
    for factor, observation in observations.items():
        evidence[factor].update(
            source=observation.source,
            event_at=observation.event_at.isoformat(),
            first_observed_at=observation.first_observed_at.isoformat(),
        )
    return observations, evidence


def outcome(
    kind: str,
    bars: list[Minute],
    *,
    detected_at: datetime,
    opened: datetime,
    closed: datetime,
    label_at: datetime,
    price: Decimal | None,
    previous_close: Decimal | None,
    kr_auction: bool,
) -> dict | None:
    end = closed if kind == "session" else detected_at + int(kind) * MINUTE
    # The KRX correction collector can observe the close in the first 30
    # minutes after the bell. Wait out that window before freezing an auction label.
    ready_at = (
        max(end, closed + KR_AUCTION_COLLECTION)
        if kr_auction and end >= closed
        else end
    )
    if (
        kind != "session"
        and ready_at < closed
        and ready_at != ready_at.replace(second=0, microsecond=0)
    ):
        ready_at = ready_at.replace(second=0, microsecond=0) + MINUTE
    if label_at < ready_at:
        return None
    coverage_pending = label_at < ready_at + LABEL_FINAL_AFTER
    known = known_bars(bars, label_at)
    # The 15:30 KRX closing auction is an event at session close. The
    # corrected bar requires both its first receipt and its revision by label time.
    auction = known.get(closed) if kr_auction else None
    if auction is not None and auction.revised_at is None:
        auction = None
    if kind == "session":
        first = None
        first_start = None
        reason = (
            "previous_close_unknown"
            if previous_close is None
            else "minute_coverage_missing"
        )
        if previous_close is not None:
            starts = minute_starts(opened, closed) + ([closed] if kr_auction else [])
            for start in starts:
                bar = auction if start == closed else known.get(start)
                if bar is None:
                    break
                if bar.high >= previous_close * Decimal("1.05"):
                    first_start = start
                    first = min(start + MINUTE, closed)
                    reason = None
                    break
            else:
                reason = "threshold_not_reached"
        final = auction if kr_auction else known.get(closed - MINUTE)
        if coverage_pending and (
            reason == "minute_coverage_missing" or (price is not None and final is None)
        ):
            return None
        return {
            "first_plus_five_at": first.isoformat() if first is not None else None,
            "first_plus_five_reason": reason,
            "first_plus_five_bar_start": first_start.isoformat()
            if first_start is not None
            else None,
            "lead_seconds": (first - detected_at).total_seconds()
            if first is not None
            else None,
            "lead_seconds_bounds": [
                (first_start - detected_at).total_seconds(),
                (first - detected_at).total_seconds(),
            ]
            if first_start is not None and first is not None
            else None,
            "close_return": str(final.close / price - 1) if final and price else None,
            "close_reason": "price_unknown"
            if price is None
            else "close_bar_missing"
            if final is None
            else None,
        }

    # A partial boundary bar can bound the answer, but its extremes may
    # have occurred outside the requested window. Preserve that uncertainty.
    window_end = min(end, closed)
    floor = detected_at.replace(second=0, microsecond=0)
    ceiling = window_end.replace(second=0, microsecond=0)
    if ceiling < window_end:
        ceiling += MINUTE
    starts = minute_starts(floor, ceiling)
    whole = [
        known[t]
        for t in starts
        if t in known and detected_at <= t and t + MINUTE <= window_end
    ]
    observed = [known[t] for t in starts if t in known]
    if auction is not None and end >= closed:
        whole.append(auction)
        observed.append(auction)

    result = {
        "max_return": None,
        "min_return": None,
        "max_return_bounds": None,
        "min_return_bounds": None,
        "reason": None,
        "closing_auction_included": end >= closed and auction is not None,
    }
    if price is None:
        return {**result, "reason": "price_unknown"}
    if (
        not whole
        or any(t not in known for t in starts)
        or (kr_auction and end >= closed and auction is None)
    ):
        if coverage_pending:
            return None
        return {**result, "reason": "minute_coverage_missing"}

    max_bounds = [
        max(bar.high for bar in whole) / price - 1,
        max(bar.high for bar in observed) / price - 1,
    ]
    min_bounds = [
        min(bar.low for bar in observed) / price - 1,
        min(bar.low for bar in whole) / price - 1,
    ]
    exact_max = max_bounds[0] == max_bounds[1]
    exact_min = min_bounds[0] == min_bounds[1]
    return {
        **result,
        "max_return": str(max_bounds[0]) if exact_max else None,
        "min_return": str(min_bounds[0]) if exact_min else None,
        "max_return_bounds": list(map(str, max_bounds)),
        "min_return_bounds": list(map(str, min_bounds)),
        "reason": None
        if exact_max and exact_min
        else "partial_boundary_extrema_unknown",
    }
