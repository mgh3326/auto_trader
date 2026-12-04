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
        ("kis_live", 1, "NaN", False),
        ("kis_live", 1, "Infinity", False),
        ("kis_live", 0, "10", False),
        # hk 8463: whole USD cents, at most 150,000 cents (1,500 USD) per order.
        ("toss_live", 1, "10", True),
        ("toss_live", 1, "150000", True),
        ("toss_live", 1, "150001", False),
        ("toss_live", 10, "15000", True),
        ("toss_live", 11, "15000", False),
        ("toss_live", 1, "100.5", False),
        ("toss_live", 0, "10", False),
        ("other", 1, "10", False),
    ],
)
def test_stage_one_order_boundaries(account, quantity, price, allowed):
    assert (
        live_limits.within_stage_one_limit(
            account, quantity=quantity, price=Decimal(price)
        )
        is allowed
    )


@pytest.mark.parametrize("constant", ["P2_ORDER_NOTIONAL_KRW", "P2_PRICE_CAP"])
def test_stage_one_constants_are_locked(monkeypatch, constant):
    live_limits.assert_stage_one_limits_locked()
    monkeypatch.setattr(live_limits.p2, constant, 9_999_999)
    with pytest.raises(RuntimeError, match="unexpected approved-strategy"):
        live_limits.within_stage_one_limit("kis_live", quantity=1, price=Decimal("1"))


@pytest.mark.parametrize("quantity", [True, 1.0, -1])
def test_quantity_must_be_a_positive_integer(quantity):
    assert not live_limits.within_stage_one_limit(
        "kis_live", quantity=quantity, price=Decimal("1")
    )


def test_toss_stage_one_constant_is_locked(monkeypatch):
    monkeypatch.setattr(live_limits, "TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS", 999_999)
    with pytest.raises(RuntimeError, match="unexpected approved-strategy"):
        live_limits.within_stage_one_limit("toss_live", quantity=1, price=Decimal("1"))
