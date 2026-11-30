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
from app.services.mock_strategy import us_broker
from app.services.mock_strategy.crypto_brokers import build_broker
from app.services.mock_strategy.crypto_orders import positive
from app.services.mock_strategy.crypto_runner import _save as _save_crypto
from app.services.mock_strategy.crypto_runner import _send as _send_crypto
from app.services.mock_strategy.recorder import MockStrategyRecorder, OrderIntent
from app.services.mock_strategy.us import UsPaperStrategy, order_request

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
ALERT_SIDES = {"BUY", "SELL"}
RECONCILABLE_STATUSES = {"sending", "uncertain", "accepted", "partially_filled"}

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
    account_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    symbols: dict[str, str] = Field(min_length=1)
    sides: dict[str, str]
    qty: Decimal | None = None
    notional: Decimal | None = None
    max_orders: int = Field(ge=1)

    @model_validator(mode="after")
    def _check_route(self) -> StrategyRoute:
        if self.venue not in BRIDGE_VENUES:
            raise ValueError("unsupported bridge venue")
        if (self.venue == "binance_futures_demo") != (self.account_ref is not None):
            raise ValueError(
                "futures routes require an explicit demo account fingerprint"
            )
        allowed_sides = (
            {"short"} if self.venue == "binance_futures_demo" else {"buy", "sell"}
        )
        if (
            not self.sides
            or not self.sides.keys() <= ALERT_SIDES
            or (not set(self.sides.values()) <= allowed_sides)
        ):
            raise ValueError("unsupported alert or venue side")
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


async def _send_us(
    recorder: MockStrategyRecorder,
    broker: Any,
    row: Any,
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
    request = order_request(row)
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
        observed = await UsPaperStrategy(recorder, broker)._observe(row, order)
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
        "status": observed.status,
        "submitted": True,
    }


async def _build_broker(venue: str, *, confirm: bool, asof: date):
    if venue == "alpaca_paper":
        broker = us_broker.UsPaperBroker()
        await broker.preflight(asof)
        return broker
    return await build_broker(venue, confirm=confirm)


async def _equity_reference_price(symbol: str) -> Decimal:
    from app.services.brokers.yahoo.client import fetch_fast_info

    quote = await fetch_fast_info(symbol)
    return positive(quote.get("close"))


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
        if route.account_ref is not None and route.account_ref != broker.account_ref:
            raise ValueError("configured broker does not match registry account")
        sid = strategy_id(route)
        async with recorder.account_lock(
            venue=route.venue, account_ref=broker.account_ref
        ):
            row = await recorder.get(cid)
            if row is not None and row.status != "planned":
                return {
                    "signal_id": signal_id,
                    "client_order_id": cid,
                    "status": "replayed",
                    "submitted": False,
                }
            if row is not None and (
                row.venue != route.venue
                or row.account_ref != broker.account_ref
                or row.strategy_id != sid
                or row.symbol != plan.symbol
                or row.side != plan.side
                or row.notional != route.notional
                or (route.qty is not None and row.qty != route.qty)
                or row.meta.get("signal_id") != signal_id
            ):
                raise ValueError("planned order route or account changed")
            if row is None:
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
            qty = route.qty if row is None else row.qty
            if route.venue == "alpaca_paper":
                price = await _equity_reference_price(plan.symbol)
            else:
                rules = await broker.rules(plan.symbol) if qty is None else None
                price = positive(await broker.price(plan.symbol))
                if rules is not None:
                    qty = rules.floor(route.notional / price, price)

            # The price-based ceiling is a reference check for market orders.
            effective_qty = qty if qty is not None else route.notional / price
            effective_notional = qty * price if qty is not None else route.notional
            if (
                effective_qty > LOCKED_LIMITS["max_qty"]
                or effective_notional > LOCKED_LIMITS["max_notional"]
            ):
                return {
                    "signal_id": signal_id,
                    "client_order_id": cid,
                    "status": "size_cap_exceeded",
                    "submitted": False,
                }
            if route.venue == "binance_futures_demo":
                position = await broker.client.get_preparation_state(symbol=plan.symbol)
                if (
                    position.position_amt != 0
                    or await broker.client.has_open_orders_for_preparation(
                        symbol=plan.symbol
                    )
                ):
                    return {
                        "signal_id": signal_id,
                        "client_order_id": cid,
                        "status": "futures_symbol_occupied",
                        "submitted": False,
                    }
            if row is None:
                row = await recorder.record(
                    OrderIntent(
                        strategy_id=sid,
                        venue=route.venue,
                        account_ref=broker.account_ref,
                        episode_id=cid,
                        symbol=plan.symbol,
                        side=plan.side,
                        qty=qty,
                        notional=route.notional,
                        client_order_id=cid,
                        exit_due_at=None,
                        meta=_alert_meta(alert, registry_version),
                    )
                )

            if row.venue == "alpaca_paper":
                outcome = await _send_us(
                    recorder, broker, row, asof=asof, confirm=confirm
                )
            else:
                outcome = await _send_crypto(recorder, broker, row, confirm=confirm)
        return {"signal_id": signal_id, **outcome}
    finally:
        if owns_broker and route.venue != "alpaca_paper":
            await broker.aclose()


async def reconcile_signal(signal_id: str, *, recorder: MockStrategyRecorder) -> dict:
    """Lookup positive evidence for a fenced order on its recorded mock account."""
    require_bridge_enabled()
    cid = client_order_id(signal_id)
    row = await recorder.get(cid)
    if row is None:
        return {"signal_id": signal_id, "status": "no_journal_row"}
    if row.venue not in BRIDGE_VENUES or row.meta.get("signal_id") != signal_id:
        raise ValueError("invalid bridge journal binding")
    if row.status not in RECONCILABLE_STATUSES:
        return {"signal_id": signal_id, "status": row.status}
    equity = row.venue == "alpaca_paper"
    broker = (
        us_broker.UsPaperBroker(read_only=True)
        if equity
        else await build_broker(row.venue, confirm=False, read_only=True)
    )
    try:
        if equity:
            await broker.refresh_account_ref()
        if broker.account_ref != row.account_ref:
            raise ValueError(
                "journal account does not match the configured mock account"
            )
        async with recorder.account_lock(venue=row.venue, account_ref=row.account_ref):
            row = await recorder.get(cid)
            if row.status not in RECONCILABLE_STATUSES:
                return {"signal_id": signal_id, "status": row.status}
            if equity:
                order = await broker.lookup_for_refresh(cid)
                if order is not None:
                    row = await UsPaperStrategy(recorder, broker)._observe(row, order)
            else:
                from app.services.brokers.alpaca.exceptions import (
                    AlpacaPaperOrderNotFound,
                )
                from app.services.brokers.binance.demo.errors import (
                    BinanceDemoOrderNotFound,
                )

                try:
                    evidence = await broker.evidence(row)
                except (BinanceDemoOrderNotFound, AlpacaPaperOrderNotFound):
                    return {"signal_id": signal_id, "status": row.status}
                if row.broker_order_id not in {None, evidence.broker_order_id}:
                    raise ValueError("broker order binding conflict")
                if evidence.filled_qty < Decimal(row.meta.get("filled_qty", "0")):
                    raise ValueError("broker cumulative fill quantity regressed")
                await _save_crypto(recorder, row, evidence)
                row = await recorder.get(cid)
        return {"signal_id": signal_id, "status": row.status}
    finally:
        if not equity:
            await broker.aclose()
