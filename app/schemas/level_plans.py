"""Response schema of the level-plan read API (hk 7464).

Prices, quantities and money are exact decimal strings; ``null`` means the
value is not part of the plan (a ``watch`` row), never zero.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class LevelPlanRow(BaseModel):
    symbol: str
    plan_version: int
    state: Literal["active", "watch"]
    reason_code: str | None = None
    rationale_codes: list[str]
    quote_currency: str
    buy_limit_price: str | None = None
    buy_max_price: str | None = None
    quantity: str | None = None
    notional: str | None = None
    sell_target_price: str | None = None
    stop_price: str | None = None
    invalidation_price: str | None = None
    valid_until: str | None = None
    budget: str
    budget_source: Literal["default", "watchlist"]
    data_cutoff: str
    last_bar_at: str | None = None
    mock_only: bool
    atr: str | None = None
    support_price: str | None = None
    resistance_price: str | None = None
    reason_detail: str | None = None
    input_sha256: str


class LevelPlansResponse(BaseModel):
    success: bool = True
    market: str
    generated_at: str
    cutoff_at: str
    session_date: str
    rules_version: str
    params: dict = Field(default_factory=dict)
    watchlist_state: Literal["present", "absent"]
    warnings: list[str] = Field(default_factory=list)
    plan_count: int
    plans: list[LevelPlanRow]


class LevelPlansMissing(BaseModel):
    success: bool = False
    error: Literal["no_batch"] = "no_batch"
    market: str
