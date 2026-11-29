from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict


class SectorMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: float | None
    reason: (
        Literal[
            "insufficient_history",
            "insufficient_coverage",
            "no_members",
            "not_enough_sectors",
            "stale_members",
        ]
        | None
    ) = None


class SectorLeader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    name: str
    day_change_pct: float


class SectorStrengthRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sector_key: str
    name: str
    rank: int | None
    rank_change_4w: int | None
    rank_change_reason: str | None = None
    strength_score: SectorMetric
    returns: dict[str, SectorMetric]
    above_50d_pct: SectorMetric
    above_50d_members: int
    member_count: int
    covered_members: int
    leaders: list[SectorLeader]
    leaders_reason: str | None = None


class SectorStrengthMarket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["kr", "us"]
    state: Literal["ready", "insufficient_sector_coverage", "no_data"]
    reason: str | None = None
    as_of: date | None = None
    mapped_coverage_pct: float | None
    sectors: list[SectorStrengthRow]


class SectorStrengthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markets: list[SectorStrengthMarket]
    score_definition: str
    return_definition: str
