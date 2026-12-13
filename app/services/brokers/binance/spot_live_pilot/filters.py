"""Fail-closed validation of Binance spot LIMIT price and lot filters."""

from collections.abc import Mapping
from decimal import ROUND_CEILING, Decimal, localcontext

from . import constants
from .evidence import EvidenceError, _decimal


class FilterError(ValueError):
    """Exchange filter evidence is missing or the order is off the grid."""


def _read(row: Mapping[str, object], name: str, *, positive: bool = False) -> Decimal:
    try:
        return _decimal(row.get(name), positive=positive)
    except EvidenceError:
        raise FilterError("exchange_filter_invalid") from None


def _filters(response: object, symbol: str) -> dict[str, Mapping[str, object]]:
    constants.assert_limits_locked()
    if symbol not in constants.LOCKED_LIMITS.symbols or not isinstance(
        response, Mapping
    ):
        raise FilterError("exchange_info_invalid")
    rows = response.get("symbols")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], Mapping):
        raise FilterError("exchange_info_invalid")
    row = rows[0]
    if (
        row.get("symbol") != symbol
        or row.get("quoteAsset") != "USDT"
        or row.get("status") != "TRADING"
        or row.get("isSpotTradingAllowed") is not True
        or not isinstance(row.get("orderTypes"), list)
        or "LIMIT" not in row["orderTypes"]
    ):
        raise FilterError("symbol_not_tradable")
    entries = row.get("filters")
    if not isinstance(entries, list) or any(
        not isinstance(item, Mapping) for item in entries
    ):
        raise FilterError("exchange_filter_invalid")
    by_kind: dict[str, Mapping[str, object]] = {}
    for item in entries:
        kind = item.get("filterType")
        if not isinstance(kind, str) or kind in by_kind:
            raise FilterError("exchange_filter_invalid")
        by_kind[kind] = item
    if (
        "PRICE_FILTER" not in by_kind
        or "LOT_SIZE" not in by_kind
        or not ({"NOTIONAL", "MIN_NOTIONAL"} & by_kind.keys())
    ):
        raise FilterError("exchange_filter_missing")
    return by_kind


def ceil_to_price_tick(response: object, symbol: str, floor: Decimal) -> Decimal:
    """Round the operator-authorized fillwire floor up to the exchange tick."""
    filters = _filters(response, symbol)
    tick = _read(filters["PRICE_FILTER"], "tickSize", positive=True)
    if type(floor) is not Decimal or not floor.is_finite() or floor <= 0:
        raise FilterError("order_terms_invalid")
    with localcontext() as context:
        context.prec = 100
        return (floor / tick).to_integral_value(rounding=ROUND_CEILING) * tick


def validate_filters(
    response: object, symbol: str, price: Decimal, quantity: Decimal
) -> None:
    """Check exact values; manual board prices and all quantities are unchanged."""
    by_kind = _filters(response, symbol)
    if (
        type(price) is not Decimal
        or type(quantity) is not Decimal
        or not price.is_finite()
        or not quantity.is_finite()
        or price <= 0
        or quantity <= 0
    ):
        raise FilterError("order_terms_invalid")
    price_filter = by_kind["PRICE_FILTER"]
    lot_filter = by_kind["LOT_SIZE"]
    min_price = _read(price_filter, "minPrice")
    max_price = _read(price_filter, "maxPrice")
    tick = _read(price_filter, "tickSize", positive=True)
    min_qty = _read(lot_filter, "minQty", positive=True)
    max_qty = _read(lot_filter, "maxQty", positive=True)
    step = _read(lot_filter, "stepSize", positive=True)
    with localcontext() as context:
        context.prec = 100
        if (
            (min_price and price < min_price)
            or (max_price and price > max_price)
            or price % tick
        ):
            raise FilterError("price_off_exchange_grid")
        if quantity < min_qty or quantity > max_qty or quantity % step:
            raise FilterError("quantity_off_exchange_grid")
        notional = price * quantity
        if notional > constants.LOCKED_LIMITS.order_notional_usdt:
            raise FilterError("order_notional_limit")
        for kind in ("MIN_NOTIONAL", "NOTIONAL"):
            if kind not in by_kind:
                continue
            current = by_kind[kind]
            minimum = _read(current, "minNotional")
            if minimum and notional < minimum:
                raise FilterError("below_exchange_notional")
            if kind == "NOTIONAL":
                maximum = _read(current, "maxNotional")
                if maximum and notional > maximum:
                    raise FilterError("above_exchange_notional")
