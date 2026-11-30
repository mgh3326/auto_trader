"""Shared loss limit and pilot-specific position value caps (hk 7441)."""

from decimal import Decimal
from typing import Literal

GLOBAL_LOSS_LIMIT_KRW = Decimal("1000000")


def open_position_value_cap(pilot: Literal["p2", "p4", "p5", "p6"]) -> Decimal:
    """Read the value cap from the pilot's locked order limits."""
    match pilot:
        case "p2":
            from app.services.kis_live_p2_limits import P2_PRICE_CAP

            return Decimal(P2_PRICE_CAP)
        case "p4":
            from app.services.brokers.binance.usdm_live_pilot.config import FILL_HALT

            return FILL_HALT
        case "p5":
            from app.services.brokers.bithumb.pilot_policy import MAX_NOTIONAL_KRW

            return MAX_NOTIONAL_KRW
        case "p6":
            from app.services.kis_us_daymarket_pilot.limits import (
                PRICE_CAP_USD,
                QUANTITY,
            )

            return PRICE_CAP_USD * QUANTITY
