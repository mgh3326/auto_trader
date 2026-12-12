"""Exchange price and lot increments consumed by pure planning rules."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class SpotGrid:
    tick: Decimal
    min_price: Decimal
    step: Decimal
    min_qty: Decimal
