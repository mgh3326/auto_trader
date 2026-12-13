"""Risk decisions use only exact terms and the pilot's own inventory."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from app.services.brokers.binance.spot_live_pilot import constants
from app.services.brokers.binance.spot_live_pilot.guards import (
    Book,
    Order,
    Position,
    Refused,
    check_order,
)

NOW = datetime(2027, 1, 1, tzinfo=UTC)
BOOK = Book(bid=D("99"), ask=D("100"), request_started=10.0)
POSITION = Position(
    orders_today=0,
    held_cost_usdt=D("0"),
    open_buy_cost_usdt=D("0"),
    realized_pnl_today_usdt=D("0"),
    held_base=D("2"),
    open_sell_base=D("0"),
    account_free_base=D("2"),
    symbol_uncertain=False,
    account_free_quote=D("1000"),
)
BUY = Order("BTCUSDT", "BUY", "board", D("100"), D("1"))
SELL = Order("BTCUSDT", "SELL", "board", D("99"), D("1"))


def _check(order=BUY, book=BOOK, position=POSITION, *, now=NOW, tick=15.0):
    check_order(order, book, position, now=now, monotonic_now=tick)


@pytest.mark.parametrize(
    ("price", "reason"),
    [("100.5", None), ("100.50000001", "buy_price_above_guard")],
)
def test_buy_price_boundary(price, reason):
    if reason is None:
        _check(replace(BUY, price=D(price)))
    else:
        with pytest.raises(Refused, match=reason):
            _check(replace(BUY, price=D(price)))


@pytest.mark.parametrize(
    "free,reason",
    [(None, "buy_balance_unknown"), (D("99"), "account_free_quote_exceeded")],
)
def test_buy_requires_sufficient_free_quote(free, reason):
    with pytest.raises(Refused, match=reason):
        _check(position=replace(POSITION, account_free_quote=free))


@pytest.mark.parametrize(
    ("price", "reason"),
    [("98.505", None), ("98.50499999", "sell_price_below_guard")],
)
def test_sell_price_boundary(price, reason):
    if reason is None:
        _check(replace(SELL, price=D(price)))
    else:
        with pytest.raises(Refused, match=reason):
            _check(replace(SELL, price=D(price)))


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"held_base": D("1"), "open_sell_base": D("0.1")}, "pilot_quantity_exceeded"),
        (
            {"held_base": D("0"), "account_free_base": D("100")},
            "pilot_quantity_exceeded",
        ),
        ({"held_base": D("2"), "account_free_base": D("0.9")}, "account_free_exceeded"),
        ({"held_base": None}, "sell_quantity_unknown"),
        ({"open_sell_base": D("3")}, "pilot_quantity_exceeded"),
    ],
)
def test_sell_uses_pilot_inventory_and_free_balance(changes, reason):
    with pytest.raises(Refused, match=reason):
        _check(SELL, position=replace(POSITION, **changes))


def test_fillwire_exit_formula_checks_both_terms():
    _check(replace(SELL, origin="fillwire", price=D("98.802"), line_price=D("90")))
    _check(replace(SELL, origin="fillwire", price=D("99.99"), line_price=D("101")))
    _check(replace(SELL, origin="fillwire", price=D("98.803"), line_price=D("90")))
    with pytest.raises(Refused, match="fillwire_price_below_floor"):
        _check(replace(SELL, origin="fillwire", price=D("98.801"), line_price=D("90")))


@pytest.mark.parametrize(
    ("position", "reason"),
    [
        ({"orders_today": 20}, "daily_order_limit"),
        ({"orders_today": True}, "order_count_unknown"),
        ({"symbol_uncertain": True}, "symbol_uncertain"),
        ({"realized_pnl_today_usdt": D("-50")}, "daily_loss_limit"),
        ({"realized_pnl_today_usdt": None}, "buy_risk_unknown"),
        (
            {"held_cost_usdt": D("400"), "open_buy_cost_usdt": D("101")},
            "held_cost_limit",
        ),
        ({"held_cost_usdt": None}, "buy_risk_unknown"),
    ],
)
def test_buy_limits_and_unknowns(position, reason):
    with pytest.raises(Refused, match=reason):
        _check(position=replace(POSITION, **position))


def test_limits_accept_exact_boundaries():
    _check(
        replace(BUY, price=D("100"), quantity=D("2")),
        position=replace(
            POSITION, held_cost_usdt=D("300"), open_buy_cost_usdt=D("100")
        ),
    )
    with pytest.raises(Refused, match="order_notional_limit"):
        _check(replace(BUY, price=D("100"), quantity=D("2.00000001")))


def test_order_checks_reject_a_mutated_envelope(monkeypatch):
    monkeypatch.setattr(
        constants,
        "LOCKED_LIMITS",
        replace(constants.LOCKED_LIMITS, order_notional_usdt=D("1000")),
    )
    with pytest.raises(RuntimeError, match="pilot_limits_changed"):
        _check()


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_bnb_is_closed_until_a_pilot_owned_exit_fee_bound_is_proven(side):
    order = replace(BUY if side == "BUY" else SELL, symbol="BNBUSDT")
    with pytest.raises(Refused, match="bnb_fee_bound_unproven"):
        _check(
            order,
            position=replace(POSITION, held_base=D("1"), account_free_base=D("2")),
        )


def test_buy_expiry_does_not_block_exits():
    expiry = datetime(2027, 3, 31, 15, tzinfo=UTC)
    with pytest.raises(Refused, match="buy_pilot_expired"):
        _check(now=expiry)
    _check(SELL, now=expiry)


@pytest.mark.parametrize(
    ("order", "book", "tick", "reason"),
    [
        (BUY, replace(BOOK, bid=D("101")), 15.0, "book_crossed"),
        (BUY, BOOK, 15.01, "book_stale"),
        (BUY, BOOK, 9.0, "book_stale"),
        (replace(BUY, symbol="DOGEUSD"), BOOK, 15.0, "symbol_not_allowed"),
        (replace(BUY, origin="fillwire"), BOOK, 15.0, "fillwire_sell_only"),
        (replace(BUY, price=D("NaN")), BOOK, 15.0, "invalid_decimal"),
        (
            replace(BUY, quantity=D("0.0000000000000000001")),
            BOOK,
            15.0,
            "invalid_decimal",
        ),
    ],
)
def test_refusals(order, book, tick, reason):
    with pytest.raises(Refused, match=reason):
        _check(order, book, tick=tick)
