"""Locked per-intent limits for the approved-strategy live forwarders.

Prices are in the account's quote currency; no exchange-rate approximation is
used. The Korean one-share exception applies only to the pilot's fixed limit.
"""

from decimal import Decimal

from app.services import kis_live_p2_limits as p2
from app.services.kis_us_daymarket_pilot import limits as p6


def within_stage_one_limit(account: str, *, quantity: int, price: Decimal) -> bool:
    """Whether one whole-share order fits the matching stage-one pilot limit."""
    assert_stage_one_limits_locked()
    if type(quantity) is not int or quantity < 1 or not isinstance(price, Decimal):
        return False
    if not price.is_finite() or price <= 0:
        return False
    if account == "kis_live":
        if price != price.to_integral_value() or price > p2.P2_PRICE_CAP:
            return False
        return quantity <= p2.p2_order_quantity(int(price))
    if account == "toss_live":
        return price * quantity <= p6.ORDER_NOTIONAL_USD
    return False


def assert_stage_one_limits_locked() -> None:
    """Fail closed if the pilot constants no longer match the approved values."""
    if (p2.P2_ORDER_NOTIONAL_KRW, p2.P2_PRICE_CAP, p6.ORDER_NOTIONAL_USD) != (
        1_000_000,
        1_500_000,
        Decimal("1500"),
    ):
        raise RuntimeError("unexpected approved-strategy stage-one limits")
