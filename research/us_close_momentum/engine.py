"""Pure, Decimal-based US close-momentum exploration engine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from research.orb_replay.rules import ET, Bar

WINDOW_MINUTES = tuple(range(15 * 60, 16 * 60))
LABEL_MINUTES = tuple(range(15 * 60 + 30, 16 * 60))
COSTS_BP = (0, 2, 5)
LARGE_MOVE = Decimal("0.01")
_BP = Decimal(10_000)


@dataclass(frozen=True)
class CostOutcome:
    cost_bp: int
    net_bp: Decimal


@dataclass(frozen=True)
class SessionOutcome:
    symbol: str
    session_date: date
    status: Literal["scored", "non_entry", "incomplete"]
    reason: str | None
    prior_close: Decimal | None
    decision_open: Decimal | None
    exit_close: Decimal | None
    feature_return: Decimal | None
    label_return: Decimal | None
    large_move: bool | None
    directional_gross_bp: Decimal | None
    costs: tuple[CostOutcome, ...]


def _bars_by_minute(
    session_date: date, bars: Sequence[Bar]
) -> tuple[dict[int, Bar], str | None]:
    indexed: dict[int, Bar] = {}
    for bar in bars:
        local = bar.start.astimezone(ET)
        minute = local.hour * 60 + local.minute
        if local.date() != session_date or minute not in WINDOW_MINUTES:
            continue
        if minute in indexed:
            return {}, "duplicate_bars"
        prices = (bar.open, bar.high, bar.low, bar.close)
        if any(not value.is_finite() or value <= 0 for value in prices):
            return {}, "invalid_price"
        if (
            bar.high < bar.low
            or bar.high < max(bar.open, bar.close)
            or bar.low > min(bar.open, bar.close)
        ):
            return {}, "invalid_ohlc"
        indexed[minute] = bar
    missing = [minute for minute in WINDOW_MINUTES if minute not in indexed]
    if missing:
        return indexed, "missing_bars"
    return indexed, None


def _session_close(session_date: date, bars: Sequence[Bar]) -> Decimal | None:
    indexed, error = _bars_by_minute(session_date, bars)
    if error:
        return None
    return indexed[WINDOW_MINUTES[-1]].close


def evaluate_session(
    symbol: str,
    session_date: date,
    bars: Sequence[Bar],
    *,
    prior_close: Decimal | None,
) -> SessionOutcome:
    """Score one regular XNYS session; unavailable inputs remain UNKNOWN."""
    indexed, error = _bars_by_minute(session_date, bars)
    empty = {
        "symbol": symbol,
        "session_date": session_date,
        "reason": error,
        "prior_close": prior_close,
        "decision_open": None,
        "exit_close": None,
        "feature_return": None,
        "label_return": None,
        "large_move": None,
        "directional_gross_bp": None,
        "costs": (),
    }
    if error:
        return SessionOutcome(status="incomplete", **empty)
    if prior_close is None or not prior_close.is_finite() or prior_close <= 0:
        return SessionOutcome(
            status="incomplete", **{**empty, "reason": "missing_prior_close"}
        )

    decision_open = indexed[15 * 60 + 30].open
    exit_close = indexed[15 * 60 + 59].close
    feature_return = decision_open / prior_close - 1
    label_return = exit_close / decision_open - 1
    large_move = abs(feature_return) >= LARGE_MOVE
    if feature_return == 0:
        return SessionOutcome(
            symbol=symbol,
            session_date=session_date,
            status="non_entry",
            reason="zero_momentum",
            prior_close=prior_close,
            decision_open=decision_open,
            exit_close=exit_close,
            feature_return=feature_return,
            label_return=label_return,
            large_move=large_move,
            directional_gross_bp=Decimal(0),
            costs=tuple(CostOutcome(cost, Decimal(0)) for cost in COSTS_BP),
        )

    direction = Decimal(1) if feature_return > 0 else Decimal(-1)
    gross_bp = direction * label_return * _BP
    return SessionOutcome(
        symbol=symbol,
        session_date=session_date,
        status="scored",
        reason=None,
        prior_close=prior_close,
        decision_open=decision_open,
        exit_close=exit_close,
        feature_return=feature_return,
        label_return=label_return,
        large_move=large_move,
        directional_gross_bp=gross_bp,
        costs=tuple(CostOutcome(cost, gross_bp - cost) for cost in COSTS_BP),
    )


def evaluate_symbol(
    symbol: str,
    sessions: Sequence[date],
    bars_by_day: Mapping[date, Sequence[Bar]],
) -> tuple[SessionOutcome, ...]:
    """Evaluate sorted XNYS sessions using the preceding session's captured close."""
    ordered = sorted(sessions)
    if len(set(ordered)) != len(ordered):
        raise ValueError("sessions must be unique")
    outcomes: list[SessionOutcome] = []
    previous_day: date | None = None
    for session_date in ordered:
        prior_close = (
            _session_close(previous_day, bars_by_day.get(previous_day, ()))
            if previous_day is not None
            else None
        )
        outcomes.append(
            evaluate_session(
                symbol,
                session_date,
                bars_by_day.get(session_date, ()),
                prior_close=prior_close,
            )
        )
        previous_day = session_date
    return tuple(outcomes)


def summarize(outcomes: Sequence[SessionOutcome]) -> dict[str, object]:
    """Return descriptive A metrics without turning missing observations into zero."""
    scored = [item for item in outcomes if item.status == "scored"]
    complete = [item for item in outcomes if item.status != "incomplete"]
    large = [item for item in scored if item.large_move]
    by_cost: dict[str, dict[str, str | int | None]] = {}
    for cost in COSTS_BP:
        values = [
            result.net_bp
            for item in scored
            for result in item.costs
            if result.cost_bp == cost
        ]
        large_values = [
            result.net_bp
            for item in large
            for result in item.costs
            if result.cost_bp == cost
        ]
        by_cost[str(cost)] = {
            "entered_sessions": len(values),
            "mean_net_bp": str(sum(values, Decimal(0)) / len(values))
            if values
            else None,
            "large_move_sessions": len(large_values),
            "large_move_mean_net_bp": (
                str(sum(large_values, Decimal(0)) / len(large_values))
                if large_values
                else None
            ),
        }
    reasons: dict[str, int] = {}
    for item in outcomes:
        if item.status == "incomplete":
            reason = item.reason or "unknown"
            reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "sessions": len(outcomes),
        "complete_sessions": len(complete),
        "entered_sessions": len(scored),
        "non_entry_days": sum(item.status == "non_entry" for item in outcomes),
        "incomplete_sessions": len(outcomes)
        - len(scored)
        - sum(item.status == "non_entry" for item in outcomes),
        "incomplete_reasons": dict(sorted(reasons.items())),
        "directional_hit_rate": (
            str(
                Decimal(sum(item.directional_gross_bp > 0 for item in scored))
                / len(scored)
            )
            if scored
            else None
        ),
        "A_price_only": by_cost,
        "B_price_plus_rebalance_condition": {
            "status": "not_evaluated",
            "reason": "public leveraged-ETF AUM-derived condition is absent from this corpus",
        },
        "C_matched_price_filter": {
            "status": "not_evaluated",
            "reason": "B is not evaluated, so no matched entry count or exposure exists",
        },
    }
