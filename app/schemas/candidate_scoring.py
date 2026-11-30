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


class RunMetadata(Projection):
    run_id: UUID
    market: Market
    venue: str
    session: str
    cutoff_at: datetime
    stored_at: datetime
    policy_version: str


class BoardCounts(Projection):
    buy: int
    sell: int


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


class BoardRow(Projection):
    symbol: str
    rank: int | None
    buy_strength: ExactScore | None
    reduce_basis: ExactScore | None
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


class Boards(Projection):
    buy: list[BoardRow]
    sell: list[BoardRow]


class RunDetail(RunMetadata):
    boards: Boards


class StoredLevelPlan(LevelPlanRow):
    model_config = ConfigDict(extra="forbid")

    market: str
    rules_version: str
    observed_at: datetime


class SymbolDetail(RunDetail):
    symbol: str
    level_plan: StoredLevelPlan | None
    level_plan_reason: (
        Literal[
            "no_plan_proven_at_cutoff", "plan_product_unsupported", "source_unavailable"
        ]
        | None
    )
