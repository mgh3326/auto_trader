"""Closed response schema for the machine-token latest-context reader."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

ContextStatus = Literal["ok", "confirmed_none", "not_confirmed", "stale", "unsupported"]


class LatestContextPart(BaseModel):
    status: ContextStatus
    items: list[dict[str, Any]] = Field(default_factory=list)
    error_class: str | None = None
    source: str | list[str] | None = None
    basis_time: datetime | None = None


class LatestResearchContext(BaseModel):
    market: Literal["kr", "us"]
    symbol: str
    read_at: datetime
    news: LatestContextPart
    disclosures: LatestContextPart
    calendar_events: LatestContextPart
    investor_flows: LatestContextPart
    fundamentals: LatestContextPart
    short_credit: LatestContextPart
    provider_calls: int = 0
