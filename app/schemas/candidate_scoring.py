"""Versioned projections of saved candidate scoring runs."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.level_plans import LevelPlanRow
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


class RunPage(Projection):
    runs: list[RunSummary]
    next_offset: int | None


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


class BoardRow(NameFields):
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
    boards: Boards
    board_states: BoardStates | None = Field(
        default=None, description="Null for a run stored before policy v4."
    )


class StoredLevelPlan(LevelPlanRow):
    model_config = ConfigDict(extra="forbid")

    market: str
    rules_version: str
    observed_at: datetime


class SymbolDetail(RunDetail, NameFields):
    symbol: str
    level_plan: StoredLevelPlan | None
    level_plan_reason: (
        Literal[
            "no_plan_proven_at_cutoff", "plan_product_unsupported", "source_unavailable"
        ]
        | None
    )
