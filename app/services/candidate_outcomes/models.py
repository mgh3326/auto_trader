"""Closed vocabulary and response models of candidate outcomes (hk 8468)."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.services.level_plans.outcomes import OutcomeMarket, OutcomeReport, WireDecimal

CandidateClass = Literal[
    "no_plan",
    "condition_not_met",
    "order_refused",
    "unfilled",
    "partially_filled",
    "filled",
    "held",
]

#: Why the outcome is what it is. The last block is the reasons an outcome is
#: ``null``: the stored evidence cannot decide, and it is never read as a miss.
OutcomeReason = Literal[
    # no_plan
    "no_plan_batch",
    "scoring_row_unranked",
    "not_selected_for_plan",
    "plan_built_from_other_row",
    "plan_watch",
    # held
    "hold_decision",
    # condition_not_met
    "window_open",
    "window_expired",
    "target_reached_before_entry",
    # unfilled / partially_filled / filled
    "touched_without_order",
    "order_working",
    "order_closed_unfilled",
    "send_unresolved",
    "order_closed",
    "full_quantity",
    # order_refused
    "refused_before_send",
    "rejected_by_venue",
    # outcome is null
    "collection_coverage_unproven",
    "collection_gap",
    "no_minute_bars",
    "unreconciled_close",
    "order_evidence_unavailable",
    "fill_quantity_unproven",
]

PathReason = Literal[
    "no_plan_batch",
    "scoring_row_unranked",
    "not_selected_for_plan",
    "plan_built_from_other_row",
    "plan_watch",
    "hold_decision",
    "session_closed",
    "no_live_path",
    "watchlist_missing",
    "gate_off",
    "condition_not_reached",
    "no_order_recorded",
    "order_refused",
]

NextCondition = Literal[
    "level_plan_batch_built",
    "scoring_row_ranked",
    "symbol_selected_into_plan",
    "plan_row_becomes_active",
    "position_exit_decision",
    "session_opens",
    "live_order_path_exists",
    "symbol_added_to_watchlist",
    "gates_enabled",
    "price_reaches_trigger",
    "order_path_runs_in_session",
    "refusal_cleared",
    "new_plan_needed",
]

#: Where a run-block reason comes from. ``evaluator_environment`` is the
#: configuration of the process that evaluated the report, not a stored history
#: of the executor's configuration on the day.
PathBasis = Literal[
    "stored_evidence",
    "session_calendar",
    "plan_row",
    "evaluator_environment",
]

CandidateBoard = Literal["buy", "sell"]
AccountClass = Literal["live", "mock"]

EvidenceSource = Literal[
    "scoring_run",
    "level_plan",
    "mock_strategy_orders",
    "execution_child_request",
    "upbit_pilot_event",
    "kis_nxt_pilot_event",
]

FillTimeBasis = Literal["broker_fill_time", "broker_order_time", "observed_at"]

HorizonName = Literal["15m", "1h", "close"]
HorizonStatus = Literal["closed", "pending", "unavailable"]
HorizonReason = Literal[
    "horizon_not_closed",
    "fill_time_unknown",
    "fill_price_unknown",
    "fill_outside_session",
    "session_calendar_unknown",
    "window_crosses_session_end",
    "listing_venue_unproven",
    "missing_bars",
    "collection_coverage_unproven",
    "closing_auction_bar_missing",
    "no_trades_in_window",
    "bars_unavailable",
]


class Evidence(BaseModel):
    """The stored row something came from; refs are internal row ids only."""

    source: EvidenceSource
    ref: str
    account_class: AccountClass | None = None
    path: str | None = None
    state: str | None = None
    reason: str | None = None
    plan_id: int | None = None


class PlanRef(BaseModel):
    plan_id: int
    batch_id: int
    plan_version: int
    state: str
    side: str
    account_type: str | None
    account: str | None
    reason_code: str | None
    valid_until: datetime | None
    buy_limit_price: WireDecimal | None
    sell_target_price: WireDecimal | None
    stop_price: WireDecimal | None
    quantity: WireDecimal | None


class FillCost(BaseModel):
    """``recorded`` is what the broker reported; ``estimated`` is a model."""

    amount: WireDecimal | None
    currency: str
    basis: Literal["recorded", "estimated"]
    model_bps: WireDecimal | None = None


class Fill(BaseModel):
    side: Literal["buy", "sell"]
    quantity: WireDecimal
    order_quantity: WireDecimal | None
    price: WireDecimal | None
    plan_price: WireDecimal | None
    plan_price_kind: Literal["buy_limit", "sell_target", "sell_stop"] | None
    #: (fill - plan) / plan in basis points; positive is above the plan price.
    fill_vs_plan_bps: WireDecimal | None
    cost: FillCost | None


class Horizon(BaseModel):
    """Return and adverse excursion from the fill time to the end of a horizon.

    For a buy, a positive return means the price rose; for a sell, that it fell.
    ``mae_pct`` is never positive.
    """

    horizon: HorizonName
    status: HorizonStatus
    ends_at: datetime | None = None
    price: WireDecimal | None = None
    return_pct: WireDecimal | None = None
    mae_pct: WireDecimal | None = None
    reason: HorizonReason | None = None


class Timestamps(BaseModel):
    """Five separate instants; ``missing`` names why a null one is null."""

    #: Latest market event behind the scoring row's factor observations.
    market_event_at: datetime | None = None
    #: When that observation was first received.
    first_received_at: datetime | None = None
    #: The decision: the order intent if one exists, else the plan batch.
    decided_at: datetime | None = None
    decision_basis: Literal["execution_intent", "level_plan_batch"] | None = None
    order_sent_at: datetime | None = None
    order_sent_basis: (
        Literal[
            "child_journal",
            "mock_send_claimed",
            "mock_journal_recorded",
            "pilot_send_entered",
            "pilot_claim",
        ]
        | None
    ) = None
    filled_at: datetime | None = None
    fill_time_basis: FillTimeBasis | None = None
    missing: dict[str, str] = Field(default_factory=dict)


class PathBlock(BaseModel):
    """Why the order path did not run, and what would let it run next session."""

    reason: PathReason
    next_condition: NextCondition
    basis: PathBasis
    detail: list[str] = Field(default_factory=list)


class CandidateOutcome(BaseModel):
    scoring_run_id: UUID
    board: CandidateBoard
    symbol: str
    row_kind: str | None
    rank: int | None
    market: OutcomeMarket
    session_date: date
    run_session: str | None
    run_cutoff_at: datetime
    #: Null only when the stored evidence cannot decide; see ``reason``.
    outcome: CandidateClass | None
    #: False while later evidence can still change the outcome.
    final: bool
    reason: OutcomeReason
    #: The row the outcome came from.
    evidence: Evidence
    #: Every order row tied to this candidate's plan.
    order_rows: list[Evidence] = Field(default_factory=list)
    plan: PlanRef | None = None
    touched_at: datetime | None = None
    touch_label: Literal["touch, not a fill"] | None = None
    fill: Fill | None = None
    horizons: list[Horizon] = Field(default_factory=list)
    timestamps: Timestamps
    not_run: PathBlock | None = None


CandidateUnavailable = Literal["cohort_too_large", "scoring_runs_unavailable"]


class CandidateReport(OutcomeReport):
    """The plan-outcome report with one closed outcome per scoring candidate."""

    candidates: list[CandidateOutcome] | None = None
    candidate_total: int | None = None
    candidate_next_offset: int | None = None
    #: Over every candidate of the cohort; ``undetermined`` counts null outcomes.
    candidate_counts: dict[str, int] | None = None
    candidate_unavailable_reason: CandidateUnavailable | None = None
    candidate_sources: dict[str, Literal["ok", "unavailable"]] = Field(
        default_factory=dict
    )
