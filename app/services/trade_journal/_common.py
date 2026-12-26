"""Small pure helpers shared by the trade-journal services."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.core.symbol import to_db_symbol


def average_or_none(values: list) -> float | None:
    """Mean of the parseable values, or ``None`` when there are none."""
    nums: list[Decimal] = []
    for v in values:
        if v is None:
            continue
        try:
            nums.append(Decimal(str(v)))
        except (InvalidOperation, TypeError, ValueError):
            continue
    if not nums:
        return None
    return float(sum(nums) / len(nums))


def normalize_instrument_symbol(symbol: str, instrument_type: str) -> str:
    """Stored spelling of ``symbol`` for the given instrument type."""
    normalized = symbol.strip().upper()
    if instrument_type == "crypto":
        if normalized and "-" not in normalized:
            return f"KRW-{normalized}"
        return normalized
    if instrument_type == "equity_us":
        return to_db_symbol(normalized).upper()
    return normalized
