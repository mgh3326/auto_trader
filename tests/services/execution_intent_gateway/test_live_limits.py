"""The stage-one boundaries used by the live intent gateway."""

from decimal import Decimal

import pytest

from app.services.execution_intent_gateway import live_limits


@pytest.mark.parametrize(
    ("account", "quantity", "price", "allowed"),
    [
        ("kis_live", 10, "100000", True),
        ("kis_live", 11, "100000", False),
        ("kis_live", 1, "1000001", True),
        ("kis_live", 1, "1500000", True),
        ("kis_live", 2, "1000001", False),
        ("kis_live", 1, "1500001", False),
        ("kis_live", 1, "100000.1", False),
        ("toss_live", 3, "500", True),
        ("toss_live", 3, "500.01", False),
        ("toss_live", 1, "1500", True),
        ("toss_live", 1, "1500.01", False),
        ("toss_live", 1, "NaN", False),
        ("toss_live", 1, "Infinity", False),
        ("toss_live", 0, "10", False),
        ("other", 1, "10", False),
    ],
)
def test_stage_one_order_boundaries(account, quantity, price, allowed):
    assert live_limits.within_stage_one_limit(
        account, quantity=quantity, price=Decimal(price)
    ) is allowed


def test_stage_one_constants_are_locked(monkeypatch):
    live_limits.assert_stage_one_limits_locked()
    monkeypatch.setattr(live_limits.p6, "ORDER_NOTIONAL_USD", Decimal("1501"))
    with pytest.raises(RuntimeError, match="unexpected approved-strategy"):
        live_limits.within_stage_one_limit(
            "toss_live", quantity=1, price=Decimal("1")
        )


@pytest.mark.parametrize("quantity", [True, 1.0, -1])
def test_quantity_must_be_a_positive_integer(quantity):
    assert not live_limits.within_stage_one_limit(
        "toss_live", quantity=quantity, price=Decimal("1")
    )
