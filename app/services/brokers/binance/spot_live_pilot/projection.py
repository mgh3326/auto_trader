"""Project P7's append-only evidence into conservative pilot-only risk state."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from itertools import groupby
from typing import Any
from zoneinfo import ZoneInfo

from . import constants
from .evidence import (
    EvidenceError,
    effective_limit_price,
    validate_observation_progress,
)
from .rejections import valid_proof

_BASES = {
    "BTCUSDT": "BTC",
    "ETHUSDT": "ETH",
    "SOLUSDT": "SOL",
    "XRPUSDT": "XRP",
    "BNBUSDT": "BNB",
    "DOGEUSDT": "DOGE",
}
_SYMBOL_FOR_BASE = {base: symbol for symbol, base in _BASES.items()}
_OPEN = {"NEW", "PARTIALLY_FILLED", "PENDING_CANCEL"}
_TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
_KST = ZoneInfo("Asia/Seoul")


class ProjectionError(ValueError):
    """Journal evidence is inconsistent; no admission can use this projection."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    orders_today: int
    held_base: dict[str, Decimal]
    open_sell_base: dict[str, Decimal]
    open_buy_cost_usdt: Decimal
    held_cost_usdt: Decimal | None
    realized_pnl_today_usdt: Decimal | None
    realized_pnl_lifetime_usdt: Decimal | None
    uncertain_symbols: frozenset[str]


@dataclass(slots=True)
class _Lot:
    quantity: Fraction
    cost: Fraction
    lifetime_cost: Fraction
    unknown_cost: bool


def _amount(value: object, *, positive: bool = False) -> Fraction:
    if not isinstance(value, (str, Decimal)) or len(str(value)) > 80:
        raise ProjectionError("journal_amount_invalid")
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise ProjectionError("journal_amount_invalid") from None
    if (
        not parsed.is_finite()
        or parsed.as_tuple().exponent < -18
        or (parsed and parsed.adjusted() > 19)
        or parsed < 0
        or (positive and parsed == 0)
    ):
        raise ProjectionError("journal_amount_invalid")
    return Fraction(parsed)


def _rounded(value: Fraction, *, up: bool) -> Decimal:
    # Never understate held cost or overstate P&L when a FIFO lot divides.
    precision = max(len(str(abs(value.numerator))), len(str(value.denominator))) + 40
    with localcontext() as context:
        context.prec = precision
        return (Decimal(value.numerator) / Decimal(value.denominator)).quantize(
            Decimal("0.000000000000000001"),
            rounding=ROUND_CEILING if up else ROUND_FLOOR,
        )


def _details(event: Mapping[str, Any]) -> Mapping[str, Any]:
    details = event.get("details")
    if not isinstance(details, Mapping):
        raise ProjectionError("journal_details_invalid")
    return details


def _consume(
    lots: deque[_Lot], wanted: Fraction, *, strict: bool
) -> tuple[Fraction, Fraction, bool]:
    cost = Fraction(0)
    lifetime_cost = Fraction(0)
    unknown = False
    while wanted > 0 and lots:
        lot = lots[0]
        taken = min(wanted, lot.quantity)
        part_cost = lot.cost * taken / lot.quantity
        part_lifetime_cost = lot.lifetime_cost * taken / lot.quantity
        cost += part_cost
        lifetime_cost += part_lifetime_cost
        unknown = unknown or lot.unknown_cost
        lot.quantity -= taken
        lot.cost -= part_cost
        lot.lifetime_cost -= part_lifetime_cost
        wanted -= taken
        if lot.quantity == 0:
            lots.popleft()
    if strict and wanted > 0:
        raise ProjectionError("pilot_inventory_conflict")
    return cost, lifetime_cost, unknown


def project(events: Sequence[Mapping[str, Any]], *, now: datetime) -> Snapshot:
    """Fold verified observations and fills; no broker or database access.

    Open orders with future, unpriced fees make buy risk unknown. Unknown
    third-asset commissions never become a made-up USDT amount.
    """
    constants.assert_limits_locked()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ProjectionError("time_unknown")
    today = now.astimezone(_KST).date()
    claims: dict[str, Mapping[str, Any]] = {}
    dispatches: dict[str, Mapping[str, Any]] = {}
    outcomes: dict[str, Mapping[str, Any]] = {}
    observations: dict[str, Mapping[str, Any]] = {}
    fills: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    cancel_claims: dict[str, Mapping[str, Any]] = {}
    cancel_dispatches: dict[str, Mapping[str, Any]] = {}
    cancel_outcomes: dict[str, Mapping[str, Any]] = {}
    last_id = 0
    counted_today: set[str] = set()

    def event_date(event: Mapping[str, Any]) -> date:
        timestamp = event.get("recorded_at")
        if (
            not isinstance(timestamp, datetime)
            or timestamp.tzinfo is None
            or timestamp.utcoffset() is None
        ):
            raise ProjectionError("journal_time_unknown")
        if timestamp > now:
            raise ProjectionError("journal_time_in_future")
        return timestamp.astimezone(_KST).date()

    for event in events:
        event_id, key, kind = event.get("id"), event.get("event_key"), event.get("kind")
        if type(event_id) is not int or event_id <= last_id or not isinstance(key, str):
            raise ProjectionError("journal_order_invalid")
        last_id = event_id
        _details(event)
        if kind == "claim":
            if key in claims:
                raise ProjectionError("duplicate_claim")
            if event_date(event) == today:
                counted_today.add(key)
            claims[key] = event
        elif kind in {"dispatch", "outcome", "observation", "fill"}:
            if key not in claims:
                raise ProjectionError("claim_missing")
            if kind == "dispatch":
                if key in dispatches:
                    raise ProjectionError("duplicate_dispatch")
                if key in outcomes:
                    raise ProjectionError("dispatch_after_outcome")
                dispatches[key] = event
                if event_date(event) == today:
                    counted_today.add(key)
            elif kind == "outcome":
                if key in outcomes:
                    raise ProjectionError("duplicate_outcome")
                outcomes[key] = event
            elif kind == "observation":
                if key in observations:
                    try:
                        validate_observation_progress(
                            _details(observations[key]), _details(event)
                        )
                    except EvidenceError:
                        raise ProjectionError("order_observation_regressed") from None
                observations[key] = event
            else:
                fills[key].append(event)
        elif kind == "cancel_claim":
            target = _details(event).get("order_key")
            if key in cancel_claims or target not in claims:
                raise ProjectionError("cancel_claim_invalid")
            cancel_claims[key] = event
        elif kind in {"cancel_dispatch", "cancel_outcome"}:
            if key not in cancel_claims:
                raise ProjectionError("cancel_claim_missing")
            if kind == "cancel_dispatch" and key in cancel_outcomes:
                raise ProjectionError("cancel_dispatch_after_outcome")
            destination = (
                cancel_dispatches if kind == "cancel_dispatch" else cancel_outcomes
            )
            if key in destination:
                raise ProjectionError("cancel_event_duplicate")
            destination[key] = event
        elif kind not in {"kill_pending", "kill"}:
            raise ProjectionError("journal_kind_unknown")

    open_buys = Fraction(0)
    sell_reservations: dict[str, Fraction] = defaultdict(Fraction)
    uncertain: set[str] = set()
    holdings_cost_unknown = False
    realized_unknown = False
    lifetime_unknown = False
    ordered_fills: list[tuple[int, str, int, Mapping[str, Any]]] = []
    seen_trade_ids: set[tuple[str, int]] = set()

    for key, claim in claims.items():
        symbol, side = claim.get("symbol"), claim.get("side")
        if symbol not in _BASES or side not in {"BUY", "SELL"}:
            raise ProjectionError("claim_terms_invalid")
        try:
            effective_price = effective_limit_price(claim, dispatches.get(key))
        except EvidenceError:
            raise ProjectionError("claim_terms_invalid") from None
        price = _amount(effective_price, positive=True)
        quantity = _amount(claim.get("quantity"), positive=True)
        if price * quantity > Fraction(200):
            raise ProjectionError("claim_terms_invalid")
        outcome = _details(outcomes[key]) if key in outcomes else {}
        if key in outcomes and outcome.get("status") not in {
            "accepted",
            "uncertain",
            "not_sent",
            "rejected",
        }:
            raise ProjectionError("outcome_status_unknown")
        if outcome.get("status") in {"accepted", "uncertain"} and key not in dispatches:
            raise ProjectionError("outcome_without_dispatch")
        bound_order_id = outcome.get("order_id")
        if "order_id" in outcome and (
            outcome.get("status") != "accepted"
            or type(bound_order_id) is not int
            or bound_order_id < 0
        ):
            raise ProjectionError("outcome_order_invalid")
        if outcome.get("status") == "rejected":
            if (
                key not in dispatches
                or key in observations
                or fills[key]
                or not valid_proof(outcome, "POST")
            ):
                raise ProjectionError("rejected_conflict")
            continue
        if outcome.get("status") == "not_sent":
            if (
                key in observations
                or fills[key]
                or (key in dispatches and outcome.get("proof") != "client_pre_wire")
            ):
                raise ProjectionError("not_sent_conflict")
            continue

        observation = observations.get(key)
        if observation is None:
            if fills[key]:
                raise ProjectionError("fill_without_observation")
            uncertain.add(symbol)
            if key in dispatches:
                lifetime_unknown = True
                # An unresolved cross-midnight send may have reached Binance
                # after its durable dispatch marker; reserve one daily slot.
                counted_today.add(key)
            if side == "BUY":
                open_buys += price * quantity
                holdings_cost_unknown = True
            else:
                sell_reservations[symbol] += quantity
                realized_unknown = True
            continue

        if key not in dispatches:
            raise ProjectionError("observation_without_dispatch")
        details = _details(observation)
        # The exchange's validated order time identifies the actual trading
        # day; reconciliation of an old order must not spend a new slot.
        exchange_time = details.get("order_time_ms")
        if type(exchange_time) is not int or exchange_time <= 0:
            raise ProjectionError("order_time_unknown")
        try:
            accepted_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
                milliseconds=exchange_time
            )
        except (OverflowError, ValueError):
            raise ProjectionError("order_time_unknown") from None
        if accepted_at > now:
            raise ProjectionError("order_time_in_future")
        if accepted_at.astimezone(_KST).date() == today:
            counted_today.add(key)
        if observation.get("symbol") != symbol:
            raise ProjectionError("observation_symbol_conflict")
        status = details.get("status")
        if not isinstance(status, str) or status not in _OPEN | _TERMINAL:
            raise ProjectionError("observation_status_unknown")
        observed_qty = _amount(details.get("executed_quantity"))
        observed_quote = _amount(details.get("quote_quantity"))
        order_id = details.get("order_id")
        if (
            type(order_id) is not int
            or order_id < 0
            or (bound_order_id is not None and bound_order_id != order_id)
        ):
            raise ProjectionError("observation_order_invalid")
        if (
            observed_qty > quantity
            or (status == "FILLED" and observed_qty != quantity)
            or (status in {"NEW", "REJECTED"} and observed_qty != 0)
        ):
            raise ProjectionError("observed_quantity_conflict")
        total_qty = Fraction(0)
        total_quote = Fraction(0)
        seen_ids: set[int] = set()
        for event in fills[key]:
            fill = _details(event)
            trade_id = fill.get("trade_id")
            timestamp = fill.get("time_ms")
            if (
                not isinstance(trade_id, str)
                or not trade_id.isascii()
                or not trade_id.isdecimal()
                or type(timestamp) is not int
                or timestamp <= 0
                or event.get("symbol") != symbol
                or event.get("trade_id") != trade_id
                or fill.get("side") != side
                or type(fill.get("order_id")) is not int
                or fill.get("order_id") != order_id
                or event["id"] > observation["id"]
            ):
                raise ProjectionError("fill_identity_invalid")
            trade_number = int(trade_id)
            if trade_number in seen_ids or (symbol, trade_number) in seen_trade_ids:
                raise ProjectionError("duplicate_fill")
            seen_ids.add(trade_number)
            seen_trade_ids.add((symbol, trade_number))
            total_qty += _amount(fill.get("quantity"), positive=True)
            total_quote += _amount(fill.get("quote_quantity"), positive=True)
            ordered_fills.append((timestamp, symbol, trade_number, fill))
        if total_qty != observed_qty or total_quote != observed_quote:
            raise ProjectionError("observation_fill_mismatch")
        if status in _OPEN:
            lifetime_unknown = True
            remaining = quantity - observed_qty
            if side == "BUY":
                open_buys += price * remaining
                holdings_cost_unknown = True
            else:
                sell_reservations[symbol] += remaining
                realized_unknown = True

    for key, cancel in cancel_claims.items():
        target = _details(cancel)["order_key"]
        outcome = _details(cancel_outcomes[key]) if key in cancel_outcomes else {}
        if outcome.get("status") == "rejected":
            if key not in cancel_dispatches or not valid_proof(outcome, "DELETE"):
                raise ProjectionError("cancel_rejected_conflict")
            continue
        if outcome.get("status") == "not_sent":
            if key in cancel_dispatches and outcome.get("proof") != "client_pre_wire":
                raise ProjectionError("cancel_not_sent_conflict")
            continue
        observation = observations.get(target)
        dispatch = cancel_dispatches.get(key)
        if (
            dispatch is None
            or observation is None
            or observation["id"] <= dispatch["id"]
            or _details(observation).get("status") not in _TERMINAL
        ):
            uncertain.add(claims[target]["symbol"])

    lots: dict[str, deque[_Lot]] = {symbol: deque() for symbol in _BASES}
    realized_today = Fraction(0)
    realized_lifetime = Fraction(0)
    for timestamp, group in groupby(sorted(ordered_fills), key=lambda item: item[0]):
        try:
            fill_time = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
                milliseconds=timestamp
            )
        except (OverflowError, ValueError):
            raise ProjectionError("fill_time_invalid") from None
        if fill_time > now:
            raise ProjectionError("fill_time_in_future")
        fill_date = fill_time.astimezone(_KST).date()
        group_rows = list(group)
        fee_debits: dict[str, Fraction] = defaultdict(Fraction)
        for _, symbol, _, fill in group_rows:
            commission = _amount(fill.get("commission"))
            asset = fill.get("commission_asset")
            if (
                not isinstance(asset, str)
                or not asset.isascii()
                or not asset.isalnum()
                or asset != asset.upper()
            ):
                raise ProjectionError("commission_asset_unknown")
            if commission > 0 and asset not in {_BASES[symbol], "USDT"}:
                lifetime_unknown = True
                fee_symbol = _SYMBOL_FOR_BASE.get(asset)
                if fee_symbol is not None:
                    fee_debits[fee_symbol] += commission
                if fill_date == today:
                    realized_unknown = True
        # Same-millisecond cross-asset fees may have preceded any sell. Deduct
        # them first; any remainder also reduces buys in this same millisecond.
        remaining_fees: dict[str, Fraction] = {}
        for symbol, debit in fee_debits.items():
            available = sum((lot.quantity for lot in lots[symbol]), Fraction(0))
            _consume(lots[symbol], min(debit, available), strict=True)
            remaining_fees[symbol] = max(Fraction(0), debit - available)
        group_rows.sort(key=lambda item: (item[3]["side"] != "SELL", item[1], item[2]))
        for _, symbol, _, fill in group_rows:
            qty = _amount(fill.get("quantity"), positive=True)
            quote = _amount(fill.get("quote_quantity"), positive=True)
            commission = _amount(fill.get("commission"))
            asset = fill["commission_asset"]
            base = _BASES[symbol]
            third_asset = commission > 0 and asset not in {base, "USDT"}
            if fill["side"] == "BUY":
                received = qty - commission if asset == base else qty
                if received <= 0:
                    raise ProjectionError("net_fill_invalid")
                cost = quote + commission if asset == "USDT" else quote
                lifetime_cost = quote
                if asset == "USDT":
                    realized_lifetime -= commission
                elif asset == base and commission:
                    # Book the base-asset entry fee at the proven trade price;
                    # remove it from the remaining lot to avoid charging twice.
                    fee_value = _amount(fill.get("price"), positive=True) * commission
                    if fee_value > quote:
                        raise ProjectionError("net_fill_invalid")
                    realized_lifetime -= fee_value
                    lifetime_cost -= fee_value
                lots[symbol].append(_Lot(received, cost, lifetime_cost, third_asset))
                remaining = remaining_fees.get(symbol, Fraction(0))
                if remaining:
                    deducted = min(remaining, received)
                    _consume(lots[symbol], deducted, strict=True)
                    remaining_fees[symbol] = remaining - deducted
            else:
                delivered = qty + commission if asset == base else qty
                cost, lifetime_cost, unknown_basis = _consume(
                    lots[symbol], delivered, strict=True
                )
                proceeds = quote - commission if asset == "USDT" else quote
                if proceeds < 0:
                    raise ProjectionError("net_fill_invalid")
                if unknown_basis or third_asset:
                    lifetime_unknown = True
                else:
                    realized_lifetime += proceeds - lifetime_cost
                if fill_date == today:
                    if unknown_basis or third_asset:
                        realized_unknown = True
                    else:
                        realized_today += proceeds - cost

    held_base = {
        symbol: _rounded(sum((lot.quantity for lot in queue), Fraction(0)), up=False)
        for symbol, queue in lots.items()
    }
    cost = sum((lot.cost for queue in lots.values() for lot in queue), Fraction(0))
    if any(lot.unknown_cost for queue in lots.values() for lot in queue):
        holdings_cost_unknown = True
    return Snapshot(
        orders_today=len(counted_today),
        held_base=held_base,
        open_sell_base={
            symbol: _rounded(sell_reservations[symbol], up=True) for symbol in _BASES
        },
        open_buy_cost_usdt=_rounded(open_buys, up=True),
        held_cost_usdt=None if holdings_cost_unknown else _rounded(cost, up=True),
        realized_pnl_today_usdt=None
        if realized_unknown
        else _rounded(realized_today, up=False),
        realized_pnl_lifetime_usdt=None
        if lifetime_unknown
        else _rounded(realized_lifetime, up=False),
        uncertain_symbols=frozenset(uncertain),
    )
