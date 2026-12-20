"""Locked limits, gate and identities of the level-plan mock executor."""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Final

GATE_ENV: Final = "LEVEL_PLAN_MOCK_EXECUTOR_ENABLED"
VENUE_BINANCE_SPOT_DEMO: Final = "binance_spot_demo"
VENUE_ALPACA_PAPER: Final = "alpaca_paper"
VENUE_KIS_MOCK: Final = "kis_mock"
STRATEGY_PREFIX: Final = "level_plan."
CLIENT_ID_PREFIX: Final = "lpm"
#: A venue answer with one of these statuses stops the whole run.
ABORT_STATUS_CODES: Final = frozenset({401, 403, 418, 429})
FULL_SCORE: Final = "full_score"
PRICE_ONLY: Final = "price_only"
ARMS_NOT_APPLICABLE: Final = "arms not applicable (no scoring run)"
ARMS: Final = (FULL_SCORE, PRICE_ONLY)
MOCK_VENUES: Final = (VENUE_BINANCE_SPOT_DEMO, VENUE_ALPACA_PAPER, VENUE_KIS_MOCK)

#: Paired entry methods on the same plan (hk 8466, Alpaca paper only). Each style is
#: its own journal arm, so its client ids and fills never mix with another book.
RECOVERY_CROSS: Final = "recovery_cross"
BAR_RETEST: Final = "bar_retest"
ENTRY_STYLES: Final = (RECOVERY_CROSS, BAR_RETEST)
#: Symbols the entry comparison reads from the ``us`` plan batch.
ENTRY_AB_SYMBOLS: Final = ("SPY", "QQQ")

#: Plan market a Binance spot demo run executes (always ``mock_only``).
PLAN_MARKET_BINANCE: Final = "binance"
#: Plan market an Alpaca paper run executes (US regular, pre and post sessions;
#: ``us_day`` has no Alpaca session and is never read).
PLAN_MARKET_US: Final = "us"
#: Plan market a KIS mock run executes: the KRX regular-session plans. The stock
#: market also holds the live plan set, so the mock venue reads the plan batch
#: built for the mock account (``params.account = kis_mock``, hk 8051).
PLAN_MARKET_KR: Final = "kr"
#: The plan-set account a KIS mock run reads (``build_level_plans --account``).
PLAN_ACCOUNT_KIS_MOCK: Final = "kis_mock"

# 🔴 Not tunable by env or CLI; ``assert_limits_locked`` refuses to run if changed.
#: ``max_order_notional_usdt`` is the per-order cap in the plan's quote currency:
#: 1,000 of the quote unit (USDT/USD) for the crypto and US paper venues.
#: ``max_order_notional_krw`` is the KRW cap for the KIS mock venue. A KRW order
#: under the 1,000-unit figure would be a few dollars, so the KR venue uses the
#: KIS mock shell's own locked single-order cap
#: (``app.services.kis_mock_runner.envelope.HardEnvelope.max_single_notional_krw``
#: = 5,000,000 KRW); a test keeps the two equal. Both are per order, not per run.
LOCKED_LIMITS: Final = {
    "max_order_notional_usdt": Decimal("1000"),
    "max_order_notional_krw": Decimal("5000000"),
    "max_new_entries_per_run": 5,
    "max_stop_attempts": 3,
    "stop_cooldown_hours": 24,
}


def assert_limits_locked() -> None:
    expected = {
        "max_order_notional_usdt": Decimal("1000"),
        "max_order_notional_krw": Decimal("5000000"),
        "max_new_entries_per_run": 5,
        "max_stop_attempts": 3,
        "stop_cooldown_hours": 24,
    }
    if LOCKED_LIMITS != expected:
        raise ValueError("level plan mock executor locked limits modified")


def require_executor_enabled() -> None:
    """The executor's own default-off gate; checked before DB or network access."""
    if os.environ.get(GATE_ENV) != "true":
        raise ValueError(f"{GATE_ENV}=true required")
