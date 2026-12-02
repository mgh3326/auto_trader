"""Response schema of the level-plan read API v2 (hk 8002).

Additive to v1 (``app/schemas/level_plans.py`` is unchanged). Prices, quantities and
money are exact decimal strings without exponent or padding; ``null`` means the
value is not part of the plan, never zero. The machine-readable contract for
Fillwire is ``contracts/level-plans/v2/openapi.yaml``; a test keeps this model and
that file in step.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Session = Literal[
    "krx_regular",
    "nxt_pre",
    "nxt_after",
    "us_pre",
    "us_regular",
    "us_post",
    "us_day",
    "crypto_24h",
]
Venue = Literal["KRX", "NXT", "US", "US_DAY", "UPBIT", "BINANCE"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Trigger(_Strict):
    kind: Literal[
        "price_at_or_below",
        "price_at_or_above",
        "ask_at_or_below",
        "bid_target_or_stop",
    ]
    params: dict[str, str]


class OrderPrice(_Strict):
    method: Literal["limit_zone", "limit_at_plan", "limit_at_bid"]
    lower_bound: str
    upper_bound: str
    params: dict[str, str] | None = None


class LongHorizon(_Strict):
    judgement: Literal["hold", "reduce", "exit"] | None = None
    thesis_state: Literal["intact", "weakened", "broken", "unreviewed"]
    next_review_date: str


class LevelPlanRowV2(_Strict):
    plan_id: int
    batch_id: int
    plan_version: int
    scoring_run_id: str | None = None
    scoring_board: Literal["buy", "sell"] | None = None
    scoring_rank: int | None = None
    scoring_score: str | None = None
    symbol: str
    state: Literal["active", "watch"]
    reason_code: str | None = None
    rationale_codes: list[str]
    quote_currency: str
    session: Session
    venue: Venue
    account_type: Literal["live", "mock", "demo", "shadow"]
    side: Literal["buy", "reduce"]
    rule_version: str
    horizon: Literal["short", "long"]
    v2_source: Literal["stored", "derived"]
    trigger: Trigger | None = None
    order_price: OrderPrice | None = None
    quantity: str | None = None
    notional: str | None = None
    expiry: str | None = None
    invalidation_price: str | None = None
    stop_price: str | None = None
    sell_target_price: str | None = None
    long_horizon: LongHorizon | None = None
    mock_only: bool
    budget: str
    budget_source: Literal["default", "watchlist"]
    data_cutoff: str
    last_bar_at: str | None = None
    atr: str | None = None
    support_price: str | None = None
    resistance_price: str | None = None
    reason_detail: str | None = None
    input_sha256: str


class LevelPlansResponseV2(_Strict):
    success: bool = True
    schema_version: Literal["level-plans/v2"] = "level-plans/v2"
    market: str
    batch_id: int
    scoring_run_id: str | None = None
    generated_at: str
    cutoff_at: str
    session_date: str
    rules_version: str
    params: dict = Field(default_factory=dict)
    watchlist_state: Literal["present", "absent"]
    warnings: list[str] = Field(default_factory=list)
    plan_count: int
    plans: list[LevelPlanRowV2]
