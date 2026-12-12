"""Closed response schema for the machine-token market-context reader (hk 8849)."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

PartStatus = Literal["ok", "fetched", "backfilled", "not_available", "unsupported"]


class MarketContextPart(BaseModel):
    status: PartStatus
    # Closed vocabulary: see app.services.market_context.engine.REASONS.
    reason: str | None = None
    error_class: str | None = None
    # True only when every item was first received after as_of (so not "known at as_of").
    backfilled: bool = False
    source: str | list[str] | None = None
    # Latest provider event time among the items.
    basis_time: datetime | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)
    provider_calls: int = 0


class MarketContext(BaseModel):
    market: Literal["kr", "crypto"]
    symbol: str
    as_of: datetime
    read_at: datetime
    # as_of is within the live tolerance of the read time.
    live: bool
    funding_rate: MarketContextPart
    open_interest: MarketContextPart
    symbol_investor_flow: MarketContextPart
    market_investor_flow: MarketContextPart
    program_trading: MarketContextPart
    short_credit: MarketContextPart
    provider_calls: int = 0
