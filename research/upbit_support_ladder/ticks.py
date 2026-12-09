"""Upbit KRW-market order price unit as a small pure function (hk 8590).

A copy of the public table that ``app.core.upbit_tick`` carries (Upbit Developer
Center, "원화 마켓 주문 가격 단위", in force since 2025-07-31); research code does
not import ``app``. ``tests/research/upbit_support_ladder/test_ticks.py``
asserts the two tables agree. The table of 2025-07-31 is applied to every date:
before that day a few ranges used a larger unit, a difference far below one
basis point of any limit price used here.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

#: ``(lower bound inclusive, tick)`` from the highest range down.
TICK_TABLE: tuple[tuple[Decimal, Decimal], ...] = (
    (Decimal("2000000"), Decimal("1000")),
    (Decimal("1000000"), Decimal("1000")),
    (Decimal("500000"), Decimal("500")),
    (Decimal("100000"), Decimal("100")),
    (Decimal("50000"), Decimal("50")),
    (Decimal("10000"), Decimal("10")),
    (Decimal("5000"), Decimal("5")),
    (Decimal("1000"), Decimal("1")),
    (Decimal("100"), Decimal("1")),
    (Decimal("10"), Decimal("0.1")),
    (Decimal("1"), Decimal("0.01")),
    (Decimal("0.1"), Decimal("0.001")),
    (Decimal("0.01"), Decimal("0.0001")),
    (Decimal("0.001"), Decimal("0.00001")),
    (Decimal("0.0001"), Decimal("0.000001")),
    (Decimal("0.00001"), Decimal("0.0000001")),
)
_BELOW_TABLE_TICK = Decimal("0.00000001")


def krw_tick(price: Decimal) -> Decimal:
    if not price.is_finite() or price <= 0:
        raise ValueError("price must be a finite positive Decimal")
    for lower_bound, tick in TICK_TABLE:
        if price >= lower_bound:
            return tick
    return _BELOW_TABLE_TICK


def floor_to_tick(price: float) -> float:
    """Largest valid order price not above ``price`` (a buy limit rounds down)."""
    if not math.isfinite(price) or price <= 0:
        raise ValueError("price must be finite and positive")
    exact = Decimal(repr(price))
    tick = krw_tick(exact)
    steps = (exact / tick).to_integral_value(rounding=ROUND_FLOOR)
    return float(steps * tick)


def ceil_to_tick(price: float) -> float:
    """Smallest valid order price not below ``price``."""
    if not math.isfinite(price) or price <= 0:
        raise ValueError("price must be finite and positive")
    exact = Decimal(repr(price))
    tick = krw_tick(exact)
    steps = (exact / tick).to_integral_value(rounding=ROUND_CEILING)
    return float(steps * tick)
