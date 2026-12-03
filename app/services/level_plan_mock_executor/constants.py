"""Locked limits, gate and identities of the level-plan mock executor."""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Final, Literal

GATE_ENV: Final = "LEVEL_PLAN_MOCK_EXECUTOR_ENABLED"
VENUE_BINANCE_SPOT_DEMO: Final = "binance_spot_demo"
VENUE_ALPACA_PAPER: Final = "alpaca_paper"
STRATEGY_PREFIX: Final = "level_plan."
CLIENT_ID_PREFIX: Final = "lpm"
FULL_SCORE: Final = "full_score"
PRICE_ONLY: Final = "price_only"
ARMS_NOT_APPLICABLE: Final = "arms not applicable (no scoring run)"
OrderStyle = Literal["passive", "marketable"]
ORDER_STYLES: Final[tuple[OrderStyle, ...]] = ("passive", "marketable")
ARMS: Final = (FULL_SCORE, PRICE_ONLY)
MARKETABLE_ARMS: Final = {f"{arm}_marketable": arm for arm in ARMS}
MOCK_VENUES: Final = (VENUE_BINANCE_SPOT_DEMO, VENUE_ALPACA_PAPER)

#: Plan market a Binance spot demo run executes (always ``mock_only``).
PLAN_MARKET_BINANCE: Final = "binance"
#: Plan market an Alpaca paper run executes (US regular, pre and post sessions;
#: ``us_day`` has no Alpaca session and is never read).
PLAN_MARKET_US: Final = "us"

# 🔴 Not tunable by env or CLI; ``assert_limits_locked`` refuses to run if changed.
LOCKED_LIMITS: Final = {
    "max_order_notional_usdt": Decimal("1000"),
    "max_new_entries_per_run": 5,
    "max_stop_attempts": 3,
}


def assert_limits_locked() -> None:
    expected = {
        "max_order_notional_usdt": Decimal("1000"),
        "max_new_entries_per_run": 5,
        "max_stop_attempts": 3,
    }
    if LOCKED_LIMITS != expected:
        raise ValueError("level plan mock executor locked limits modified")


def require_executor_enabled() -> None:
    """The executor's own default-off gate; checked before DB or network access."""
    if os.environ.get(GATE_ENV) != "true":
        raise ValueError(f"{GATE_ENV}=true required")
