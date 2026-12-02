"""Pure stage judgements of the KR symbol funnel (hk 8013).

No clock, no database. Every function maps stored facts to one ``StageRow``.
A value the store cannot prove is ``unknown`` with the missing source named;
nothing is guessed and nothing is filled with zero.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.services.kr_symbol_funnel.vocabulary import (
    FIRST_MINUTE_MAX_LAG_SECONDS,
    PLAN_WATCH_MISSING_SOURCE,
    PLAN_WATCH_REASON,
    REASONS,
    SessionSpec,
)

ONE_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class StageRow:
    stage: str
    state: str
    reason: str | None = None
    known_at: datetime | None = None
    missing_source: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.state in ("passed", "not_reached"):
            assert self.reason is None
        elif self.state == "unknown":
            assert self.reason == "unknown" and self.missing_source
        else:
            assert self.reason in REASONS and self.reason != "unknown"


def passed(stage: str, known_at: datetime | None = None, **detail: Any) -> StageRow:
    return StageRow(stage, "passed", known_at=known_at, detail=detail)


def blocked(
    stage: str, reason: str, known_at: datetime | None = None, **detail: Any
) -> StageRow:
    return StageRow(stage, "blocked", reason, known_at=known_at, detail=detail)


def unknown(stage: str, missing_source: str, **detail: Any) -> StageRow:
    return StageRow(
        stage, "unknown", "unknown", missing_source=missing_source, detail=detail
    )


def not_reached(stage: str, because: str) -> StageRow:
    return StageRow(stage, "not_reached", detail={"because": because})


# ------------------------------------------------------------------- facts


@dataclass(frozen=True, slots=True)
class EligibilityFacts:
    """``public.kr_symbol_universe`` row: ``nxt_eligible`` is None when unset."""

    universe_row: bool
    nxt_eligible: bool | None


@dataclass(frozen=True, slots=True)
class MinuteFacts:
    """Stored minute rows of one venue/segment for the day.

    ``collector_symbols`` counts the symbols stored for that venue/segment on
    the day (any symbol): zero means the collector wrote nothing there.
    """

    rows: int
    first_bar: datetime | None
    first_receipt: datetime | None
    collector_symbols: int


@dataclass(frozen=True, slots=True)
class OriginFacts:
    """Stored sources that would admit the symbol to the collection targets."""

    pick_log: bool
    first_capture: bool
    holdings: bool
    fixed_list: bool


@dataclass(frozen=True, slots=True)
class ScoringFact:
    """One stored scoring run and the symbol's buy-board row in it (or none)."""

    run_id: str
    cutoff_at: datetime
    stored_at: datetime
    policy: str | None
    on_board: bool
    rank: int | None = None
    readiness: float | None = None
    pending_news: int | None = None
    unavailable: str | None = None
    exclusion: str | None = None
    not_used: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PlanFact:
    plan_id: int
    market: str
    state: str
    reason_code: str | None
    buy_limit_price: Decimal | None
    valid_until: datetime | None
    cutoff_at: datetime
    observed_at: datetime
    mock_only: bool
    scoring_rank: int | None


@dataclass(frozen=True, slots=True)
class OutcomeFact:
    """The hk 7974 first-event verdict for one plan (``touch, not a fill``)."""

    outcome: str
    reason: str | None
    touched_at: datetime | None


@dataclass(frozen=True, slots=True)
class OrderFact:
    """One order or fill record of the symbol: ``state`` is a closed word."""

    source: str
    ref: str
    state: str  # filled | partial | open | refused | rejected | cancelled | unknown
    at: datetime
    detail: str | None = None


# ------------------------------------------------------------------ stages


def judge_nxt_eligibility(
    session: SessionSpec, facts: EligibilityFacts | None
) -> StageRow:
    stage = "nxt_eligibility"
    if not session.is_nxt:
        return passed(stage, applies=False)
    if facts is None or not facts.universe_row:
        return unknown(stage, "public.kr_symbol_universe (no row for the symbol)")
    if facts.nxt_eligible is None:
        return unknown(stage, "public.kr_symbol_universe.nxt_eligible (NULL)")
    if facts.nxt_eligible:
        return passed(stage, applies=True, nxt_eligible=True)
    return blocked(stage, "not_targeted", nxt_eligible=False)


def judge_collection_target(
    session: SessionSpec, minutes: MinuteFacts, origins: OriginFacts
) -> StageRow:
    stage = "collection_target"
    listed = sorted(name for name, hit in _origin_items(origins) if hit)
    if minutes.rows:
        return passed(
            stage,
            minutes.first_receipt,
            rows=minutes.rows,
            origins=listed,
        )
    if minutes.collector_symbols == 0:
        return unknown(
            stage,
            f"research.kr_candles_1m ({session.venue}/{session.segment}: "
            "no row for any symbol, so no collector run is proven)",
            origins=listed,
        )
    if listed:
        return unknown(
            stage,
            "collector targets_report (a stored origin lists the symbol but no "
            "minute row exists: cut by budget, no trades or a failed fetch; "
            "the run report is not stored)",
            origins=listed,
            collector_symbols=minutes.collector_symbols,
        )
    return blocked(
        stage,
        "not_targeted",
        origins=[],
        collector_symbols=minutes.collector_symbols,
        unchecked_origins=["manual_holdings_unreadable_here"],
    )


def judge_first_minute(
    session: SessionSpec,
    minutes: MinuteFacts,
    *,
    first_quote_at: datetime | None = None,
    quote_source: str = "not_read",
) -> StageRow:
    stage = "first_minute"
    quote = {
        "first_quote_at": first_quote_at.isoformat() if first_quote_at else None,
        "first_quote_source": quote_source,
    }
    if not minutes.rows or minutes.first_bar is None or minutes.first_receipt is None:
        return unknown(
            stage,
            f"research.kr_candles_1m ({session.venue}/{session.segment}: "
            "no stored minute for the symbol)",
            **quote,
        )
    lag = (minutes.first_receipt - (minutes.first_bar + ONE_MINUTE)).total_seconds()
    detail = {
        "first_bar": minutes.first_bar.isoformat(),
        "first_receipt": minutes.first_receipt.isoformat(),
        "receipt_lag_seconds": int(lag),
        "max_lag_seconds": FIRST_MINUTE_MAX_LAG_SECONDS,
        **quote,
    }
    if lag > FIRST_MINUTE_MAX_LAG_SECONDS:
        return blocked(stage, "delayed", minutes.first_receipt, **detail)
    return passed(stage, minutes.first_receipt, **detail)


def judge_candidate_scoring(
    runs: Sequence[ScoringFact], day_start: datetime
) -> StageRow:
    """Judge the scoring runs known by the session's end (oldest first).

    A rank in any run stored on the session day passes. Otherwise the latest
    run explains it; a symbol absent from that run's buy board was never a
    candidate. No run at all is ``unknown``: the failed attempts of a run that
    never completed are not stored (hk 8012).
    """
    stage = "candidate_scoring"
    if not runs:
        return unknown(
            stage,
            "review.candidate_scoring_runs (no KR run stored before the session "
            "ended; failed attempts are not stored)",
        )
    ranked_today = [r for r in runs if r.rank is not None and r.cutoff_at >= day_start]
    if ranked_today:
        best = min(ranked_today, key=lambda r: (r.rank, r.cutoff_at))
        return passed(
            stage,
            best.stored_at,
            run_id=best.run_id,
            rank=best.rank,
            cutoff_at=best.cutoff_at.isoformat(),
            runs_considered=len(runs),
        )
    latest = runs[-1]
    base = {
        "run_id": latest.run_id,
        "cutoff_at": latest.cutoff_at.isoformat(),
        "runs_considered": len(runs),
        "policy": latest.policy,
    }
    if not latest.on_board:
        return blocked(stage, "not_targeted", latest.stored_at, **base)
    detail = {
        **base,
        "readiness": latest.readiness,
        "pending_news": latest.pending_news,
        "unavailable": latest.unavailable,
        "exclusion": latest.exclusion,
        "factors_not_used": list(latest.not_used),
    }
    if latest.rank is not None:
        # Ranked only in a run before the session day: still a candidate.
        return passed(stage, latest.stored_at, rank=latest.rank, **base)
    if latest.exclusion is not None or latest.unavailable == "excluded":
        return blocked(stage, "policy_hold", latest.stored_at, **detail)
    if latest.unavailable == "below_minimum_readiness" and latest.pending_news:
        return blocked(stage, "delayed", latest.stored_at, **detail)
    missing = latest.unavailable or "no_rank_reason_stored"
    return unknown(
        stage,
        f"review.candidate_scoring_runs payload ({missing}"
        + (
            f"; factors not used: {', '.join(latest.not_used)}"
            if latest.not_used
            else ""
        )
        + ")",
        **detail,
    )


def judge_level_plan(
    plan: PlanFact | None, *, batch_in_force: bool, scoring_rank: int | None
) -> StageRow:
    stage = "level_plan"
    if plan is None:
        if not batch_in_force:
            return unknown(
                stage,
                "public.level_plan_batches (no batch of this plan market stored "
                "before the session ended; the producer run is not stored)",
            )
        return blocked(stage, "not_targeted", scoring_rank=scoring_rank)
    base = {
        "plan_id": plan.plan_id,
        "plan_market": plan.market,
        "plan_state": plan.state,
        "reason_code": plan.reason_code,
        "buy_limit_price": _text(plan.buy_limit_price),
        "valid_until": plan.valid_until.isoformat() if plan.valid_until else None,
        "mock_only": plan.mock_only,
    }
    if plan.state == "active":
        return passed(stage, plan.observed_at, **base)
    reason = PLAN_WATCH_REASON.get(plan.reason_code or "")
    if reason in ("policy_hold", "delayed"):
        return blocked(stage, reason, plan.observed_at, **base)
    code = plan.reason_code or "no_reason_code_stored"
    return unknown(
        stage,
        PLAN_WATCH_MISSING_SOURCE.get(code, f"public.level_plans.reason_code ({code})"),
        **base,
    )


def judge_trigger_order(
    session: SessionSpec,
    plan: PlanFact | None,
    outcome: OutcomeFact | None,
    orders: Sequence[OrderFact],
    session_start: datetime,
    session_end: datetime,
) -> StageRow:
    stage = "trigger_order"
    if plan is None or plan.state != "active":
        return not_reached(stage, "level_plan")
    if outcome is None:
        return unknown(stage, "public.level_plans outcome (not evaluated)")
    touched = outcome.touched_at
    base = {
        "outcome": outcome.outcome,
        "outcome_reason": outcome.reason,
        "touched_at": touched.isoformat() if touched else None,
        "touch_label": "touch, not a fill" if touched else None,
    }
    in_window = [o for o in orders if session_start <= o.at < session_end]
    if in_window:
        return _judge_orders(stage, in_window, base)
    if outcome.outcome in ("no_minute_bars", "not_evaluated"):
        return unknown(
            stage,
            f"research.kr_candles_1m ({session.venue}/{session.segment}: "
            f"{outcome.outcome})",
            **base,
        )
    if outcome.outcome == "excluded_unreconciled_close":
        return unknown(
            stage,
            "public.krx_official_daily (close does not match the plan input)",
            **base,
        )
    if touched is None:
        if outcome.outcome == "pending" and outcome.reason:
            return blocked(stage, "delayed", **base)
        if outcome.outcome in ("pending", "not_touched"):
            return blocked(stage, "condition_not_met", **base)
        return unknown(stage, f"outcome {outcome.outcome} without a touch", **base)
    if touched < session_start or touched >= session_end:
        return unknown(
            stage,
            "order journal row (the limit was touched outside this session; "
            "no order stored in it)",
            **base,
        )
    return unknown(
        stage,
        "order journal row (the limit was touched but no order or fill record "
        "exists: a touch is not a fill)",
        **base,
    )


def _judge_orders(stage: str, orders: Sequence[OrderFact], base: dict) -> StageRow:
    items = [
        {"source": o.source, "ref": o.ref, "state": o.state, "at": o.at.isoformat()}
        for o in sorted(orders, key=lambda o: (o.at, o.source, o.ref))
    ]
    base = {**base, "orders": items}
    states = {o.state for o in orders}
    first = min(o.at for o in orders)
    if "filled" in states:
        return passed(stage, first, **base)
    if states <= {"refused"}:
        return blocked(stage, "policy_hold", first, **base)
    if states & {"open", "partial", "rejected", "cancelled"}:
        return blocked(stage, "order_unfilled", first, **base)
    return unknown(stage, "order journal state (unclassified order state)", **base)


def verdict(rows: Sequence[StageRow]) -> StageRow:
    """The first stage that is not ``passed``; all passed means it was bought."""
    for row in rows:
        if row.state == "passed" or row.state == "not_reached":
            continue
        return StageRow(
            "verdict",
            row.state,
            row.reason,
            known_at=row.known_at,
            missing_source=row.missing_source,
            detail={"blocking_stage": row.stage},
        )
    return StageRow("verdict", "passed", detail={"blocking_stage": None})


def _origin_items(origins: OriginFacts) -> list[tuple[str, bool]]:
    return [
        ("pick_log", origins.pick_log),
        ("first_capture", origins.first_capture),
        ("holdings", origins.holdings),
        ("fixed_list", origins.fixed_list),
    ]


def _text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")
