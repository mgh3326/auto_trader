"""Collect broker-origin funding evidence only in the scoring snapshot writer."""

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from app.core.symbol import to_db_symbol
from app.schemas.open_orders import OpenOrderRow
from app.services.account_value.broker_views import read_only_view
from app.services.current_orders_service import (
    normalize_kis_order,
    normalize_toss_order,
    normalize_upbit_order,
)


def nonnegative(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def confirmed_orderable(settled: object, orderable: object) -> Decimal | None:
    """Both broker fields must be present. Cap buying power at settled cash."""
    cash, buying_power = nonnegative(settled), nonnegative(orderable)
    return (
        min(cash, buying_power)
        if cash is not None and buying_power is not None
        else None
    )


def funding_payload(
    cash: Decimal | None, orders: Iterable[OpenOrderRow] | None, market: str
) -> dict[str, Any]:
    rows: list[dict[str, str]] | None = None
    if orders is not None:
        rows = []
        seen = set()
        currency = "USD" if market == "us" else "KRW"
        for order in orders:
            if order.market != market:
                continue
            if market == "crypto" and order.currency != currency:
                continue
            quantity, price = nonnegative(order.remaining_qty), nonnegative(order.price)
            if quantity == 0:
                continue
            if (
                order.currency != currency
                or order.symbol in {"", "unknown"}
                or order.order_no in {"", "unknown"}
                or order.order_no in seen
                or order.side not in {"buy", "sell"}
                or quantity is None
                or price is None
                or price == 0
            ):
                rows = None
                break
            total = nonnegative(order.quantity)
            filled = nonnegative(order.filled_qty)
            if total is not None and filled is not None:
                if filled > total:
                    rows = None
                    break
                quantity = min(quantity, total - filled)
                if quantity == 0:
                    continue
            # If the broker proves both the original and open quantities, the
            # difference is the greatest plausible incurred quantity, including
            # for brokers that omit a partial-fill breakdown.
            incurred = max(
                filled or Decimal(0),
                total - quantity if total is not None else Decimal(0),
            )
            seen.add(order.order_no)
            rows.append(
                {
                    "symbol": to_db_symbol(order.symbol).upper(),
                    "side": order.side,
                    "remaining": str(quantity),
                    "price": str(price),
                    "filled": str(incurred),
                }
            )
    return {
        "orderable_cash": str(cash) if cash is not None else None,
        "open_orders": rows,
    }


async def kis_funding(
    account: Any, client: Any, market: Literal["kr", "us"]
) -> dict[str, Any]:
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    cash = None
    try:
        if market == "kr":
            raw = (await account.inquire_domestic_cash_balance())["raw"]
            orderable = raw.get("stck_cash_ord_psbl_amt")
            if orderable in (None, ""):
                orderable = raw.get("ord_psbl_cash")
            cash = confirmed_orderable(raw.get("dnca_tot_amt"), orderable)
        else:
            rows = await account.inquire_overseas_margin(include_field_presence=True)
            usd = [row for row in rows if row.get("crcy_cd") == "USD"]
            if len(usd) == 1:
                cash = confirmed_orderable(
                    usd[0].get("frcr_dncl_amt1"),
                    usd[0].get("foreign_orderable_cash_exact"),
                )
    except Exception:
        pass  # Unknown cash is recorded independently of the holdings/order reads.

    try:
        if market == "kr":
            order_view = read_only_view("kis_orders", DomesticOrderClient(client))
            raw_orders = await order_view.inquire_korea_orders(require_complete=True)
        else:
            order_view = read_only_view("kis_orders", OverseasOrderClient(client))
            # NASD is the account-wide US view on this KIS inquiry.
            raw_orders = await order_view.inquire_overseas_orders(require_complete=True)
        orders = [
            normalize_kis_order(row, market=market, exchange="KIS")
            for row in raw_orders
        ]
    except Exception:
        orders = None
    return funding_payload(cash, orders, market)


async def toss_funding(view: Any, market: str) -> dict[str, Any]:
    # The current Toss cash-buying-power DTO has no settled-cash evidence.
    orders = []
    cursor = None
    seen = set()
    try:
        for _ in range(50):
            page = await view.list_orders(
                status="OPEN", cursor=cursor, limit=100, require_order_rows=True
            )
            orders.extend(normalize_toss_order(row) for row in page.orders)
            if not page.has_next and not page.next_cursor:
                return funding_payload(None, orders, market)
            cursor = page.next_cursor
            if not page.has_next or not cursor or cursor in seen:
                break
            seen.add(cursor)
    except Exception:
        pass
    return funding_payload(None, None, market)


async def upbit_funding(cash: Decimal | None) -> dict[str, Any]:
    from app.services.brokers.upbit import orders as order_client

    view = read_only_view("upbit_orders", order_client)
    try:
        orders = [
            normalize_upbit_order(row) for row in await view.fetch_all_open_orders()
        ]
    except Exception:
        orders = None
    return funding_payload(cash, orders, "crypto")
