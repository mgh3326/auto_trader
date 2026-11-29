from decimal import Decimal

import pytest

from app.services.kis_live_p2_costs import daily_loss_limit_reached, reserve_fill_cost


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

    assert not daily_loss_limit_reached(Decimal("-99588"), costs)
    assert daily_loss_limit_reached(Decimal("-99589"), costs)
