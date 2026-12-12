"""Builders shared by the hk 8793 Binance Spot Demo tests (no network, no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from app.schemas.execution_intent import BinanceDemoSubmitChild
from app.services.execution_intent_gateway.binance_demo_issuer import (
    Holding,
    SymbolFilters,
)
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
)
from app.services.execution_intent_gateway.level_plan_source import LevelPlanRow

NOW = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
FINGERPRINT = "sha256:" + "c" * 64
ACCOUNT_REF = f"binance_spot_demo:{FINGERPRINT}"
SYMBOL = "BTCUSDT"

FILTERS = SymbolFilters(
    base_asset="BTC",
    quote_asset="USDT",
    step_size=Decimal("0.00001"),
    min_qty=Decimal("0.00001"),
    tick_size=Decimal("0.01"),
    min_price=Decimal("0.01"),
    min_notional=Decimal("5"),
)


def binance_intent(**overrides: Any) -> IntentSnapshot:
    values: dict[str, Any] = {
        "intent_id": uuid4(),
        "strategy": "level_plan_e1.level-plan-v2-rule-1",
        "account": "binance_spot_demo",
        "venue": "binance",
        "symbol": SYMBOL,
        "side": "buy",
        "max_quantity": 0,
        "max_notional_krw": 100 * 10**8,
        "limit_price_krw": 50_000 * 10**8,
        "max_slippage_bps": 0,
        "position_at_authorization": 0,
        "min_position_after": 0,
        "max_position_after": 0,
        "expires_at": NOW + timedelta(hours=6),
        "schema_version": 3,
        "max_quantity_decimal": Decimal("0.002"),
        "position_at_authorization_decimal": Decimal("0"),
        "min_position_after_decimal": Decimal("0"),
        "max_position_after_decimal": Decimal("0.002"),
        "plan_version": 4,
        "plan_account_ref": ACCOUNT_REF,
        "plan_venue": "BINANCE",
        "plan_session": "crypto_24h",
        "invalidation_price_krw": 48_000 * 10**8,
        "level_plan_id": 9,
        "level_plan_batch_id": 3,
        "level_plan_side": "buy",
        "created_at": NOW,
    }
    return IntentSnapshot(**{**values, **overrides})


def reduce_intent(**overrides: Any) -> IntentSnapshot:
    values: dict[str, Any] = {
        "side": "sell",
        "level_plan_side": "reduce",
        "level_plan_leg": "target",
        "level_plan_delivery": "trigger",
        "limit_price_krw": 52_000 * 10**8,
        "invalidation_price_krw": None,
        "position_at_authorization_decimal": Decimal("0.002"),
        "min_position_after_decimal": Decimal("0"),
        "max_position_after_decimal": Decimal("0.002"),
    }
    return binance_intent(**{**values, **overrides})


def child(
    key: str = "lps:" + "d" * 32,
    state: ChildState = ChildState.SENDING,
    quantity: str = "0.002",
    price_e8: int = 50_000 * 10**8,
    **overrides: Any,
) -> ChildSnapshot:
    values: dict[str, Any] = {
        "child_id": 1,
        "idempotency_key": key,
        "request_digest": "x" * 64,
        "action": "submit",
        "target_idempotency_key": None,
        "quantity": None,
        "limit_price_krw": price_e8,
        "state": state,
        "refusal_reason": None,
        "broker_order_id": None,
        "quantity_decimal": Decimal(quantity),
        "result": None,
        "created_at": NOW,
    }
    return ChildSnapshot(**{**values, **overrides})


def submit_request(
    intent_id: UUID, key: str = "lps:" + "d" * 32
) -> BinanceDemoSubmitChild:
    return BinanceDemoSubmitChild(
        action="submit",
        intent_id=intent_id,
        idempotency_key=key,
        quantity_decimal="0.002",
        limit_price_usdt="50000",
    )


def plan_row(**overrides: Any) -> LevelPlanRow:
    values: dict[str, Any] = {
        "plan_id": 9,
        "batch_id": 3,
        "market": "binance",
        "symbol": SYMBOL,
        "plan_version": 4,
        "scoring_run_id": None,
        "session_date": NOW.date(),
        "cutoff_at": NOW - timedelta(hours=1),
        "state": "active",
        "reason_code": None,
        "session": "crypto_24h",
        "venue": "BINANCE",
        "account_type": "demo",
        "side": "buy",
        "rule_version": "level-plan-v2-rule-1",
        "horizon": "short",
        "trigger_kind": "ask_at_or_below",
        "trigger_params": {
            "price": "50000",
            "session": "crypto_24h",
            "venue": "BINANCE",
            "max_quote_age_seconds": "5",
        },
        "price_method": "limit_at_plan",
        "price_lower": Decimal("50000.004"),
        "price_upper": Decimal("50100"),
        "quantity": Decimal("0.0021234"),
        "valid_until": NOW + timedelta(days=2),
        "invalidation_price": Decimal("48000.009"),
        "mock_only": True,
        "data_cutoff": NOW - timedelta(hours=1),
    }
    return LevelPlanRow(**{**values, **overrides})


def reduce_plan_row(**overrides: Any) -> LevelPlanRow:
    values: dict[str, Any] = {
        "side": "reduce",
        "trigger_kind": "bid_target_or_stop",
        "trigger_params": {
            "target_price": "52000",
            "stop_price": "48000",
            "min_bid_depth": "0.002",
            "session": "crypto_24h",
            "venue": "BINANCE",
            "max_quote_age_seconds": "5",
        },
        "price_method": "limit_at_bid",
        "price_lower": Decimal("47520"),
        "price_upper": Decimal("52000"),
        "quantity": Decimal("0.002"),
        "invalidation_price": None,
        "stop_price": Decimal("48000"),
        "sell_target_price": Decimal("52000"),
        "price_params": {"stop_price": "48000", "max_slippage_bps": 100},
    }
    return plan_row(**{**values, **overrides})


class FakeSource:
    def __init__(self, latest: int | None = 4) -> None:
        self.latest = latest

    async def plan(self, plan_id: int) -> LevelPlanRow | None:  # pragma: no cover
        return None

    async def latest_version(self, *, market: str, symbol: str) -> int | None:
        return self.latest


class FakeReads:
    def __init__(self, **over: Any) -> None:
        self.authorized = True
        self.account = ACCOUNT_REF
        self.filters_value = FILTERS
        self.usdt = Holding(free=Decimal("10000"), locked=Decimal("0"))
        self.base = Holding(free=Decimal("0.01"), locked=Decimal("0"))
        self.unsettled = False
        self.owned = False
        self.reserved = 0
        self.proven = Decimal("0.01")
        self.existing = None
        self.current_batch = True
        self.manual_root = False
        for key, value in over.items():
            setattr(self, key, value)

    async def account_ref(self) -> str | None:
        return self.account

    async def filters(self, symbol: str) -> Any:
        if isinstance(self.filters_value, Exception):
            raise self.filters_value
        return self.filters_value

    async def holding(self, asset: str) -> Holding:
        return self.usdt if asset == "USDT" else self.base

    async def strategy_authorized(self, strategy: str) -> bool:
        return self.authorized

    async def symbol_has_manual_root(self, symbol: str) -> bool:
        return self.manual_root

    async def prior_unsettled(self, symbol: str, *, exclude: UUID) -> bool:
        return self.unsettled

    async def executor_owns_plan(self, symbol: str, plan_version: int) -> bool:
        return self.owned

    async def reserved_notional_e8(self, *, now: datetime, exclude: UUID) -> int:
        return self.reserved

    async def proven_net_quantity(self, symbol: str, account_ref: str) -> Decimal:
        return self.proven

    async def plan_is_current(self, symbol: str, plan_version: int, side: str) -> bool:
        return self.current_batch

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None:
        return self.existing


class FakeWriter:
    def __init__(self) -> None:
        self.stored: list[Any] = []

    async def store_intent(self, intent: Any, *, now: datetime) -> None:
        self.stored.append(intent)


class FakeLock:
    """An account lock that records what was held and can be made to lose it."""

    def __init__(self, *, busy: bool = False, lost: bool = False) -> None:
        self.busy, self.lost = busy, lost
        self.held: list[str] = []
        self.checked = 0

    def hold(self, account_ref: str):
        from contextlib import asynccontextmanager

        from app.services.execution_intent_gateway.level_plan_funding import (
            AccountLockBusy,
            AccountLockLost,
        )

        lock = self

        class Held:
            async def check(self) -> None:
                lock.checked += 1
                if lock.lost:
                    raise AccountLockLost

        @asynccontextmanager
        async def ctx():
            if lock.busy:
                raise AccountLockBusy
            lock.held.append(account_ref)
            yield Held()

        return ctx()
