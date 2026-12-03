"""Locked limits shared across the KIS live P2 execution path."""

P2_PRICE_CAP = 1_500_000
"""Per-share price cap (KRW)."""

P2_ORDER_NOTIONAL_KRW = 1_000_000
"""Stage-1 per-order notional target (KRW), in whole shares (hk 8217)."""


def p2_order_quantity(price: int) -> int:
    """Whole shares for one pilot order: floor(1,000,000 / price), at least 1.

    A share priced inside the per-share cap is always buyable with one share
    even when it costs more than the notional target (000660-class names).
    """
    if type(price) is not int or not 0 < price <= P2_PRICE_CAP:
        raise ValueError("P2 price must be a positive whole won within the cap")
    return max(1, P2_ORDER_NOTIONAL_KRW // price)
