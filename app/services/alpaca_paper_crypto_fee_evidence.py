"""Pure fee matching for Alpaca paper crypto orders (hk 6890).

Standard library only: the retro/v1 reader imports this module, so it must not
reach a broker, ledger or recorder module.

What Alpaca documents (read 2026-11-29):

- https://docs.alpaca.markets/docs/crypto-fees — the CFEE activity example
  (``id``, ``activity_type``, ``date``, ``net_amount``, ``description``,
  ``symbol``, ``qty``, ``price``, ``status``; **no order id**), "the crypto fee
  will be charged on the credited crypto asset/fiat (what you receive)", fees
  "calculated and posted end of day", the maker/taker tier table, and "query
  ``activity_type`` by ``CFEE`` or ``FEE``".
- https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1
  — ``FEE`` is "Fee denominated in USD"; non-trade activities carry
  ``net_amount``, ``qty``, ``currency``, ``status`` and ``activity_sub_type``.

Neither page gives an example of a USD (sell side) crypto fee record, so only
the one USD shape below is accepted; anything else stays unbooked. The time zone
of the activity ``date`` is not documented either: it is read as the fill's UTC
date, and the quantity relation refuses an amount that does not fit the order.

Attribution rule (:func:`match_crypto_fee`) — all of it must hold:

1. account: the caller reads every feed from the one identity-verified account;
2. the order has a broker order id, a ``*/USD`` pair and a buy or sell side;
3. its FILL activities are complete: every one has a timestamp, the same pair
   and side, and their quantities sum exactly to the ledger fill;
4. all of them fall on one UTC date ``D`` that the feed read covers and that is
   already over;
5. no other order can share ``D``: any other fill that may be on ``D``, may be
   this pair and may be this side counts, including one with no timestamp or no
   symbol;
6. the fee activities for this pair dated ``D`` in the side's shape (buy: base
   asset quantity; sell: USD amount) are summed, and one of them must exist;
7. the sum equals a documented tier rate times the fill quantity (buy, within
   ``BASE_FEE_SLACK`` base units) or the fill notional (sell, within
   ``USD_FEE_SLACK`` USD).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Any

DOCS_CRYPTO_FEES = "https://docs.alpaca.markets/docs/crypto-fees"
DOCS_ACTIVITIES = (
    "https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1"
)

#: Non-zero maker and taker rates of the documented tier table, in basis points.
FEE_RATE_BPS = tuple(Decimal(rate) for rate in "2 5 8 10 12 13 15 18 20 22 25".split())
#: Rounding is not documented. Observed on paper: 0.000001751 BTC charged on a
#: 0.0007 BTC buy, one 1e-9 step above 25 bps.
BASE_FEE_SLACK = Decimal("0.00000001")
USD_FEE_SLACK = Decimal("0.01")
#: A re-read of stored values multiplies the rounded average price instead of
#: summing fills; this covers that difference and nothing more.
_USD_AVERAGE_PRICE_SLACK = Decimal("0.0001")
FEE_ACTIVITY_TYPES = ("CFEE", "FEE")
#: ``FEE`` sub-types the reference documents; none of them is a crypto fee.
NON_CRYPTO_FEE_SUB_TYPES = frozenset(
    "REG TAF LCT ORF OCC NRC NRV COM CAT ICF EPI".split()
)
#: Days after the fill date during which missing or partial activities stay pending.
PENDING_FEE_DAYS = 2

# Closed reasons; each is allowed by the ledger CHECK constraint.
REASON_NO_ORDER = "broker_order_id_missing"
REASON_CURRENCY = "fee_currency_ambiguous"
REASON_FILL_SET = "fee_fill_set_incomplete"
REASON_UNATTRIBUTABLE = "fee_activity_unattributable"
REASON_PENDING = "fee_pending_eod"
REASON_MISSING = "fee_activity_missing"
REASON_UNREADABLE = "fee_activity_unreadable"
REASON_COVERAGE = "fee_activity_coverage_incomplete"
REASON_EXCEEDS = "fee_exceeds_filled_quantity"
# Only these evidence outcomes leave the default backfill retry window.
RETIRED_FEE_REASONS = frozenset(
    {
        REASON_NO_ORDER,
        REASON_CURRENCY,
        REASON_UNATTRIBUTABLE,
        REASON_MISSING,
        REASON_UNREADABLE,
        REASON_COVERAGE,
        REASON_EXCEEDS,
    }
)

_PRECISION = 80
_ZERO = Decimal("0")


@dataclass(frozen=True)
class FeeLeg:
    """The order whose fee is wanted, from the journal that owns it."""

    broker_order_id: str | None
    symbol: str
    side: str
    filled_qty: Decimal


@dataclass(frozen=True)
class FeeMatch:
    """Either a complete fee (``reason`` is None) or only a closed reason."""

    amount: Decimal | None = None
    currency: str | None = None
    net_received_qty: Decimal | None = None
    reason: str | None = None
    activity_type: str | None = None
    activity_id: str | None = None

    @property
    def booked(self) -> bool:
        return self.reason is None


def _field(row: Any, key: str) -> Any:
    if isinstance(row, dict):
        return row.get(key)
    return getattr(row, key, None)


def _activity_identity(row: Any, default_type: str) -> dict[str, str | None]:
    activity_id = _field(row, "id")
    activity_type = _field(row, "activity_type") or default_type
    return {
        "activity_type": activity_type
        if isinstance(activity_type, str)
        else default_type,
        "activity_id": activity_id if isinstance(activity_id, str) else None,
    }


def exact_decimal(value: Any) -> Decimal | None:
    """Broker or ledger text as an exact finite Decimal; never from a float."""
    if value is None or isinstance(value, bool | float):
        return None
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def pair_key(symbol: Any) -> str | None:
    """``BTC/USD`` and ``BTCUSD`` are the same pair."""
    if not isinstance(symbol, str):
        return None
    return symbol.strip().upper().replace("/", "") or None


def base_asset(symbol: Any) -> str | None:
    """Base asset of a ``*/USD`` pair; None for every other quote."""
    key = pair_key(symbol)
    if key is None or len(key) <= 3 or not key.endswith("USD"):
        return None
    return key[:-3]


def fill_date(value: Any) -> date | None:
    """UTC date of an aware fill timestamp; anything else is unknown."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(UTC).date()


def activity_date(value: Any) -> date | None:
    """The ``YYYY-MM-DD`` date of a non-trade activity; anything else is unknown."""
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _fill_side(value: Any) -> str | None:
    side = str(value or "").strip().lower()
    return {"buy": "buy", "sell": "sell", "sell_short": "sell"}.get(side)


def fee_matches_rate(fee: Decimal, basis: Decimal, slack: Decimal) -> bool:
    """True when ``fee`` is a documented tier rate of ``basis`` within ``slack``."""
    with localcontext() as context:
        context.prec = _PRECISION
        return any(
            abs(fee - basis * rate / Decimal(10000)) <= slack for rate in FEE_RATE_BPS
        )


def _fee_shape(row: Any, activity_type: str) -> tuple[str, Decimal] | None:
    """``("base", quantity)``, ``("usd", amount)`` or None for any other shape."""
    qty_raw, net_raw = _field(row, "qty"), _field(row, "net_amount")
    qty, net = exact_decimal(qty_raw), exact_decimal(net_raw)
    if (qty_raw is not None and qty is None) or (net_raw is not None and net is None):
        return None
    # Documented example: qty "-0.000195", net_amount "0" (the "Non USD" fee).
    if activity_type == "CFEE" and qty is not None and qty < 0 and not net:
        return "base", qty.copy_negate()
    currency = str(_field(row, "currency") or "").strip().upper()
    if net is not None and net < 0 and not qty and currency in {"", "USD"}:
        return "usd", net.copy_negate()
    return None


def match_crypto_fee(
    leg: FeeLeg,
    *,
    fills: Iterable[Any],
    activities: Iterable[Any],
    read_since: date,
    today: date,
) -> FeeMatch:
    """Apply the module rule to one order against the account's complete feeds.

    ``read_since`` is the oldest date the feeds were read back to: an older fill
    date is not covered, so nothing can be said about who else was on it.
    """
    if not leg.broker_order_id:
        return FeeMatch(reason=REASON_NO_ORDER)
    base = base_asset(leg.symbol)
    if base is None:
        return FeeMatch(reason=REASON_CURRENCY)
    if leg.side not in {"buy", "sell"}:
        return FeeMatch(reason=REASON_UNATTRIBUTABLE)
    key = pair_key(leg.symbol)
    fills = list(fills)

    own = [f for f in fills if str(_field(f, "order_id") or "") == leg.broker_order_id]
    if not own:
        return FeeMatch(reason=REASON_FILL_SET)
    filled, notional, dates = _ZERO, _ZERO, set()
    for fill in own:
        qty = exact_decimal(_field(fill, "qty"))
        price = exact_decimal(_field(fill, "price"))
        day = fill_date(_field(fill, "transaction_time"))
        if (
            qty is None
            or qty <= 0
            or price is None
            or price <= 0
            or day is None
            or pair_key(_field(fill, "symbol")) != key
            or _fill_side(_field(fill, "side")) != leg.side
        ):
            return FeeMatch(reason=REASON_FILL_SET, **_activity_identity(fill, "FILL"))
        with localcontext() as context:
            context.prec = _PRECISION
            filled += qty
            notional += qty * price
        dates.add(day)
    if filled != leg.filled_qty:
        return FeeMatch(reason=REASON_FILL_SET)
    if len(dates) != 1:
        return FeeMatch(reason=REASON_UNATTRIBUTABLE)
    (day,) = dates
    if day < read_since:
        return FeeMatch(reason=REASON_COVERAGE)
    if day >= today:
        # The day is still open: another order can still join it.
        return FeeMatch(reason=REASON_PENDING)

    unplaced = other = False
    for fill in fills:
        order_id = str(_field(fill, "order_id") or "")
        if order_id == leg.broker_order_id:
            continue
        f_day = fill_date(_field(fill, "transaction_time"))
        f_key = pair_key(_field(fill, "symbol"))
        f_side = _fill_side(_field(fill, "side"))
        # Only a known, different value rules a fill out of this day's legs.
        if (
            (f_day is not None and f_day != day)
            or (f_key is not None and f_key != key)
            or (f_side is not None and f_side != leg.side)
        ):
            continue
        if f_day is None or f_key is None or f_side is None or not order_id:
            unplaced = True
        else:
            other = True
    if unplaced:
        return FeeMatch(reason=REASON_FILL_SET)
    if other:
        return FeeMatch(reason=REASON_UNATTRIBUTABLE)

    wanted = "base" if leg.side == "buy" else "usd"
    total, matched, seen = _ZERO, 0, set()
    for row in activities:
        activity_type = str(_field(row, "activity_type") or "").upper()
        if activity_type not in FEE_ACTIVITY_TYPES:
            continue
        sub_type = str(_field(row, "activity_sub_type") or "").upper()
        if activity_type == "FEE" and sub_type in NON_CRYPTO_FEE_SUB_TYPES:
            continue
        a_day = activity_date(_field(row, "date"))
        a_key = pair_key(_field(row, "symbol"))
        if (a_day is not None and a_day != day) or (a_key is not None and a_key != key):
            continue
        activity_id = str(_field(row, "id") or "")
        status = str(_field(row, "status") or "").lower()
        shape = _fee_shape(row, activity_type)
        if (
            a_day is None
            or a_key is None
            or not activity_id
            or activity_id in seen
            or status != "executed"
            or shape is None
        ):
            return FeeMatch(
                reason=REASON_UNREADABLE,
                **_activity_identity(row, activity_type),
            )
        seen.add(activity_id)
        if shape[0] == wanted:
            with localcontext() as context:
                context.prec = _PRECISION
                total += shape[1]
            matched += 1
    # A lower-tier sum can be a partial posting that happens to match a valid
    # rate. Wait through the same end-of-day posting window used for missing or
    # mismatched fees before treating any observed sum as final for sizing.
    if (today - day).days <= PENDING_FEE_DAYS:
        return FeeMatch(reason=REASON_PENDING)
    if not matched:
        return FeeMatch(reason=REASON_MISSING)

    if leg.side == "buy":
        if total >= filled:
            return FeeMatch(reason=REASON_EXCEEDS)
        if not fee_matches_rate(total, filled, BASE_FEE_SLACK):
            recent = (today - day).days <= PENDING_FEE_DAYS
            return FeeMatch(reason=REASON_PENDING if recent else REASON_COVERAGE)
        with localcontext() as context:
            context.prec = _PRECISION
            net_received = filled - total
        return FeeMatch(amount=total, currency=base, net_received_qty=net_received)
    if not fee_matches_rate(total, notional, USD_FEE_SLACK):
        recent = (today - day).days <= PENDING_FEE_DAYS
        return FeeMatch(reason=REASON_PENDING if recent else REASON_COVERAGE)
    return FeeMatch(amount=total, currency="USD")


def booked_fee_is_consistent(
    *,
    symbol: str,
    side: str,
    filled_qty: Decimal | None,
    average_price: Decimal | None,
    fee_amount: Decimal | None,
    fee_currency: str | None,
    net_received_qty: Decimal | None,
) -> bool:
    """True when stored fee values still describe the stored fill.

    A booked fee is never rewritten, so a reader checks it against the fill it
    reads: a fill that changed after booking makes the fee unverified.
    """
    base = base_asset(symbol)
    if base is None or filled_qty is None or filled_qty <= 0:
        return False
    if fee_amount is None or fee_amount <= 0:
        return False
    with localcontext() as context:
        context.prec = _PRECISION
        if side == "buy":
            return (
                fee_currency == base
                and net_received_qty is not None
                and net_received_qty > 0
                and net_received_qty == filled_qty - fee_amount
                and fee_matches_rate(fee_amount, filled_qty, BASE_FEE_SLACK)
            )
        if side != "sell" or fee_currency != "USD":
            return False
        if average_price is None or average_price <= 0 or net_received_qty is not None:
            return False
        return fee_matches_rate(
            fee_amount,
            filled_qty * average_price,
            USD_FEE_SLACK + _USD_AVERAGE_PRICE_SLACK,
        )


def round_trip_net_pnl(
    *,
    buy_qty: Decimal,
    buy_price: Decimal,
    buy_net_received_qty: Decimal,
    exits: Sequence[tuple[Decimal, Decimal, Decimal]],
) -> Decimal | None:
    """USD cash result of a closed round trip with every fee booked.

    ``exits`` is ``(quantity, average price, USD fee)`` per sell. The base-asset
    buy fee is already in the quantity: only ``buy_net_received_qty`` could be
    sold, so no USD value is assigned to it. Returns None unless the exits sold
    exactly that quantity.
    """
    if not exits:
        return None
    with localcontext() as context:
        context.prec = _PRECISION
        if sum((quantity for quantity, _, _ in exits), _ZERO) != buy_net_received_qty:
            return None
        proceeds = sum(
            (quantity * price - fee for quantity, price, fee in exits), _ZERO
        )
        return proceeds - buy_qty * buy_price
