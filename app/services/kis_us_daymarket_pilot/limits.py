"""Locked limits and conservative costs for the KIS US day-market pilot P6.

Operator decision ``decision/2026-11-30/at-p6-us-daymarket`` (hk 7422) approved
these values. They are code constants: no CLI flag, environment variable or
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
QUANTITY = 1
PRICE_CAP_USD = Decimal("1000")
DAILY_ORDER_LIMIT = 10
DAILY_LOSS_LIMIT_USD = Decimal("100")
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

# Conservative cost reservation per filled 1-share leg, in USD. KIS online US
# commission 0.25 % per leg; sells add SEC/FINRA regulatory fees, reserved at
# 0.01 % with a 0.02 USD floor; each leg reserves one 0.01 USD tick.
_COMMISSION_RATE = Decimal("0.0025")
_SELL_REGULATORY_RATE = Decimal("0.0001")
_SELL_REGULATORY_FLOOR = Decimal("0.02")
_TICK = Decimal("0.01")
_CENT = Decimal("0.01")


def assert_limits_locked() -> None:
    if (
        SYMBOLS,
        QUANTITY,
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
        1,
        Decimal("1000"),
        10,
        Decimal("100"),
        date(2026, 12, 31),
        time(10, 0),
        time(17, 30),
    ):
        raise RuntimeError("unexpected P6 locked limits")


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
) -> LegCost:
    """Reserve the cost of exactly one filled share, in USD."""
    if side not in ("buy", "sell"):
        raise ValueError("P6 fill side must be buy or sell")
    if not fill_price.is_finite() or fill_price <= 0:
        raise ValueError("P6 fill price must be positive")
    if broker_fee is not None and (not broker_fee.is_finite() or broker_fee < 0):
        raise ValueError("broker fee must be finite and non-negative")
    charges = _ceil_cent(fill_price * _COMMISSION_RATE)
    if side == "sell":
        charges += max(
            _ceil_cent(fill_price * _SELL_REGULATORY_RATE), _SELL_REGULATORY_FLOOR
        )
    return LegCost(reserved=charges + _TICK, broker_fee=broker_fee)


def daily_loss_limit_reached(
    gross_realized_pnl: Decimal, filled_leg_costs: tuple[LegCost, ...]
) -> bool:
    """True once the KST day's net realized result is at or below -100 USD."""
    if not gross_realized_pnl.is_finite():
        raise ValueError("gross realized P&L must be finite")
    net = gross_realized_pnl - sum(
        (cost.loss_gate_cost for cost in filled_leg_costs), start=Decimal(0)
    )
    return net <= -DAILY_LOSS_LIMIT_USD


def worst_case_round_trip_loss(buy_price: Decimal) -> Decimal:
    """Bound for admitting a buy: costs of both legs at the buy price.

    The pilot enters only when the account holds none of the symbol and never
    sends its exit below the pilot's entry fill price, so the realized loss of
    a round trip is bounded by its two legs' costs.
    """
    buy = reserve_leg_cost(side="buy", fill_price=buy_price)
    sell = reserve_leg_cost(side="sell", fill_price=buy_price)
    return buy.loss_gate_cost + sell.loss_gate_cost
