"""hk 7442 TradingView alert -> mock order bridge.

A recorded TradingView alert (hk 7406, ``research.tradingview_alerts``) whose
``(strategy, strategy_version)`` and TradingView ``symbol`` are registered in
``config/tv_mock_bridge_registry.yaml`` can produce at most one mock order on
Binance spot/futures demo or Alpaca paper through the existing
``review.mock_strategy_orders`` recorder and demo/paper gates.

Safety shape:
- ``TV_MOCK_BRIDGE_ENABLED`` must be exactly ``"true"`` (default off) AND each
  ``run`` call needs ``confirm=True`` AND the existing venue gates stay ANDed.
  The gate refuses before any DB or broker access.
- The registry is an operator-PR-edited file; an unregistered strategy or
  symbol stays record-only. Per-strategy caps are bounded by LOCKED_LIMITS.
- ``client_order_id`` is a deterministic digest of the 7406 ``signal_id``, so
  a replayed alert re-reads its journaled row; only the committed
  ``planned -> sending`` CAS claim permits one POST, and ``sending`` /
  ``uncertain`` legs are resolved by lookup, never resent.
- This module never imports a live broker/order module; a static guard test
  pins that boundary. No scheduler registration.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tradingview_alert import TradingViewAlert
from app.services.brokers.alpaca.schemas import OrderRequest
from app.services.mock_strategy import us_broker
from app.services.mock_strategy.crypto_brokers import build_broker
from app.services.mock_strategy.crypto_runner import _send as _send_crypto
from app.services.mock_strategy.recorder import MockStrategyRecorder, OrderIntent

GATE_ENV = "TV_MOCK_BRIDGE_ENABLED"
DEFAULT_REGISTRY_PATH = (
    Path(__file__).resolve().parents[2] / "config/tv_mock_bridge_registry.yaml"
)

BRIDGE_VENUES = (
    "alpaca_paper",
    "alpaca_paper_crypto",
    "binance_spot_demo",
    "binance_futures_demo",
)
JOURNAL_SIDES = ("buy", "sell", "short", "cover")
ALPACA_EQUITY_SIDES = ("buy", "sell")
ALERT_SIDES = ("BUY", "SELL")

# 🔴 Locked ceilings no registry entry may exceed. These are not tunable by
# env or CLI; assert_limits_locked refuses startup if they change.
LOCKED_LIMITS = {
    "max_notional": Decimal("500"),
    "max_qty": Decimal("10000"),
    "max_orders_per_strategy": 20,
}


def assert_limits_locked() -> None:
    expected = {
        "max_notional": Decimal("500"),
        "max_qty": Decimal("10000"),
        "max_orders_per_strategy": 20,
    }
    if LOCKED_LIMITS != expected:
        raise ValueError("tv mock bridge locked limits modified")


def require_bridge_enabled() -> None:
    """The bridge's own default-off gate; checked before DB or broker access."""
    if os.environ.get(GATE_ENV) != "true":
        raise ValueError(f"{GATE_ENV}=true required")


class StrategyRoute(BaseModel):
    """One registered strategy -> venue/symbol/side/size mapping."""

    model_config = ConfigDict(extra="forbid")

    strategy: str = Field(min_length=1, max_length=128)
    strategy_version: str = Field(min_length=1, max_length=128)
    venue: str
    symbols: dict[str, str] = Field(min_length=1)
    sides: dict[str, str]
    qty: Decimal | None = None
    notional: Decimal | None = None
    max_orders: int = Field(ge=1)

    @model_validator(mode="after")
    def _check_route(self) -> StrategyRoute:
        if self.venue not in BRIDGE_VENUES:
            raise ValueError("unsupported bridge venue")
        allowed_sides = (
            ALPACA_EQUITY_SIDES if self.venue == "alpaca_paper" else JOURNAL_SIDES
        )
        if set(self.sides) != set(ALERT_SIDES) or any(
            side not in allowed_sides for side in self.sides.values()
        ):
            raise ValueError("sides must map BUY/SELL to valid venue sides")
        if (self.qty is None) == (self.notional is None):
            raise ValueError("exactly one of qty or notional is required")
        for value in (self.qty, self.notional):
            if value is not None and (not value.is_finite() or value <= 0):
                raise ValueError("size must be a positive finite Decimal")
        if self.qty is not None and self.qty > LOCKED_LIMITS["max_qty"]:
            raise ValueError("qty above locked bridge ceiling")
        if self.notional is not None and (
            self.notional > LOCKED_LIMITS["max_notional"]
        ):
            raise ValueError("notional above locked bridge ceiling")
        if (
            self.venue == "alpaca_paper"
            and any(side == "sell" for side in self.sides.values())
            and self.qty is None
        ):
            raise ValueError("alpaca paper sells require an exact qty")
        if self.max_orders > LOCKED_LIMITS["max_orders_per_strategy"]:
            raise ValueError("max_orders above locked bridge ceiling")
        return self


class RegistryDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int
    strategies: list[StrategyRoute] = Field(default_factory=list)


def load_registry(
    path: Path | str = DEFAULT_REGISTRY_PATH,
) -> dict[tuple[str, str], StrategyRoute]:
    """Load the operator-PR-edited registry; duplicate strategies are an error."""
    assert_limits_locked()
    document = RegistryDocument.model_validate(yaml.safe_load(Path(path).read_bytes()))
    if document.version != 1:
        raise ValueError("unsupported registry version")
    registry: dict[tuple[str, str], StrategyRoute] = {}
    for route in document.strategies:
        key = (route.strategy, route.strategy_version)
        if key in registry:
            raise ValueError("duplicate strategy route")
        registry[key] = route
    return registry


def client_order_id(signal_id: str) -> str:
    """Deterministic journal key from the 7406 idempotency key."""
    digest = hashlib.sha256(f"tv-mock-bridge|{signal_id}".encode()).hexdigest()[:24]
    return f"tvmb-{digest}"


def strategy_id(route: StrategyRoute) -> str:
    return f"tvmb.{route.strategy}.{route.strategy_version}"


async def _get_alert(session: AsyncSession, signal_id: str) -> TradingViewAlert | None:
    return (
        await session.scalars(
            select(TradingViewAlert).where(TradingViewAlert.signal_id == signal_id)
        )
    ).one_or_none()


@dataclass(frozen=True)
class BridgePlan:
    route: StrategyRoute
    symbol: str
    side: str


def plan_for_alert(
    alert: TradingViewAlert,
    registry: dict[tuple[str, str], StrategyRoute],
) -> BridgePlan | None:
    """Resolve the alert to a route; ``None`` means record-only."""
    route = registry.get((alert.strategy, alert.strategy_version))
    if route is None:
        return None
    symbol = route.symbols.get(alert.symbol)
    side = route.sides.get(alert.side)
    if symbol is None or side is None:
        return None
    return BridgePlan(route=route, symbol=symbol, side=side)


def _alert_meta(alert: TradingViewAlert, registry_version: int) -> dict:
    return {
        "signal_id": alert.signal_id,
        "tv_strategy": alert.strategy,
        "tv_strategy_version": alert.strategy_version,
        "tv_symbol": alert.symbol,
        "timeframe": alert.timeframe,
        "bar_close": alert.bar_close.isoformat(),
        "alert_side": alert.side,
        "alert_price": str(alert.price),
        "registry_version": registry_version,
    }


_US_TERMINAL = {"filled", "canceled", "expired", "rejected"}


def _us_entry_status(order: Any) -> str:
    filled_qty = order.filled_qty or Decimal(0)
    if order.status in _US_TERMINAL:
        if filled_qty:
            return "filled"
        return "rejected" if order.status == "rejected" else "canceled"
    return "partially_filled" if filled_qty else "accepted"


async def _send_us(
    recorder: MockStrategyRecorder,
    broker: Any,
    row: Any,
    request: OrderRequest,
    *,
    asof: date,
    confirm: bool,
) -> dict:
    """US paper leg mirroring the crypto _send claim-first shape."""
    if row.status != "planned":
        return {
            "client_order_id": row.client_order_id,
            "status": "replayed",
            "submitted": False,
        }
    try:
        await broker.prepare(request, side=row.side, asof=asof, confirm=confirm)
    except us_broker.PreDispatchRefusal:
        return {
            "client_order_id": row.client_order_id,
            "status": "preflight_refused",
            "submitted": False,
        }
    if not await recorder.claim(row.client_order_id):
        return {
            "client_order_id": row.client_order_id,
            "status": "replayed",
            "submitted": False,
        }
    try:
        order = await broker.submit(request, side=row.side, asof=asof, confirm=confirm)
        await recorder.update(
            row.client_order_id,
            status=_us_entry_status(order),
            broker_order_id=order.id,
            entry_price=order.filled_avg_price or None,
            opened_at=(datetime.now(UTC) if (order.filled_qty or Decimal(0)) else None),
            meta={
                "filled_qty": str(order.filled_qty or Decimal(0)),
                "broker_status": order.status,
            },
        )
    except us_broker.PreDispatchRefusal:
        # Only a pre-POST guard refusal carries positive no-send proof.
        await recorder.update(
            row.client_order_id,
            status="rejected",
            meta={
                "no_order_sent": True,
                "pre_dispatch_reason_class": "PreDispatchRefusal",
            },
        )
        return {
            "client_order_id": row.client_order_id,
            "status": "rejected",
            "submitted": False,
        }
    except BaseException:
        # Dispatch outcome unknown: the committed sending fence survives and
        # no exception grants permission to resend.
        try:
            await recorder.update(row.client_order_id, status="uncertain")
        except Exception:
            pass
        raise
    return {
        "client_order_id": row.client_order_id,
        "status": _us_entry_status(order),
        "submitted": True,
    }


async def _build_broker(venue: str, *, confirm: bool, asof: date):
    if venue == "alpaca_paper":
        broker = us_broker.UsPaperBroker()
        await broker.preflight(asof)
        return broker
    return await build_broker(venue, confirm=confirm)


async def run_signal(
    signal_id: str,
    *,
    registry: dict[tuple[str, str], StrategyRoute],
    confirm: bool,
    recorder: Any = None,
    broker: Any = None,
    session_factory: Any = None,
    asof: date | None = None,
    registry_version: int = 1,
) -> dict:
    """Bridge one recorded alert to at most one mock order.

    Returns a closed-vocabulary outcome dict. ``confirm`` is the per-call
    second gate; without it no POST is ever attempted.
    """
    require_bridge_enabled()
    if confirm is not True:
        raise ValueError("confirm=True required")
    if recorder is None:
        recorder = MockStrategyRecorder()
    if session_factory is None:
        from app.core.db import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    async with session_factory() as session:
        alert = await _get_alert(session, signal_id)
    if alert is None:
        return {"signal_id": signal_id, "status": "unknown_signal", "submitted": False}
    plan = plan_for_alert(alert, registry)
    if plan is None:
        # Unknown strategy or symbol: the alert stays record-only.
        return {"signal_id": signal_id, "status": "unregistered", "submitted": False}
    route = plan.route
    cid = client_order_id(signal_id)
    prior = await recorder.get(cid)
    if prior is not None and prior.status != "planned":
        # A replayed alert: its committed leg is never resent.
        return {
            "signal_id": signal_id,
            "client_order_id": cid,
            "status": "replayed",
            "submitted": False,
        }
    asof = asof or datetime.now(UTC).date()
    owns_broker = broker is None
    if owns_broker:
        broker = await _build_broker(route.venue, confirm=confirm, asof=asof)
    try:
        sid = strategy_id(route)
        qty, notional = route.qty, route.notional
        if route.venue != "alpaca_paper" and qty is None:
            rules = await broker.rules(plan.symbol)
            price = await broker.price(plan.symbol)
            qty = rules.floor(notional / price, price)
        intent = OrderIntent(
            strategy_id=sid,
            venue=route.venue,
            account_ref=broker.account_ref,
            episode_id=cid,
            symbol=plan.symbol,
            side=plan.side,
            qty=qty,
            notional=notional,
            client_order_id=cid,
            exit_due_at=None,
            meta=_alert_meta(alert, registry_version),
        )
        async with recorder.account_lock(
            venue=route.venue, account_ref=broker.account_ref
        ):
            current = await recorder.get(cid)
            if current is None:
                existing = await recorder.list_orders(
                    venue=route.venue, account_ref=broker.account_ref, strategy_id=sid
                )
                if len(existing) >= route.max_orders:
                    return {
                        "signal_id": signal_id,
                        "client_order_id": cid,
                        "status": "cap_reached",
                        "submitted": False,
                    }
            row = await recorder.record(intent)
        if route.venue == "alpaca_paper":
            request = OrderRequest(
                symbol=plan.symbol,
                side="buy" if plan.side == "buy" else "sell",
                qty=qty,
                notional=notional,
                type="market",
                time_in_force="day",
                client_order_id=cid,
            )
            outcome = await _send_us(
                recorder, broker, row, request, asof=asof, confirm=confirm
            )
        else:
            outcome = await _send_crypto(recorder, broker, row, confirm=confirm)
        return {"signal_id": signal_id, **outcome}
    finally:
        if owns_broker and route.venue != "alpaca_paper":
            await broker.aclose()
