"""Upbit KRW price grid for the replay (hk 6024). Pinned by the manifest.

The table is Upbit's general KRW order-price unit table in force since
2025-07-31 (https://docs.upbit.com/kr/docs/krw-market-info). It is copied
here, not imported from ``app``, so the research package stays free of the
runtime; ``tests/research/upbit_book_replay/test_ticks.py`` pins it equal to
``app.core.upbit_tick`` for every range.
"""

from __future__ import annotations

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
_BELOW_TABLE = Decimal("0.00000001")
_EPS = Decimal("0.000000000001")


def tick_at(price: Decimal) -> Decimal:
    """The order price unit for a positive price."""
    if price <= 0:
        raise ValueError("price must be positive")
    for lower, tick in TICK_TABLE:
        if price >= lower:
            return tick
    return _BELOW_TABLE


def _snap(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (price / tick).to_integral_value(rounding=rounding) * tick


def next_up(price: Decimal) -> Decimal:
    """The lowest grid price strictly above ``price`` (one tick up)."""
    t = tick_at(price)
    return _snap(price, t, ROUND_FLOOR) + t


def next_down(price: Decimal) -> Decimal:
    """The highest grid price strictly below ``price`` (one tick down)."""
    t = tick_at(price - _EPS)
    return _snap(price, t, ROUND_CEILING) - t
