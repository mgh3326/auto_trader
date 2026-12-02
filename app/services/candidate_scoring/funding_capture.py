"""Collect broker-origin funding evidence only in the scoring snapshot writer."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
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

# Bound complete scoring reads, including page waits, rate limits and token work.
READ_TIMEOUT_SECONDS = 30
KIS_CASH_TOKEN_REFRESHES = 1


async def bounded_read[T](request: Awaitable[T]) -> T:
    async with asyncio.timeout(READ_TIMEOUT_SECONDS):
        return await request


@dataclass(frozen=True, slots=True)
class FundingOrder:
    row: OpenOrderRow
    numbering_branch: str = ""
    broker_order_date: str = ""

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.row.order_no, self.numbering_branch, self.broker_order_date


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
    before: list[FundingOrder] | None,
    after: list[FundingOrder] | None,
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


def _order_state(orders: list[FundingOrder]) -> list[tuple]:
    return [
        (order.identity, _funding_fields(order.row))
        for order in sorted(orders, key=lambda order: order.identity)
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
        return before is not None and project(await bounded_read(read())) == before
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
    orders: list[FundingOrder], market: str
) -> list[dict[str, str]] | None:
    rows = []
    seen = set()
    currency = "USD" if market == "us" else "KRW"
    for item in orders:
        order = item.row
        if order.market != market:
            continue
        quantity, price = nonnegative(order.remaining_qty), nonnegative(order.price)
        if quantity == 0:
            continue
        if (
            order.currency != currency
            or order.symbol in {"", "unknown"}
            or order.order_no in {"", "unknown"}
            or item.identity in seen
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
        seen.add(item.identity)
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
                    balance = await bounded_read(
                        account.inquire_domestic_cash_balance(
                            max_token_refreshes=KIS_CASH_TOKEN_REFRESHES
                        )
                    )
                    raw = balance["raw"]
                    orderable = await bounded_read(
                        account.inquire_domestic_orderable_cash(
                            symbol, format(price, "f")
                        )
                    )
                    return confirmed_orderable(raw.get("dnca_tot_amt"), orderable)
        else:
            rows = await bounded_read(
                account.inquire_overseas_margin(
                    include_field_presence=True,
                    max_token_refreshes=KIS_CASH_TOKEN_REFRESHES,
                )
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
) -> list[FundingOrder] | None:
    from app.services.brokers.kis.domestic_orders import DomesticOrderClient
    from app.services.brokers.kis.overseas_orders import OverseasOrderClient

    try:
        if market == "kr":
            order_view = read_only_view("kis_orders", DomesticOrderClient(client))
            raw_orders = await bounded_read(
                order_view.inquire_korea_orders(require_complete=True)
            )
        else:
            order_view = read_only_view("kis_orders", OverseasOrderClient(client))
            # NASD is the account-wide US view on this KIS inquiry.
            raw_orders = await bounded_read(
                order_view.inquire_overseas_orders(require_complete=True)
            )
        orders: dict[tuple[str, str, str], FundingOrder] = {}
        dated: dict[tuple[str, str], bool] = {}
        for row in raw_orders:
            order = normalize_kis_order(row, market=market, exchange="KIS")
            if market == "kr":
                # These are the remaining and filled fields of TTTC8036R.
                remaining = nonnegative(row.get("psbl_qty"))
                filled = nonnegative(row.get("tot_ccld_qty"))
                if remaining is None or filled is None:
                    return None
                order = order.model_copy(
                    update={"remaining_qty": remaining, "filled_qty": filled}
                )
            branch = row.get("ord_gno_brno")
            if not isinstance(branch, str) or not branch.strip():
                return None
            order_date = row.get("ord_dt") or ""
            if not isinstance(order_date, str):
                return None
            item = FundingOrder(order, branch.strip(), order_date.strip())
            # A dated and an undated row for the same branch/order could
            # describe the same order. That listing cannot prove uniqueness.
            has_date = bool(item.broker_order_date)
            if dated.setdefault(item.identity[:2], has_date) != has_date:
                return None
            previous = orders.get(item.identity)
            if previous is not None and _funding_fields(
                previous.row
            ) != _funding_fields(order):
                return None
            orders.setdefault(item.identity, item)
        return list(orders.values())
    except Exception:
        return None


async def toss_orders(view: Any) -> list[FundingOrder] | None:
    try:
        return await bounded_read(_toss_order_pages(view))
    except Exception:
        return None


async def _toss_order_pages(view: Any) -> list[FundingOrder] | None:
    orders = []
    cursor = None
    seen = set()
    for _ in range(50):
        page = await view.list_orders(
            status="OPEN", cursor=cursor, limit=100, require_order_rows=True
        )
        for row in page.orders:
            order = normalize_toss_order(row)
            if order.currency == "KRW" and KR_SHORT_CODE.fullmatch(order.symbol):
                market = "kr"
            elif order.currency == "USD":
                market = "us"
            else:
                return None
            orders.append(FundingOrder(order.model_copy(update={"market": market})))
        if not page.has_next and not page.next_cursor:
            return orders
        cursor = page.next_cursor
        if not page.has_next or not cursor or cursor in seen:
            break
        seen.add(cursor)
    return None


async def upbit_orders() -> list[FundingOrder] | None:
    from app.services.brokers.upbit import orders as order_client

    view = read_only_view("upbit_orders", order_client)
    try:
        return [
            FundingOrder(normalize_upbit_order(row))
            for row in await bounded_read(view.fetch_all_open_orders())
        ]
    except Exception:
        return None
