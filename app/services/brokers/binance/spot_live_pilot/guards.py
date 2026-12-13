"""Pure, fail-closed order terms for the Binance spot manual pilot."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext

from . import constants


class Refused(ValueError):
    """A stable refusal code, containing no account or credential data."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Order:
    symbol: str
    side: str
    origin: str
    price: Decimal
    quantity: Decimal
    line_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Book:
    bid: Decimal
    ask: Decimal
    request_started: float


@dataclass(frozen=True, slots=True)
class Position:
    orders_today: int
    held_cost_usdt: Decimal | None
    open_buy_cost_usdt: Decimal | None
    realized_pnl_today_usdt: Decimal | None
    held_base: Decimal | None
    open_sell_base: Decimal | None
    account_free_base: Decimal | None
    symbol_uncertain: bool
    account_free_quote: Decimal | None = None


def _number(value: object, *, positive: bool = False) -> Decimal:
    # Exact values only; the journal uses NUMERIC(38,18), which must not round.
    if (
        type(value) is not Decimal
        or not value.is_finite()
        or value.as_tuple().exponent < -18
        or (value and value.adjusted() > 19)
        or value < 0
        or (positive and value == 0)
    ):
        raise Refused("invalid_decimal")
    return value


def check_order(
    order: Order,
    book: Book,
    position: Position,
    *,
    now: datetime,
    monotonic_now: float,
) -> None:
    """Check one admission against an already-serialized journal projection.

    ``request_started`` bounds local observation age only: Binance bookTicker
    supplies no exchange timestamp. This is the operator-approved freshness rule.
    At the pre-send recheck, the projection must exclude this order's own claim.
    """
    constants.assert_limits_locked()
    if order.symbol not in constants.LOCKED_LIMITS.symbols:
        raise Refused("symbol_not_allowed")
    # BNB may also be charged as the fee on a BNB sell. The allowed evidence
    # sources do not yet prove a bound on that extra base-asset debit.
    if order.symbol == "BNBUSDT":
        raise Refused("bnb_fee_bound_unproven")
    if order.side not in {"BUY", "SELL"} or order.origin not in {"board", "fillwire"}:
        raise Refused("order_shape_invalid")
    if order.origin == "fillwire" and order.side != "SELL":
        raise Refused("fillwire_sell_only")
    price = _number(order.price, positive=True)
    quantity = _number(order.quantity, positive=True)
    bid = _number(book.bid, positive=True)
    ask = _number(book.ask, positive=True)
    if bid > ask:
        raise Refused("book_crossed")
    if (
        not 0
        <= monotonic_now - book.request_started
        <= constants.LOCKED_LIMITS.quote_max_age_seconds
    ):
        raise Refused("book_stale")
    if type(position.orders_today) is not int or position.orders_today < 0:
        raise Refused("order_count_unknown")
    if position.orders_today >= constants.LOCKED_LIMITS.orders_per_kst_day:
        raise Refused("daily_order_limit")
    if type(position.symbol_uncertain) is not bool or position.symbol_uncertain:
        raise Refused("symbol_uncertain")
    if now.tzinfo is None or now.utcoffset() is None:
        raise Refused("time_unknown")

    with localcontext() as context:
        # Two NUMERIC(38,18) operands require more than the default precision.
        context.prec = 100
        notional = price * quantity
        if notional > constants.LOCKED_LIMITS.order_notional_usdt:
            raise Refused("order_notional_limit")
        if order.side == "BUY":
            if now >= constants.LOCKED_LIMITS.buy_end_exclusive_utc:
                raise Refused("buy_pilot_expired")
            if price > ask * constants.LOCKED_LIMITS.buy_ask_factor:
                raise Refused("buy_price_above_guard")
            if position.account_free_quote is None:
                raise Refused("buy_balance_unknown")
            if notional > _number(position.account_free_quote):
                raise Refused("account_free_quote_exceeded")
            if (
                position.held_cost_usdt is None
                or position.open_buy_cost_usdt is None
                or position.realized_pnl_today_usdt is None
            ):
                raise Refused("buy_risk_unknown")
            held_cost = _number(position.held_cost_usdt)
            open_cost = _number(position.open_buy_cost_usdt)
            pnl = position.realized_pnl_today_usdt
            if type(pnl) is not Decimal or not pnl.is_finite():
                raise Refused("buy_risk_unknown")
            if pnl <= -constants.LOCKED_LIMITS.daily_realized_loss_usdt:
                raise Refused("daily_loss_limit")
            if (
                held_cost + open_cost + notional
                > constants.LOCKED_LIMITS.held_cost_and_open_buys_usdt
            ):
                raise Refused("held_cost_limit")
            return

        if price < bid * constants.LOCKED_LIMITS.sell_bid_factor:
            raise Refused("sell_price_below_guard")
        if order.origin == "fillwire":
            line = _number(order.line_price, positive=True)
            expected = max(
                bid * constants.LOCKED_LIMITS.exit_bid_factor,
                line * constants.LOCKED_LIMITS.exit_line_factor,
            )
            if price < expected:
                raise Refused("fillwire_price_below_floor")
        if (
            position.held_base is None
            or position.open_sell_base is None
            or position.account_free_base is None
        ):
            raise Refused("sell_quantity_unknown")
        held = _number(position.held_base)
        reserved = _number(position.open_sell_base)
        free = _number(position.account_free_base)
        if reserved > held or quantity > held - reserved:
            raise Refused("pilot_quantity_exceeded")
        if quantity > free:
            raise Refused("account_free_exceeded")
