"""Locked limits for the Binance spot manual pilot (hk 8926)."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Limits:
    symbols: frozenset[str]
    disabled_symbols: tuple[tuple[str, str], ...]
    order_notional_usdt: Decimal
    orders_per_kst_day: int
    held_cost_and_open_buys_usdt: Decimal
    daily_realized_loss_usdt: Decimal
    buy_end_exclusive_utc: datetime
    quote_max_age_seconds: int
    buy_ask_factor: Decimal
    sell_bid_factor: Decimal
    exit_bid_factor: Decimal
    exit_line_factor: Decimal


# These values have no settings, environment or CLI override.
LOCKED_LIMITS = Limits(
    symbols=frozenset(
        {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT"}
    ),
    disabled_symbols=(("BNBUSDT", "bnb_fee_bound_unproven"),),
    order_notional_usdt=Decimal("200"),
    orders_per_kst_day=20,
    held_cost_and_open_buys_usdt=Decimal("600"),
    daily_realized_loss_usdt=Decimal("50"),
    # End of 2027-03-31 in Asia/Seoul, represented as an exclusive bound.
    buy_end_exclusive_utc=datetime(2027, 3, 31, 15, tzinfo=UTC),
    quote_max_age_seconds=5,
    buy_ask_factor=Decimal("1.005"),
    sell_bid_factor=Decimal("0.995"),
    exit_bid_factor=Decimal("0.998"),
    exit_line_factor=Decimal("0.99"),
)


def assert_limits_locked() -> None:
    """Fail closed if the in-memory envelope differs from the decision."""
    expected = Limits(
        symbols=frozenset(
            {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT"}
        ),
        disabled_symbols=(("BNBUSDT", "bnb_fee_bound_unproven"),),
        order_notional_usdt=Decimal("200"),
        orders_per_kst_day=20,
        held_cost_and_open_buys_usdt=Decimal("600"),
        daily_realized_loss_usdt=Decimal("50"),
        buy_end_exclusive_utc=datetime(2027, 3, 31, 15, tzinfo=UTC),
        quote_max_age_seconds=5,
        buy_ask_factor=Decimal("1.005"),
        sell_bid_factor=Decimal("0.995"),
        exit_bid_factor=Decimal("0.998"),
        exit_line_factor=Decimal("0.99"),
    )
    if type(LOCKED_LIMITS) is not Limits or LOCKED_LIMITS != expected:
        raise RuntimeError("pilot_limits_changed")
