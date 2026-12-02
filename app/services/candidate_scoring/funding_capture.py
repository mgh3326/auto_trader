"""Collect broker-origin funding evidence only in the scoring snapshot writer."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from app.core.symbol import KR_SHORT_CODE, to_db_symbol, to_upbit_symbol
from app.schemas.open_orders import OpenOrderRow
from app.services.account_value.broker_views import read_only_view
from app.services.current_orders_service import (
    normalize_kis_order,
    normalize_toss_order,
    normalize_upbit_order,
)

# Bound each supporting read, including pagination and token refresh.
READ_TIMEOUT_SECONDS = 20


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
    cash: Decimal | None,
    before: list[OpenOrderRow] | None,
    after: list[OpenOrderRow] | None,
    market: str,
    *,
    positions_match: bool,
) -> dict[str, Any]:
    """Changes to the surrounding order or position reads invalidate funding."""
    if (
        not positions_match
        or before is None
        or after is None
        or _order_state(before) != _order_state(after)
    ):
        return {"orderable_cash": None, "open_orders": None}
    rows = _funding_rows(after, market)
    return {
        "orderable_cash": str(cash) if cash is not None and rows is not None else None,
        "open_orders": rows,
    }


def _funding_fields(order: OpenOrderRow) -> tuple:
    return (
        order.market,
        (
            to_upbit_symbol(order.symbol)
            if order.market == "crypto"
            else to_db_symbol(order.symbol).upper()
        ),
        order.side,
        order.price,
        order.quantity,
        order.remaining_qty,
        order.filled_qty,
        order.currency,
    )


def _order_state(orders: list[OpenOrderRow]) -> list[tuple]:
    return [
        (order.order_no, _funding_fields(order))
        for order in sorted(orders, key=lambda order: order.order_no)
    ]


def balance_state(
    rows: Iterable[tuple[str, Sequence[object]]],
) -> dict[str, tuple[Decimal, ...]] | None:
    values = {}
    for symbol, quantities in rows:
        parsed = tuple(nonnegative(quantity) for quantity in quantities)
        if (
            not symbol
            or symbol in values
            or any(quantity is None for quantity in parsed)
        ):
            return None
        values[symbol] = tuple(quantity for quantity in parsed if quantity is not None)
    return values


async def positions_unchanged[T](
    first: T,
    read: Callable[[], Awaitable[T]],
    project: Callable[[T], dict[str, tuple[Decimal, ...]] | None],
) -> bool:
    try:
        before = project(first)
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            return before is not None and project(await read()) == before
    except Exception:
        return False


def kis_positions(evidence: dict, market: str) -> dict[str, tuple[Decimal, ...]] | None:
    if evidence.get("complete") is not True or not isinstance(
        evidence.get("rows"), list
    ):
        return None
    symbol, quantity = (
        ("ovrs_pdno", "ovrs_cblc_qty") if market == "us" else ("pdno", "hldg_qty")
    )
    return balance_state(
        (str(row.get(symbol) or ""), (row.get(quantity),)) for row in evidence["rows"]
    )


def toss_positions(evidence: Any, market: str) -> dict[str, tuple[Decimal, ...]] | None:
    return balance_state(
        (row.symbol, (row.quantity,))
        for row in evidence.items
        if row.market_country.lower() == market
    )


def upbit_positions(rows: list[dict]) -> dict[str, tuple[Decimal, ...]] | None:
    if not isinstance(rows, list):
        return None
    return balance_state(
        (str(row.get("currency") or ""), (row.get("balance"), row.get("locked")))
        for row in rows
    )


def _funding_rows(
    orders: list[OpenOrderRow], market: str
) -> list[dict[str, str]] | None:
    rows = []
    seen = set()
    currency = "USD" if market == "us" else "KRW"
    for order in orders:
        if order.market != market:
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
            return None
        total = nonnegative(order.quantity)
        filled = nonnegative(order.filled_qty)
        if total is not None and filled is not None:
            if filled > total:
                return None
            quantity = min(quantity, total - filled)
            if quantity == 0:
                continue
        # If the broker proves both the original and open quantities, the
        # difference is the greatest plausible incurred quantity, including
        # for brokers that omit a partial-fill breakdown.
        if market == "crypto":
            # Upbit's original less remaining volume can include SMP reductions.
            # Without an explicit execution amount, a nonzero difference is unknown.
            if filled is None and total != quantity:
                return None
            incurred = filled if filled is not None else Decimal(0)
        else:
            incurred = max(
                filled or Decimal(0),
                total - quantity if total is not None else Decimal(0),
            )
        seen.add(order.order_no)
        rows.append(
            {
                "symbol": (
                    to_upbit_symbol(order.symbol)
                    if market == "crypto"
                    else to_db_symbol(order.symbol).upper()
                ),
                "side": order.side,
                "remaining": str(quantity),
                "price": str(price),
                "filled": str(incurred),
            }
        )
    return rows


async def kis_cash(
    account: Any, market: Literal["kr", "us"], holdings: Sequence[dict[str, Any]]
) -> Decimal | None:
    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            if market == "kr":
                for row in holdings:
                    symbol = row.get("pdno")
                    quantity, price = (
                        nonnegative(row.get("hldg_qty")),
                        nonnegative(row.get("prpr")),
                    )
                    if (
                        isinstance(symbol, str)
                        and KR_SHORT_CODE.fullmatch(symbol)
                        and quantity
                        and price
                    ):
                        balance = await account.inquire_domestic_cash_balance()
                        orderable = await account.inquire_domestic_orderable_cash(
                            symbol, format(price, "f")
                        )
                        return confirmed_orderable(
                            balance["raw"].get("dnca_tot_amt"), orderable
                        )
            else:
                rows = await account.inquire_overseas_margin(
                    include_field_presence=True
                )
                usd = [row for row in rows if row.get("crcy_cd") == "USD"]
                us_rows = [
                    row
                    for row in usd
                    if str(row.get("natn_name") or "").strip().upper()
                    in {"미국", "US", "USA"}
                ]
                selected = us_rows or usd
                if len(selected) == 1:
                    return confirmed_orderable(
                        selected[0].get("frcr_dncl_amt1"),
                        selected[0].get("foreign_orderable_cash_exact"),
                    )
    except Exception:
        pass  # Cash stays unknown when the broker read fails.
    return None


async def kis_orders(
    client: Any, market: Literal["kr", "us"]
) -> list[OpenOrderRow] | None:
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            if market == "kr":
                order_view = read_only_view("kis_orders", DomesticOrderClient(client))
                raw_orders = await order_view.inquire_korea_orders(
                    require_complete=True
                )
            else:
                order_view = read_only_view("kis_orders", OverseasOrderClient(client))
                # NASD is the account-wide US view on this KIS inquiry.
                raw_orders = await order_view.inquire_overseas_orders(
                    require_complete=True
                )

        fields = (
            ("ord_gno_brno", "odno")
            if market == "kr"
            else ("ord_dt", "ord_gno_brno", "odno")
        )
        orders: dict[str, OpenOrderRow] = {}
        for row in raw_orders:
            parts = [row.get(key) for key in fields]
            if any(
                not isinstance(part, str)
                or part.strip() in {"", "unknown"}
                or "/" in part
                for part in parts
            ):
                return None
            identity = "/".join(part.strip() for part in parts)
            order = normalize_kis_order(row, market=market, exchange="KIS")
            order = order.model_copy(update={"order_no": identity})
            if market == "kr":
                # These are the remaining and filled fields of TTTC8036R.
                remaining = nonnegative(row.get("psbl_qty"))
                filled = nonnegative(row.get("tot_ccld_qty"))
                if remaining is None or filled is None:
                    return None
                order = order.model_copy(
                    update={"remaining_qty": remaining, "filled_qty": filled}
                )
            previous = orders.get(identity)
            if previous is not None and _funding_fields(previous) != _funding_fields(
                order
            ):
                return None
            orders.setdefault(identity, order)
        return list(orders.values())
    except Exception:
        return None


async def toss_orders(view: Any) -> list[OpenOrderRow] | None:
    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            orders = []
            cursor = None
            seen = set()
            for _ in range(50):
                page = await view.list_orders(
                    status="OPEN", cursor=cursor, limit=100, require_order_rows=True
                )
                for row in page.orders:
                    order = normalize_toss_order(row)
                    if order.currency == "KRW" and KR_SHORT_CODE.fullmatch(
                        order.symbol
                    ):
                        market = "kr"
                    elif order.currency == "USD":
                        market = "us"
                    else:
                        return None
                    orders.append(order.model_copy(update={"market": market}))
                if not page.has_next and not page.next_cursor:
                    return orders
                cursor = page.next_cursor
                if not page.has_next or not cursor or cursor in seen:
                    break
                seen.add(cursor)
    except Exception:
        pass
    return None


async def upbit_orders() -> list[OpenOrderRow] | None:
    from app.services.brokers.upbit import orders as order_client

    view = read_only_view("upbit_orders", order_client)
    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            return [
                normalize_upbit_order(row) for row in await view.fetch_all_open_orders()
            ]
    except Exception:
        return None
