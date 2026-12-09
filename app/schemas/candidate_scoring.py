"""Versioned projections of saved candidate scoring runs."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.level_plans import LevelPlanRow
from app.schemas.level_plans_v2 import HeldBasis, LongHorizon, OrderPrice, Trigger
from app.services.candidate_scoring.add_on_account import (
    AddOnEffectReason,
    AddOnPlanReason,
    AddOnQuoteReason,
    AddOnSignalCode,
    AddOnStatus,
    AddOnStatusReason,
)
from app.services.candidate_scoring.add_on_budget import (
    BindingConstraint,
    BudgetBlocker,
)
from app.services.candidate_scoring.add_ons import AddOnReason
from app.services.candidate_scoring.policy import Market

DecimalString = Annotated[
    str, Field(pattern=r"^-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?$")
]
ExactScore = Annotated[
    str,
    Field(
        pattern=r"^-?[0-9]+(\.[0-9]+|/[1-9][0-9]*)?$",
        description="Exact stored score. A fraction represents a rational value.",
    ),
]


class Projection(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NameFields(Projection):
    name: str | None = None
    name_reason: Literal["name_unknown"] | None = None


class ScheduleTrigger(Projection):
    kind: Literal["schedule"]


class ChangeTrigger(Projection):
    kind: Literal["change"]
    sources: list[str]
    symbols: int
    base_run_id: UUID


class RunMetadata(Projection):
    run_id: UUID
    market: Market
    venue: str
    session: str
    cutoff_at: datetime
    stored_at: datetime
    policy_version: str
    trigger: ScheduleTrigger | ChangeTrigger | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    price_basis_at: datetime | None = None
    price_basis: Literal["latest_price_factor_bar"] | None = None
    price_basis_reason: Literal["not_recorded", "no_used_price_factors"] | None = None


class BoardCounts(Projection):
    buy: int
    sell: int
    # Boards added by policy v4 (hk 7551). Null for a run stored without them.
    cash_raising: int | None = None
    futures_close: int | None = None
    futures_short: int | None = None


class RunSummary(RunMetadata):
    board_counts: BoardCounts


class ScoringRun(Projection):
    """The market's latest stored run and how fresh its inputs were (hk 8012)."""

    run_id: UUID
    session: str
    cutoff_at: datetime
    stored_at: datetime
    price_basis_at: datetime | None
    price_basis_reason: Literal["not_recorded", "no_used_price_factors"] | None
    last_input_received_at: datetime | None
    last_input_received_reason: Literal["no_receipt_in_window", "not_recorded"] | None


class ScoringAttempt(Projection):
    attempt_id: UUID
    market: Market
    trigger_kind: Literal["schedule", "change"]
    cutoff_at: datetime
    started_at: datetime
    finished_at: datetime
    outcome: Literal["stored", "failed"]
    failure_reason: Literal["database_error", "timeout", "build_error"] | None
    exception_class: str | None
    run_id: UUID | None


class ScoringStatus(Projection):
    market: Market
    latest_run: ScoringRun | None
    latest_attempt: ScoringAttempt | None
    # Set only while a failure is unresolved: it finished after the latest run
    # was stored (or no run exists).
    latest_failed_attempt: ScoringAttempt | None
    attempts_reason: Literal["source_unavailable", "none_recorded"] | None


class RunPage(Projection):
    runs: list[RunSummary]
    next_offset: int | None
    scoring_status: ScoringStatus | None = None


class Observation(Projection):
    value: DecimalString
    source: str
    event_at: datetime
    first_observed_at: datetime


class Factor(Projection):
    observation: Observation | None
    percentile: ExactScore | None
    reason: str | None
    usage: Literal["used", "present_but_stale", "missing"] | None = None
    usage_reason: Literal["not_recorded"] | None = None
    # hk 7856. Null for a run stored before the field existed.
    validation_state: Literal["provisional", "validated"] | None = None


class ProvisionalFactor(Projection):
    """One provisional factor on one scored row (hk 7900).

    ``used``: the value entered the score at the provisional (half) weight.
    ``unused``: exactly one closed reason why it did not.
    """

    state: Literal["used", "unused"]
    reason: Literal["not_collected", "time_unproven", "stale", "not_applicable"] | None
    value: DecimalString | None
    weight: DecimalString | None
    source: str | None
    label: Literal["점수 반영 · 미검증"] | None
    provisional: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PostAddConcentration(Projection):
    basis: Literal["marked_holdings_plus_add_notional"]
    holdings_notional: ExactScore | None
    symbol_notional: ExactScore | None
    sector_id: int | None
    sector_notional: ExactScore | None


class AddOnEvidence(Projection):
    price_as_of: datetime
    close: DecimalString
    thesis_state: str
    stop_or_invalidation: DecimalString | None
    downside_pct: ExactScore | None
    post_add_concentration: dict[str, PostAddConcentration]


class AddOnSecondCondition(Projection):
    price_at_or_below: DecimalString
    requires_first_fill: Literal[True]
    requires_unchanged_thesis: Literal[True]


class AddOnSizing(Projection):
    amount: DecimalString
    total_cap: DecimalString | None
    binding_constraints: list[BindingConstraint]
    blockers: list[BudgetBlocker]
    # Legacy runs stored the valuation-snapshot cash under this key.
    settled_cash: DecimalString | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    orderable_cash: DecimalString | None = None
    reserved_notional: DecimalString | None
    limits: dict[BindingConstraint, DecimalString | None]
    first_price: DecimalString | None
    first_quantity: DecimalString
    second_condition: AddOnSecondCondition | None
    second_quantity: DecimalString | None = None
    estimated_loss_budget: DecimalString | None = None
    reserved_estimated_loss: DecimalString | None = None
    estimated_loss_per_unit: DecimalString | None = None
    estimated_loss: DecimalString | None = None
    invalidation: DecimalString | None


class AddOnOutcome(Projection):
    score: ExactScore | None
    no_add_floor_state: Literal[
        "not_applicable", "lot_cost_unproven", "at_or_below_no_add_floor"
    ]
    add_on: Literal[0] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    reason: AddOnReason | BudgetBlocker | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sizing: AddOnSizing | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class AddOnSymbolExposure(Projection):
    holdings_notional: DecimalString | None
    open_buy_notional: DecimalString | None
    open_sell_notional: DecimalString | None
    total_notional: DecimalString | None


class AddOnPortfolio(Projection):
    quote_currency: Literal["KRW", "USD"]
    symbol_exposure: dict[str, AddOnSymbolExposure]
    open_add_on_estimated_loss: dict[str, DecimalString | None] | None
    aggregate_known_estimated_loss: DecimalString
    aggregate_estimated_loss: DecimalString | None


class AddOnAccountComparison(Projection):
    winner: Literal["add_on", "new_buy", "cash"] | None
    reason: AddOnReason | None
    holdings_observed_at: datetime
    new_buy_symbol: str | None
    new_buy_score: ExactScore | None
    add_ons: dict[str, AddOnOutcome]
    portfolio: AddOnPortfolio | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class AddOnComparison(Projection):
    cash_score: ExactScore
    no_add_floor_pct: DecimalString | None
    no_add_floor_scope: Literal["kr_only"]
    accounts: dict[str, AddOnAccountComparison]


class AddOnPlanBasis(Projection):
    source: Literal["level_plan_buy"]
    entry_price: DecimalString | None = Field(
        description="The live buy level plan's price ceiling."
    )
    quantity: DecimalString | None
    invalidation_price: DecimalString | None
    reason: AddOnPlanReason | None


class AddOnWeightCap(Projection):
    limit_pct: DecimalString | None
    source: Literal["portfolio.sector_cluster_cap_pct"] = Field(
        description="Policy key reused as a per-coin label threshold: one coin "
        "counts as one cluster. Storage label only."
    )
    reason: Literal["weight_cap_unknown"] | None


class AddOnAccountEffect(Projection):
    """Percent weights, KRW cash and KRW loss. Unknown is null with a reason."""

    weight_before_pct: DecimalString | None
    weight_before_reason: AddOnEffectReason | None
    weight_after_pct: DecimalString | None
    weight_after_reason: AddOnEffectReason | None
    cash_before: DecimalString | None
    cash_before_reason: AddOnEffectReason | None
    cash_after: DecimalString | None
    cash_after_reason: AddOnEffectReason | None
    invalidation_loss: DecimalString | None
    invalidation_loss_reason: AddOnEffectReason | None
    unpriced_holdings: list[str]


class AddOnQuoteCheck(Projection):
    state: Literal["verified", "unverified"]
    reason: AddOnQuoteReason | None
    book_received_at: datetime | None
    best_bid: DecimalString | None
    book_reasons: list[str]


class AddOnSignal(Projection):
    code: AddOnSignalCode
    values: dict[str, str]


class AddOnConflict(Projection):
    """Both sides' evidence. Neither side wins."""

    add: list[AddOnSignal]
    exit: list[AddOnSignal]


class AddOnPlan(Projection):
    """What an Upbit add-on would do to the account (hk 8467). A stored label:
    it places, approves and sizes no order."""

    status: AddOnStatus | None
    status_reason: AddOnStatusReason | None
    quote_currency: Literal["KRW"]
    cost_bps: DecimalString
    plan: AddOnPlanBasis
    weight_cap: AddOnWeightCap
    accounts: dict[str, AddOnAccountEffect]
    quote_check: AddOnQuoteCheck
    conflict: AddOnConflict | None


class BoardRow(NameFields):
    row_kind: Literal["new_entry", "add_on"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Buy board only (hk 8079): new_entry or add_on. Absent (null) "
        "for a row the run stored before the key existed, and on the sell board.",
    )
    add_on_evidence: AddOnEvidence | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    add_on_plan: AddOnPlan | None = Field(
        default=None,
        description="Upbit add_on rows only (hk 8467). Null on every other row "
        "and for a run stored before the field existed.",
    )
    symbol: str
    rank: int | None
    buy_strength: ExactScore | None
    reduce_basis: ExactScore | None
    funding_priority: ExactScore | None = Field(
        default=None,
        description="cash_raising board: order-factor value at the cutoff, "
        "highest funds ranked buys first. Not a trend score.",
    )
    short_strength: ExactScore | None = Field(
        default=None,
        description="futures_short board: strength to open a new short.",
    )
    reduce_basis_unknown_reason: str | None = None
    score_unavailable_reason: str | None = None
    data_readiness: DecimalString | None
    data_readiness_unknown_reason: Literal["not_recorded"] | None
    pending_news: int | None
    pending_news_unknown_reason: Literal["not_recorded"] | None
    exclusion: Observation | None
    exclusion_reason: str | None = None
    market_risk: Observation | None
    market_risk_state: Literal["excluded", "clear", "unknown"]
    factors: dict[str, Factor]
    holdings_snapshot_state: str | None = None
    holdings_oldest_observed_at: datetime | None = None
    holdings_snapshot_stale: bool | None = None
    # hk 7900. Null for a row stored before the field existed.
    provisional_factors: dict[str, ProvisionalFactor] | None = None
    # hk 7906: the newest plan a level-plan build made from this run. Null for
    # runs no build used yet; ``level_plan`` above stays point-in-time.
    derived_level_plan: "DerivedLevelPlan | None" = None
    derived_level_plan_reason: (
        Literal[
            "no_plan_for_run",
            "no_reduce_plan",
            "no_plan_for_row",
            "not_applicable_board",
            "row_kind_mismatch",
            "plan_product_unsupported",
            "source_unavailable",
        ]
        | None
    ) = None


class Boards(Projection):
    buy: list[BoardRow]
    sell: list[BoardRow] = Field(
        description="Reduce board: confirmed non-parking holdings only "
        "(policy v4 and later)."
    )
    cash_raising: list[BoardRow] | None = Field(
        default=None,
        description="Parking holdings as funding for ranked buys. "
        "Null for a run stored before policy v4.",
    )
    futures_close: list[BoardRow] | None = Field(
        default=None,
        description="USD-M futures market: close a confirmed position. "
        "Null for a run stored before policy v4.",
    )
    futures_short: list[BoardRow] | None = Field(
        default=None,
        description="USD-M futures market: open a new short. "
        "Null for a run stored before policy v4.",
    )


class HoldingsAccountState(Projection):
    state: Literal["ok", "partial", "stale", "confirmed_empty", "read_failed"]
    last_good_snapshot_at: datetime | None


class BoardState(Projection):
    state: Literal["ranked", "held", "empty", "unavailable", "not_applicable"]
    reason: str | None
    missing_holdings_accounts: list[str] | None = None
    holdings_accounts: dict[str, HoldingsAccountState] | None = None
    excluded_holdings_accounts: dict[str, Literal["retired", "unidentified"]] | None = (
        None
    )
    ranked_buy_candidates: int | None = Field(
        default=None,
        description="cash_raising only: ranked buy rows this funding serves.",
    )


class BoardStates(Projection):
    buy: BoardState
    sell: BoardState
    cash_raising: BoardState
    futures_close: BoardState
    futures_short: BoardState


class RunDetail(RunMetadata):
    add_on_comparison: AddOnComparison | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    boards: Boards
    board_states: BoardStates | None = Field(
        default=None, description="Null for a run stored before policy v4."
    )


class StoredLevelPlan(LevelPlanRow):
    model_config = ConfigDict(extra="forbid")

    market: str
    rules_version: str
    observed_at: datetime


class DerivedLevelPlan(StoredLevelPlan):
    """The plan built for one board row from this scoring run (hk 7906).

    It is derived evidence, not point-in-time evidence: it exists only because
    a level-plan build read the run afterwards, so ``derived_after_cutoff`` is
    always true and the run cutoff does not bound it.

    hk 8541: it is the plan **for that row**. A buy row takes a buy-side plan; a
    sell row takes a reduce plan (hk 8024) or none, never the buy plan. The v2
    read projection (hk 8002/8003/8024) is added to the row shape so the plan
    can be identified and rendered: ``side`` says which board it belongs to,
    ``row_kind`` which buy row it took, and ``trigger``/``order_price``/
    ``held``/``long_horizon`` carry the order the plan describes.
    """

    model_config = ConfigDict(extra="forbid")

    scoring_run_id: str
    derived_after_cutoff: Literal[True] = True
    plan_id: int | None = None
    batch_id: int | None = None
    side: Literal["buy", "reduce"] | None = None
    horizon: Literal["short", "long"] | None = None
    row_kind: Literal["new_entry", "add_on"] | None = None
    # hk 8594: the stored account type (null on a pre-v2 plan) and the board row
    # the plan was built from (null when the build did not record them).
    account_type: Literal["live", "mock", "demo", "shadow"] | None = None
    scoring_board: Literal["buy", "sell"] | None = None
    scoring_row_kind: Literal["new_entry", "add_on"] | None = None
    trigger: Trigger | None = None
    order_price: OrderPrice | None = None
    long_horizon: LongHorizon | None = None
    held: HeldBasis | None = None


class SymbolDetail(RunDetail, NameFields):
    symbol: str
    level_plan: StoredLevelPlan | None
    level_plan_reason: (
        Literal[
            "no_plan_proven_at_cutoff", "plan_product_unsupported", "source_unavailable"
        ]
        | None
    )


# ``BoardRow`` names its derived plan before the class exists; resolve it now.
BoardRow.model_rebuild()
