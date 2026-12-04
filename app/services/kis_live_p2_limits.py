"""Locked limits shared across the KIS live P2 execution path."""

from datetime import date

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


# The P2 envelope (hk 8457): one definition read by the runner and by journal
# claim admission, so every origin writing the shared journal is held to it.
P2_SYMBOLS = (
    "005930",
    "000270",
    "000660",
    "005380",
    "012450",
    "035420",
    "042700",
    "068270",
    "105560",
    "373220",
)
"""Fixed P2 symbols (decision/2026-11-30/at-p2-symbols-and-cap)."""

P2_ENDS = date(2026, 12, 31)
"""Last KST date a P2 claim may be written."""
