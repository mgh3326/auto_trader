"""Locked limits and conservative costs for the KIS US day-market pilot P6.

Operator decisions ``decision/2026-11-30/at-p6-us-daymarket`` (hk 7422) and
``decision/2026-12-03/at-live-pilot-caps-stage1`` (hk 8217) approved these
values. They are code constants: no CLI flag, environment variable or
argument raises them; ``assert_limits_locked`` compares them with independent
literals before any network or database access.
"""

from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Literal

DECISION_KEY = "decision/2026-11-30/at-p6-us-daymarket"
GATE = "KIS_US_DAYMARKET_PILOT_ENABLED"
SYMBOLS: tuple[str, ...] = (
    "NVDA",
    "SPLG",
    "QQQ",
    "SMH",
    "AMD",
    "AAPL",
    "MSFT",
    "TSLA",
    "META",
    "AVGO",
)
# Stage-1 caps (hk 8217, decision/2026-12-03/at-live-pilot-caps-stage1): an
# order is floor(1,500 USD / limit price) whole shares and a share may cost up
# to the 1,500 USD per-share cap, so every allowed share is buyable.
ORDER_NOTIONAL_USD = Decimal("1500")
PRICE_CAP_USD = Decimal("1500")
DAILY_ORDER_LIMIT = 20
DAILY_LOSS_LIMIT_USD = Decimal("200")
ENDS = date(2026, 12, 31)
# Hard KST bound intersected with the Toss US calendar dayMarket window.
HARD_OPEN_KST = time(10, 0)
HARD_CLOSE_KST = time(17, 30)
# Entry buys stop 30 minutes before the window closes and an unfilled entry is
# cancelled 20 minutes before it, so a filled entry always leaves time to send
# its exit. Exit sells stop 15 minutes before; unfilled exits are cancelled at
# least 5 minutes before the close so nothing rests into the day-market close.
ENTRY_MARGIN = timedelta(minutes=30)
ENTRY_CANCEL_MARGIN = timedelta(minutes=20)
NEW_ORDER_MARGIN = timedelta(minutes=15)
CANCEL_MARGIN = timedelta(minutes=5)
EXCHANGES = frozenset({"NASD", "NYSE", "AMEX"})

# Conservative cost reservation per filled leg, in USD. KIS online US
# commission 0.25 % of the leg's notional; sells add SEC/FINRA regulatory fees,
# reserved at 0.01 % with a 0.02 USD floor; each leg reserves one 0.01 USD tick
# per share.
_COMMISSION_RATE = Decimal("0.0025")
_SELL_REGULATORY_RATE = Decimal("0.0001")
_SELL_REGULATORY_FLOOR = Decimal("0.02")
_TICK = Decimal("0.01")
_CENT = Decimal("0.01")


def assert_limits_locked() -> None:
    if (
        SYMBOLS,
        ORDER_NOTIONAL_USD,
        PRICE_CAP_USD,
        DAILY_ORDER_LIMIT,
        DAILY_LOSS_LIMIT_USD,
        ENDS,
        HARD_OPEN_KST,
        HARD_CLOSE_KST,
    ) != (
        (
            "NVDA",
            "SPLG",
            "QQQ",
            "SMH",
            "AMD",
            "AAPL",
            "MSFT",
            "TSLA",
            "META",
            "AVGO",
        ),
        Decimal("1500"),
        Decimal("1500"),
        20,
        Decimal("200"),
        date(2026, 12, 31),
        time(10, 0),
        time(17, 30),
    ):
        raise RuntimeError("unexpected P6 locked limits")


def order_quantity(price: Decimal) -> int:
    """Whole shares for one pilot buy: floor(1,500 USD / limit price).

    A share inside the 1,500 USD per-share cap is always at least one share.
    """
    if not price.is_finite() or not 0 < price <= PRICE_CAP_USD:
        raise ValueError("P6 price must be positive and within the per-share cap")
    return int(ORDER_NOTIONAL_USD // price)


def _ceil_cent(value: Decimal) -> Decimal:
    return (value / _CENT).to_integral_value(rounding=ROUND_CEILING) * _CENT


@dataclass(frozen=True, slots=True)
class LegCost:
    reserved: Decimal
    broker_fee: Decimal | None

    @property
    def loss_gate_cost(self) -> Decimal:
        return max(self.reserved, self.broker_fee or Decimal(0))


def reserve_leg_cost(
    *,
    side: Literal["buy", "sell"],
    fill_price: Decimal,
    broker_fee: Decimal | None = None,
    quantity: int = 1,
) -> LegCost:
    """Reserve the cost of a filled leg of ``quantity`` shares, in USD.

    ``broker_fee`` is the whole fill's reported fee.
    """
    if side not in ("buy", "sell"):
        raise ValueError("P6 fill side must be buy or sell")
    if not fill_price.is_finite() or fill_price <= 0:
        raise ValueError("P6 fill price must be positive")
    if type(quantity) is not int or quantity < 1:
        raise ValueError("P6 quantity must be a positive whole share count")
    if broker_fee is not None and (not broker_fee.is_finite() or broker_fee < 0):
        raise ValueError("broker fee must be finite and non-negative")
    notional = fill_price * quantity
    charges = _ceil_cent(notional * _COMMISSION_RATE)
    if side == "sell":
        charges += max(
            _ceil_cent(notional * _SELL_REGULATORY_RATE), _SELL_REGULATORY_FLOOR
        )
    return LegCost(reserved=charges + _TICK * quantity, broker_fee=broker_fee)


def daily_loss_limit_reached(
    gross_realized_pnl: Decimal, filled_leg_costs: tuple[LegCost, ...]
) -> bool:
    """True once the KST day's net realized result is at or below the limit."""
    if not gross_realized_pnl.is_finite():
        raise ValueError("gross realized P&L must be finite")
    net = gross_realized_pnl - sum(
        (cost.loss_gate_cost for cost in filled_leg_costs), start=Decimal(0)
    )
    return net <= -DAILY_LOSS_LIMIT_USD


def worst_case_round_trip_loss(buy_price: Decimal, quantity: int = 1) -> Decimal:
    """Bound for admitting a buy: costs of both legs at the buy price.

    The pilot never sends its exit below its own entry fill price and sells
    only the quantity it bought, so the realized loss of a round trip is
    bounded by its two legs' costs.
    """
    buy = reserve_leg_cost(side="buy", fill_price=buy_price, quantity=quantity)
    sell = reserve_leg_cost(side="sell", fill_price=buy_price, quantity=quantity)
    return buy.loss_gate_cost + sell.loss_gate_cost
