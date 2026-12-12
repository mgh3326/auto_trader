"""hk 8793 — issue the E1 v3 intents of one ``binance`` level plan version.

The account is the Binance Spot Demo (mock, play money). One buy row yields one intent;
a reduce row yields one intent per price leg (``target`` / ``stop``) exactly as the
other accounts do. The issuer places nothing: it checks the plan row, reads the demo
account, builds the intent and stores it (``BinanceDemoStore``). Orders only ever leave
through a child request.

Checks, in order (each a closed refusal code, nothing stored on a refusal):

* the row: market ``binance``, an ``active`` v2 row on the demo account, the buy or
  reduce trigger and price method of ``trigger_rules``, not expired;
* the newest plan version of the symbol (``plan_version_stale``), and the registry
  stage of the strategy for market ``binance`` (``mock_running`` or ``live``);
* the exchange filters of the symbol: quantity is floored to LOT_SIZE and
  the plan's executable prices must be on the PRICE_FILTER grid. The
  order must meet MIN_NOTIONAL and hk 8701's 1,000 USDT per-order cap;
* a buy: the demo account's free USDT less what earlier unsent intents hold; a reduce:
  the account's free + locked base asset, and never more than the fills this account
  has proven (order lookup + ``myTrades``) from its own earlier orders;
* no earlier order of the symbol is unsettled, and the retiring Python executor has not
  traded this plan version.

Units: prices in the intent are whole 1e-8 USDT (``schemas.execution_intent``); this
module's answer converts them back to exact USDT decimal strings.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal
from typing import Any, Final, Protocol
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from app.core.binance_demo_lifecycle import (
    OwnedPosition,
    binance_demo_buys_enabled,
    bound_root,
    floor_exit_price,
)
from app.schemas.execution_intent import (
    BINANCE_DEMO_ACCOUNT,
    BINANCE_DEMO_VENUE,
    BINANCE_USDT_SCALE,
    MAX_BINANCE_DEMO_NOTIONAL_E8,
    BinanceDemoInventory,
    BinanceDemoLevelPlanBinding,
    BinanceDemoLevelPlanIntentV3,
    e8_to_usdt,
    usdt_to_e8,
)
from app.services.execution_intent_gateway.decisions import IntentSnapshot
from app.services.execution_intent_gateway.level_plan_funding import (
    AccountLock,
    AccountLockBusy,
    AccountLockLost,
    HeldLock,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    _NAMESPACE,
    reduce_intent_id,
    submit_key,
)
from app.services.execution_intent_gateway.level_plan_source import LevelPlanRow
from app.services.execution_intent_gateway.store import (
    IntentConflict,
    IntentNotStorable,
)
from app.services.level_plans import trigger_rules

KST: Final = ZoneInfo("Asia/Seoul")
PLAN_MARKET: Final = "binance"
STRATEGY_PREFIX: Final = "level_plan_e1"
POLICY_VERSION: Final = "level-plan-e1-binance-demo-v1"

#: Closed refusal codes of this issuer. ``detail`` carries only closed context.
REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        "row_not_active",
        "row_not_v2",
        "market_not_supported",
        "account_type_not_demo",
        "venue_not_supported",
        "session_not_supported",
        "side_not_supported",
        "trigger_not_supported",
        "price_method_not_supported",
        "row_expired",
        "plan_version_stale",
        "strategy_not_live",
        "strategy_unavailable",
        "account_unassigned",
        "account_busy",
        "symbol_rules_unavailable",
        "price_zone_invalid",
        "plan_price_off_exchange_grid",
        "quantity_below_lot",
        "below_min_notional",
        "notional_cap_exceeded",
        "cash_unknown",
        "insufficient_cash",
        "position_unproven",
        "no_remaining_quantity",
        "prior_intent_unsettled",
        "python_executor_owns_plan",
        "leg_required",
        "delivery_mode_required",
        "delivery_mode_conflict",
        "binance_demo_symbol_has_manual_root",
        "binance_demo_buys_disabled",
        "binance_demo_root_unbound",
        "delivery_not_applicable",
        "trigger_required",
        "trigger_not_fired",
        "intent_invalid",
    }
)


class BinanceIssueRefused(Exception):
    def __init__(self, code: str, detail: Mapping[str, Any] | None = None) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError(f"unknown binance issue refusal {code!r}")
        super().__init__(code)
        self.code = code
        self.detail: dict[str, Any] = dict(detail or {})


@dataclass(frozen=True, slots=True)
class SymbolFilters:
    base_asset: str
    quote_asset: str
    step_size: Decimal
    min_qty: Decimal
    tick_size: Decimal
    min_price: Decimal
    min_notional: Decimal
    max_price: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class Holding:
    free: Decimal
    locked: Decimal


class BinanceDemoIssueReads(Protocol):
    """Everything the issuer reads outside the plan row. Reads only; no write."""

    async def account_ref(self) -> str | None: ...

    async def filters(self, symbol: str) -> SymbolFilters: ...

    async def holding(self, asset: str) -> Holding: ...

    async def reserved_notional_e8(
        self, account_ref: str, *, now: datetime, exclude: UUID
    ) -> int: ...

    async def strategy_authorized(self, strategy: str) -> bool: ...

    async def symbol_has_manual_root(self, symbol: str) -> bool: ...

    async def prior_unsettled(self, symbol: str, *, exclude: UUID) -> bool: ...

    async def executor_owns_plan(self, symbol: str, plan_version: int) -> bool: ...

    async def python_has_open_exposure(self, symbol: str) -> bool: ...

    async def e1_position(
        self, symbol: str, account_ref: str
    ) -> OwnedPosition | None: ...

    async def plan_is_current(
        self, symbol: str, plan_version: int, side: str
    ) -> bool: ...

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None: ...


class BinancePlanSource(Protocol):
    async def plan(self, plan_id: int) -> LevelPlanRow | None: ...

    async def latest_version(self, *, market: str, symbol: str) -> int | None: ...


class BinanceIntentWriter(Protocol):
    async def store_intent(
        self,
        intent: BinanceDemoLevelPlanIntentV3,
        *,
        now: datetime,
        account_lock: tuple[int, int] | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class BinanceIssueRequest:
    plan_id: int
    leg: str | None = None
    delivery: str | None = None
    quote: trigger_rules.Quote | None = None


@dataclass(frozen=True, slots=True)
class BinanceIssueResult:
    intent_id: UUID
    created: bool
    journal_key: str
    expires_at: datetime
    limit_price_usdt: str
    max_quantity_decimal: str
    #: The price the order is sent at; ``None`` for an intent that already existed
    #: (it was priced when it first fired).
    order_price_usdt: str | None


def strategy_of(row: LevelPlanRow) -> str:
    """The distinct strategy id of this path (never the Python executor's)."""
    return f"{STRATEGY_PREFIX}.{row.rule_version}"


def intent_id_for(row: LevelPlanRow, issue_day: date, leg: str | None) -> UUID:
    """One intent per (symbol, plan version, KST issue day, leg)."""
    if row.side == "reduce":
        assert leg is not None
        return reduce_intent_id(
            f"{PLAN_MARKET}-demo", row.symbol, row.plan_version, issue_day, leg
        )
    return uuid5(
        _NAMESPACE,
        f"level-plan:{PLAN_MARKET}-demo:{row.symbol}:{row.plan_version}:"
        f"{issue_day.isoformat()}",
    )


def floor_to_grid(value: Decimal, *, step: Decimal, base: Decimal) -> Decimal:
    if step <= 0:
        return value
    # ROUND_FLOOR, not ROUND_DOWN: a value below the grid origin must stay below it
    # (and be refused by the caller), never be rounded up to the origin.
    return base + ((value - base) / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _price_on_grid(price: Decimal, filters: SymbolFilters) -> bool:
    base, tick = filters.min_price, filters.tick_size
    return (
        price.is_finite()
        and base.is_finite()
        and tick.is_finite()
        and price > 0
        and 0 <= base <= price
        and tick >= 0
        and (tick == 0 or (price - base) % tick == 0)
    )


def _e8(value: Decimal) -> int:
    """Whole 1e-8 USDT of a price already on the exchange's grid (an exact value)."""
    return usdt_to_e8(format(value, "f"))


def _decimal_text(value: Decimal) -> str:
    text = format(value.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN), "f")
    return text


def _next_kst_midnight(now: datetime) -> datetime:
    day = now.astimezone(KST).date() + timedelta(days=1)
    return datetime.combine(day, time(0), tzinfo=KST).astimezone(UTC)


def _check_row(row: LevelPlanRow, request: BinanceIssueRequest, now: datetime) -> None:
    if row.market != PLAN_MARKET:
        raise BinanceIssueRefused("market_not_supported")
    if row.state != "active":
        raise BinanceIssueRefused("row_not_active")
    if row.account_type is None or row.trigger_kind is None or row.side is None:
        raise BinanceIssueRefused("row_not_v2")
    if row.account_type != "demo" or not row.mock_only:
        raise BinanceIssueRefused("account_type_not_demo")
    if row.venue != "BINANCE":
        raise BinanceIssueRefused("venue_not_supported")
    if row.session != "crypto_24h":
        raise BinanceIssueRefused("session_not_supported")
    if row.valid_until is None or row.valid_until <= now:
        raise BinanceIssueRefused("row_expired")
    if row.side == "buy":
        if row.trigger_kind != trigger_rules.BUY_TRIGGER_KIND:
            raise BinanceIssueRefused("trigger_not_supported")
        if row.price_method != trigger_rules.BUY_PRICE_METHOD:
            raise BinanceIssueRefused("price_method_not_supported")
        if (
            request.leg is not None
            or request.delivery is not None
            or request.quote is not None
        ):
            raise BinanceIssueRefused("delivery_not_applicable")
    elif row.side == "reduce":
        if row.trigger_kind != trigger_rules.REDUCE_TRIGGER_KIND:
            raise BinanceIssueRefused("trigger_not_supported")
        if row.price_method != trigger_rules.REDUCE_PRICE_METHOD:
            raise BinanceIssueRefused("price_method_not_supported")
        if request.leg not in ("target", "stop"):
            raise BinanceIssueRefused("leg_required")
        if request.delivery not in ("pre_submit", "trigger"):
            raise BinanceIssueRefused("delivery_mode_required")
    else:
        raise BinanceIssueRefused("side_not_supported")


async def issue_binance_intent(
    source: BinancePlanSource,
    reads: BinanceDemoIssueReads,
    writer: BinanceIntentWriter,
    *,
    row: LevelPlanRow,
    request: BinanceIssueRequest,
    now: datetime,
    lock: AccountLock | None = None,
) -> BinanceIssueResult:
    """Issue one intent. Raises :class:`BinanceIssueRefused` and stores nothing."""
    _check_row(row, request, now)
    buy = row.side == "buy"
    if buy and not binance_demo_buys_enabled():
        raise BinanceIssueRefused("binance_demo_buys_disabled")
    if not buy and request.delivery != "trigger":
        raise BinanceIssueRefused("delivery_not_applicable")
    latest = await source.latest_version(market=PLAN_MARKET, symbol=row.symbol)
    if latest != row.plan_version or not await reads.plan_is_current(
        row.symbol, row.plan_version, row.side or ""
    ):
        # The newest version of the symbol, in the batch the read API serves now.
        raise BinanceIssueRefused("plan_version_stale")
    if await reads.symbol_has_manual_root(row.symbol):
        raise BinanceIssueRefused("binance_demo_symbol_has_manual_root")
    if buy and await reads.python_has_open_exposure(row.symbol):
        raise BinanceIssueRefused("python_executor_owns_plan")
    issue_day = now.astimezone(KST).date()
    intent_id = intent_id_for(row, issue_day, request.leg)
    strategy = strategy_of(row)
    try:
        authorized = await reads.strategy_authorized(strategy)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry is not approval
        raise BinanceIssueRefused("strategy_unavailable") from exc
    if not authorized:
        raise BinanceIssueRefused("strategy_not_live")
    account_ref = await reads.account_ref()
    if account_ref is None:
        raise BinanceIssueRefused("account_unassigned")

    async def issue(lease: HeldLock | None = None) -> BinanceIssueResult:
        return await _issue_bound(
            row,
            request,
            reads,
            writer,
            intent_id=intent_id,
            strategy=strategy,
            account_ref=account_ref,
            now=now,
            lease=lease,
        )

    if not buy:
        return await issue()
    if lock is None:
        raise BinanceIssueRefused("account_busy")
    try:
        async with lock.hold(account_ref) as lease:
            return await issue(lease)
    except (AccountLockBusy, AccountLockLost) as exc:
        raise BinanceIssueRefused("account_busy") from exc


async def _issue_bound(
    row: LevelPlanRow,
    request: BinanceIssueRequest,
    reads: BinanceDemoIssueReads,
    writer: BinanceIntentWriter,
    *,
    intent_id: UUID,
    strategy: str,
    account_ref: str,
    now: datetime,
    lease: HeldLock | None,
) -> BinanceIssueResult:
    buy = row.side == "buy"
    existing = await reads.intent(intent_id)
    if existing is not None:
        if row.side == "reduce" and existing.level_plan_delivery != request.delivery:
            raise BinanceIssueRefused("delivery_mode_conflict")
        if not buy and bound_root(existing.authorization_ref) is None:
            raise BinanceIssueRefused("binance_demo_root_unbound")
        # The same plan version, day and leg: the stored intent, never a second one.
        return BinanceIssueResult(
            intent_id=intent_id,
            created=False,
            journal_key=submit_key(intent_id),
            expires_at=existing.expires_at,
            limit_price_usdt=e8_to_usdt(existing.limit_price_krw),
            max_quantity_decimal=format(existing.max_quantity_decimal or 0, "f"),
            order_price_usdt=None,
        )
    owned = None
    if not buy:
        try:
            owned = await reads.e1_position(row.symbol, account_ref)
        except Exception as exc:  # noqa: BLE001 - no positive evidence
            raise BinanceIssueRefused("position_unproven") from exc
        if owned is not None and owned.unresolved:
            raise BinanceIssueRefused("prior_intent_unsettled")
        if owned is None or owned.available <= 0:
            raise BinanceIssueRefused("no_remaining_quantity")
    try:
        filters = await reads.filters(row.symbol)
    except Exception as exc:  # noqa: BLE001
        raise BinanceIssueRefused("symbol_rules_unavailable") from exc
    if filters.quote_asset != "USDT":
        raise BinanceIssueRefused("symbol_rules_unavailable")
    if await reads.executor_owns_plan(row.symbol, row.plan_version):
        raise BinanceIssueRefused("python_executor_owns_plan")
    if await reads.prior_unsettled(row.symbol, exclude=intent_id):
        raise BinanceIssueRefused("prior_intent_unsettled")
    try:
        holding = await reads.holding(filters.base_asset)
    except Exception as exc:  # noqa: BLE001
        raise BinanceIssueRefused("position_unproven") from exc
    position = holding.free + holding.locked
    expires_at = min(row.valid_until or now, _next_kst_midnight(now))
    if expires_at <= now:
        raise BinanceIssueRefused("row_expired")

    ref = f"level-plan:{row.plan_id}:{row.plan_version}"
    if owned is None:
        built = await _build_buy(
            row, reads, filters, account_ref=account_ref, intent_id=intent_id, now=now
        )
        authorization_ref = ref
    else:
        built = _build_reduce(
            row,
            request,
            filters,
            holding,
            now,
            owned.available,
            exit_price_ceiling=owned.exit_price_ceiling,
        )
        authorization_ref = f"{ref}:root:{owned.root_id}"
    limit, notional_e8, quantity, order_price, invalidation_e8 = built
    try:
        limit_e8 = _e8(limit)
        order_price_usdt = e8_to_usdt(_e8(order_price))
    except ValueError as exc:
        raise BinanceIssueRefused("price_zone_invalid") from exc
    plan = BinanceDemoLevelPlanBinding(
        scoring_run_id=row.scoring_run_id,
        batch_id=row.batch_id,
        plan_id=row.plan_id,
        plan_version=row.plan_version,
        market="binance",
        side="buy" if buy else "reduce",
        account_ref=account_ref,
        venue="BINANCE",
        session="crypto_24h",
        invalidation_price_e8=invalidation_e8,
        leg=request.leg,
        delivery=request.delivery,
    )
    inventory = BinanceDemoInventory(
        position_at_authorization=_decimal_text(position),
        min_position_after=_decimal_text(position if buy else position - quantity),
        max_position_after=_decimal_text(position + quantity if buy else position),
    )
    try:
        intent = BinanceDemoLevelPlanIntentV3(
            schema_version=3,
            intent_id=intent_id,
            strategy=strategy,
            account=BINANCE_DEMO_ACCOUNT,
            venue=BINANCE_DEMO_VENUE,
            symbol=row.symbol,
            side="buy" if buy else "sell",
            max_quantity_decimal=_decimal_text(quantity),
            max_notional_usdt_e8=notional_e8,
            limit_price_usdt_e8=limit_e8,
            max_slippage_bps=0,
            expires_at=expires_at,
            inventory=inventory,
            policy_version=POLICY_VERSION,
            authorization_ref=authorization_ref,
            decision_ref=ref,
            level_plan=plan,
        )
    except ValueError as exc:
        raise BinanceIssueRefused("intent_invalid") from exc
    try:
        if lease is None:
            await writer.store_intent(intent, now=now)
        else:
            await lease.check()
            proof = getattr(lease, "proof", None)
            await writer.store_intent(
                intent, now=now, account_lock=proof() if callable(proof) else None
            )
    except IntentNotStorable as exc:
        code = str(exc)
        if code == "account_lock_lost":
            raise BinanceIssueRefused("account_busy") from exc
        raise BinanceIssueRefused(
            code if code in REFUSAL_CODES else "intent_invalid"
        ) from exc
    except IntentConflict as exc:
        concurrent = await reads.intent(intent_id)
        if (
            row.side == "reduce"
            and concurrent is not None
            and concurrent.level_plan_delivery != request.delivery
        ):
            raise BinanceIssueRefused("delivery_mode_conflict") from exc
        raise BinanceIssueRefused("intent_invalid") from exc
    return BinanceIssueResult(
        intent_id=intent_id,
        created=True,
        journal_key=submit_key(intent_id),
        expires_at=expires_at,
        limit_price_usdt=e8_to_usdt(limit_e8),
        max_quantity_decimal=_decimal_text(quantity),
        order_price_usdt=order_price_usdt,
    )


def _floored_quantity(raw: Decimal, filters: SymbolFilters) -> Decimal:
    quantity = floor_to_grid(raw, step=filters.step_size, base=filters.min_qty)
    if quantity < filters.min_qty:
        raise BinanceIssueRefused("quantity_below_lot")
    return quantity


def _notional_e8(quantity: Decimal, price: Decimal) -> int:
    return int(math.ceil(quantity * price * BINANCE_USDT_SCALE))


async def _build_buy(
    row: LevelPlanRow,
    reads: BinanceDemoIssueReads,
    filters: SymbolFilters,
    *,
    account_ref: str,
    intent_id: UUID,
    now: datetime,
) -> tuple[Decimal, int, Decimal, Decimal, int]:
    limit, upper, invalidation, stop, target = (
        row.price_lower,
        row.price_upper,
        row.invalidation_price,
        row.stop_price,
        row.sell_target_price,
    )
    if (
        limit is None
        or upper is None
        or invalidation is None
        or stop is None
        or target is None
        or row.quantity is None
    ):
        raise BinanceIssueRefused("row_not_v2")
    prices = (limit, upper, invalidation, stop, target)
    if not all(price.is_finite() for price in prices) or not (
        0 < invalidation < limit <= upper and 0 < stop < target
    ):
        raise BinanceIssueRefused("price_zone_invalid")
    if not all(_price_on_grid(price, filters) for price in prices):
        raise BinanceIssueRefused("plan_price_off_exchange_grid")
    if not filters.max_price.is_finite() or filters.max_price < 0:
        raise BinanceIssueRefused("symbol_rules_unavailable")
    if filters.max_price and max(prices) > filters.max_price:
        raise BinanceIssueRefused("price_zone_invalid")
    try:
        invalidation_e8 = _e8(invalidation)
    except ValueError as exc:
        raise BinanceIssueRefused("price_zone_invalid") from exc
    quantity = _floored_quantity(row.quantity, filters)
    notional = _notional_e8(quantity, limit)
    if quantity * limit < filters.min_notional:
        raise BinanceIssueRefused("below_min_notional")
    if notional > MAX_BINANCE_DEMO_NOTIONAL_E8:
        raise BinanceIssueRefused("notional_cap_exceeded")
    try:
        held = await reads.reserved_notional_e8(account_ref, now=now, exclude=intent_id)
        holding = await reads.holding(filters.quote_asset)
    except Exception as exc:  # noqa: BLE001 - an unread balance is not cash
        raise BinanceIssueRefused("cash_unknown") from exc
    free = int(holding.free * BINANCE_USDT_SCALE)
    if free - held < notional:
        raise BinanceIssueRefused(
            "insufficient_cash",
            {
                "free_usdt": e8_to_usdt(free),
                "held_usdt": e8_to_usdt(held),
                "required_usdt": e8_to_usdt(notional),
            },
        )
    return limit, notional, quantity, limit, invalidation_e8


def _build_reduce(
    row: LevelPlanRow,
    request: BinanceIssueRequest,
    filters: SymbolFilters,
    holding: Holding,
    now: datetime,
    proven: Decimal,
    *,
    exit_price_ceiling: Decimal | None = None,
) -> tuple[Decimal, int, Decimal, Decimal, None]:
    if (
        row.sell_target_price is None
        or row.stop_price is None
        or row.price_lower is None
        or row.price_upper is None
        or row.quantity is None
        or row.trigger_params is None
    ):
        raise BinanceIssueRefused("row_not_v2")
    target, stop, protective_floor = (
        row.sell_target_price,
        row.stop_price,
        row.price_lower,
    )
    if not all(
        price.is_finite() for price in (target, stop, protective_floor, row.price_upper)
    ):
        raise BinanceIssueRefused("price_zone_invalid")
    if not (0 < protective_floor <= stop < target):
        raise BinanceIssueRefused("price_zone_invalid")
    if request.leg == "target":
        floor, high = target, target
    else:
        floor, high = protective_floor, stop
    if not _price_on_grid(floor, filters):
        raise BinanceIssueRefused("plan_price_off_exchange_grid")
    if not filters.max_price.is_finite() or filters.max_price < 0:
        raise BinanceIssueRefused("symbol_rules_unavailable")
    high = min(high, row.price_upper, filters.max_price or high)
    if exit_price_ceiling is not None and exit_price_ceiling <= high:
        # A historical ceiling bounds the executable range. It is not a new order price.
        legal_ceiling = floor_exit_price(
            exit_price_ceiling, min_price=filters.min_price, tick_size=filters.tick_size
        )
        if legal_ceiling is None:
            raise BinanceIssueRefused("price_zone_invalid")
        high = legal_ceiling
    if high < floor:
        raise BinanceIssueRefused("price_zone_invalid")
    if request.quote is None:
        raise BinanceIssueRefused("trigger_required")
    decision = trigger_rules.evaluate(
        trigger_kind=row.trigger_kind or "",
        trigger_params=dict(row.trigger_params),
        price_lower=protective_floor,
        price_upper=target,
        quote=request.quote,
        now=now,
    )
    wanted = "target" if request.leg == "target" else "stop"
    if (
        decision.action != "fire"
        or decision.leg != wanted
        or decision.order_price is None
    ):
        raise BinanceIssueRefused("trigger_not_fired", {"reason": decision.reason})
    order_price = min(max(decision.order_price, floor), high)
    if not _price_on_grid(order_price, filters):
        if order_price in (stop, row.price_upper):
            raise BinanceIssueRefused("plan_price_off_exchange_grid")
        raise BinanceIssueRefused("price_zone_invalid")
    # The most this account can sell: never more than the plan, the free base asset,
    # or the fills it has proven from its own earlier orders.
    raw = min(row.quantity, holding.free, proven)
    if raw <= 0:
        raise BinanceIssueRefused("no_remaining_quantity")
    quantity = _floored_quantity(raw, filters)
    cap_quantity = floor_to_grid(
        Decimal(MAX_BINANCE_DEMO_NOTIONAL_E8) / BINANCE_USDT_SCALE / high,
        step=filters.step_size,
        base=filters.min_qty,
    )
    quantity = min(quantity, cap_quantity)
    if quantity < filters.min_qty:
        raise BinanceIssueRefused("notional_cap_exceeded")
    if quantity * floor < filters.min_notional:
        raise BinanceIssueRefused("below_min_notional")
    notional = _notional_e8(quantity, high)
    return floor, notional, quantity, order_price, None
