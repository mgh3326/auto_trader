from decimal import Decimal

import pytest

from app.services.kis_live_p2_costs import (
    DAILY_LOSS_LIMIT_KRW,
    daily_loss_limit_reached,
    reserve_fill_cost,
)


@pytest.mark.parametrize(
    ("side", "price", "expected"),
    [
        ("buy", 69_900, 111),
        ("sell", 69_900, 251),
        ("buy", 200_000, 530),
        ("sell", 300_000, 1145),
    ],
)
def test_reserves_rounded_charges_and_one_tick(side, price, expected):
    cost = reserve_fill_cost(side=side, fill_price=price)

    assert cost.reserved == expected
    assert cost.loss_gate_cost == expected
    assert cost.cost_basis == "reserved_upper_bound"


@pytest.mark.parametrize(
    ("fee", "tax", "expected"), [("10", "0", 111), ("150", "15", 165)]
)
def test_broker_cost_can_raise_but_cannot_reduce_loss_gate_cost(fee, tax, expected):
    cost = reserve_fill_cost(
        side="buy",
        fill_price=69_900,
        broker_fee=Decimal(fee),
        broker_tax=Decimal(tax),
    )

    assert cost.reserved == 111
    assert cost.loss_gate_cost == expected
    assert cost.cost_basis == "broker_reported"


def test_partial_cost_evidence_retains_reservation_basis():
    cost = reserve_fill_cost(side="sell", fill_price=69_900, broker_tax=Decimal("300"))

    assert cost.loss_gate_cost == 300
    assert cost.cost_basis == "reserved_upper_bound"


@pytest.mark.parametrize("fee", [Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_reported_cost_is_rejected(fee):
    with pytest.raises(ValueError, match="finite and non-negative"):
        reserve_fill_cost(side="buy", fill_price=69_900, broker_fee=fee)


def test_daily_loss_gate_uses_both_filled_legs_and_blocks_at_the_limit():
    costs = (
        reserve_fill_cost(side="buy", fill_price=69_900),
        reserve_fill_cost(
            side="sell",
            fill_price=69_900,
            broker_fee=Decimal("240"),
            broker_tax=Decimal("60"),
        ),
    )

    assert not daily_loss_limit_reached(Decimal("-199588"), costs)
    assert daily_loss_limit_reached(Decimal("-199589"), costs)


def test_daily_loss_limit_is_the_stage_one_value():
    assert DAILY_LOSS_LIMIT_KRW == Decimal("200000")


@pytest.mark.parametrize(
    ("side", "price", "quantity", "expected"),
    [
        # buy: ceil(50,000 x 20 x 0.00015) = 150, plus 20 ticks of 100 KRW.
        ("buy", 50_000, 20, 150 + 20 * 100),
        # sell: ceil(50,000 x 20 x 0.00215) = 2,150, plus 20 ticks of 100 KRW.
        ("sell", 50_000, 20, 2_150 + 20 * 100),
        # a single 1,158,000 KRW share keeps the one-share reservation.
        ("buy", 1_158_000, 1, 174 + 1_000),
    ],
)
def test_reservation_scales_with_the_filled_quantity(side, price, quantity, expected):
    cost = reserve_fill_cost(side=side, fill_price=price, quantity=quantity)

    assert cost.reserved == expected
    assert cost.loss_gate_cost == expected


def test_loss_projection_counts_a_twenty_share_round_trip_in_full():
    buy = reserve_fill_cost(side="buy", fill_price=50_000, quantity=20)
    sell = reserve_fill_cost(side="sell", fill_price=50_000, quantity=20)
    reserved = buy.reserved + sell.reserved  # 2,150 + 4,150 = 6,300

    assert reserved == 6_300
    assert not daily_loss_limit_reached(Decimal("-193699"), (buy, sell))
    assert daily_loss_limit_reached(Decimal("-193700"), (buy, sell))
    # The one-share reservation would have under-counted the same round trip.
    one = reserve_fill_cost(side="buy", fill_price=50_000)
    assert one.reserved < buy.reserved


@pytest.mark.parametrize("quantity", [0, -1, 1.0, True])
def test_quantity_must_be_a_positive_whole_share_count(quantity):
    with pytest.raises(ValueError, match="positive whole share quantity"):
        reserve_fill_cost(side="buy", fill_price=50_000, quantity=quantity)
