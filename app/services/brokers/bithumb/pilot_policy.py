"""Locked limits for Bithumb P5 (decision/2026-11-29/at-bithumb-pilot)."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
LAST_PILOT_DAY = date(2026, 12, 31)
MAX_NOTIONAL_KRW = Decimal("10000")
MAX_DAILY_ORDERS = 20
MAX_DAILY_LOSS_KRW = Decimal("10000")
PROBE_BID_MULTIPLIER = Decimal("0.95")
CORE_MARKETS = frozenset({"KRW-BTC", "KRW-ETH", "KRW-XRP"})


class PilotRejected(ValueError):
    """A pilot safety condition refused an operation."""


def verify_locked_limits() -> None:
    if (
        MAX_NOTIONAL_KRW != Decimal("10000")
        or MAX_DAILY_ORDERS != 20
        or MAX_DAILY_LOSS_KRW != Decimal("10000")
        or PROBE_BID_MULTIPLIER != Decimal("0.95")
    ):
        raise PilotRejected("pilot_limit_configuration_invalid")


def authorize(enabled: str, confirm: bool, now: datetime) -> None:
    verify_locked_limits()
    if enabled != "true" or confirm is not True:
        raise PilotRejected("live_confirmation_required")
    if now.tzinfo is None or now.astimezone(KST).date() > LAST_PILOT_DAY:
        raise PilotRejected("pilot_expired")


def decimal_amount(value: object) -> Decimal:
    if not isinstance(value, (str, Decimal)) or len(str(value)) > 48:
        raise PilotRejected("invalid_decimal")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise PilotRejected("invalid_decimal") from None
    if (
        not number.is_finite()
        or number < 0
        or not -18 <= number.as_tuple().exponent <= 18
    ):
        raise PilotRejected("invalid_decimal")
    return number


@dataclass(frozen=True, slots=True)
class OrderIntent:
    market: str
    side: str
    price: Decimal
    quantity: Decimal
    post_only: bool
    probe: bool

    def validate(self) -> Decimal:
        currency = self.market.removeprefix("KRW-")
        if (
            self.market == currency
            or not currency.isascii()
            or not currency.isalnum()
            or currency != currency.upper()
            or self.side not in {"bid", "ask"}
        ):
            raise PilotRejected("invalid_market_or_side")
        if self.probe and (self.side != "bid" or not self.post_only):
            raise PilotRejected("probe_requires_post_only_bid")
        price = decimal_amount(self.price)
        quantity = decimal_amount(self.quantity)
        with localcontext() as context:
            context.prec = 100
            notional = price * quantity
        if not 0 < notional <= MAX_NOTIONAL_KRW:
            raise PilotRejected("notional_limit")
        return notional

    def check_best_bid(self, best_bid: Decimal) -> None:
        with localcontext() as context:
            context.prec = 100
            if (
                self.probe
                and self.price > decimal_amount(best_bid) * PROBE_BID_MULTIPLIER
            ):
                raise PilotRejected("probe_price_too_high")
