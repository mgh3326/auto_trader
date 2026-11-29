"""Conservative costs for the KIS live NXT P2 pilot."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from app.mcp_server.tick_size import get_tick_size_kr

_COMMISSION = Decimal("0.00015")
_SELL_TAX_AND_FEES = Decimal("0.0020")


@dataclass(frozen=True, slots=True)
class FillCost:
    reserved: Decimal
    broker_fee: Decimal | None
    broker_tax: Decimal | None

    @property
    def cost_basis(self) -> Literal["reserved_upper_bound", "broker_reported"]:
        if self.broker_fee is None or self.broker_tax is None:
            return "reserved_upper_bound"
        return "broker_reported"

    @property
    def loss_gate_cost(self) -> Decimal:
        known_cost = (self.broker_fee or Decimal(0)) + (self.broker_tax or Decimal(0))
        return max(self.reserved, known_cost)


def reserve_fill_cost(
    *,
    side: Literal["buy", "sell"],
    fill_price: int,
    broker_fee: Decimal | None = None,
    broker_tax: Decimal | None = None,
) -> FillCost:
    """Reserve costs for exactly one filled NXT share, in KRW."""
    if side not in ("buy", "sell"):
        raise ValueError("P2 fill side must be buy or sell")
    if type(fill_price) is not int or fill_price <= 0:
        raise ValueError("P2 expects a positive whole-won fill price")
    for cost in (broker_fee, broker_tax):
        if cost is not None and (not cost.is_finite() or cost < 0):
            raise ValueError("broker-reported costs must be finite and non-negative")
    rate = _COMMISSION + _SELL_TAX_AND_FEES if side == "sell" else _COMMISSION
    charges = (fill_price * rate).to_integral_value(rounding=ROUND_CEILING)
    return FillCost(
        reserved=charges + get_tick_size_kr(fill_price),
        broker_fee=broker_fee,
        broker_tax=broker_tax,
    )


DAILY_LOSS_LIMIT_KRW = Decimal("100000")


def daily_loss_limit_reached(
    gross_realized_pnl: Decimal, filled_leg_costs: tuple[FillCost, ...]
) -> bool:
    """Apply the KST day's filled-leg costs to its gross realized P&L."""
    if not gross_realized_pnl.is_finite():
        raise ValueError("gross realized P&L must be finite")
    net_pnl = gross_realized_pnl - sum(
        (cost.loss_gate_cost for cost in filled_leg_costs), start=Decimal(0)
    )
    return net_pnl <= -DAILY_LOSS_LIMIT_KRW
