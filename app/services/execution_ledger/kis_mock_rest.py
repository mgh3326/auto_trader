"""Complete read-only KIS mock KR order history for execution evidence."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.core.timezone import KST
from app.schemas.execution_ledger import ExecutionLedgerUpsert
from app.services.brokers.kis.client import KISClient
from app.services.execution_ledger.normalizers import (
    _kis_datetime,
    _stable_int32_hash,
    to_execution_ledger_upsert,
)


async def read_mock_kr_orders(
    *,
    start_at: datetime,
    end_at: datetime,
    max_pages: int = 100,
    symbol: str = "",
    side: str = "00",
) -> list[dict[str, Any]]:
    return await KISClient(is_mock=True).inquire_daily_order_domestic(
        start_date=start_at.astimezone(KST).strftime("%Y%m%d"),
        end_date=end_at.astimezone(KST).strftime("%Y%m%d"),
        stock_code=symbol,
        side=side,
        is_mock=True,
        max_pages=max_pages,
        require_complete=True,
    )


def broker_number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def mock_order_key(row: Mapping[str, Any]) -> tuple[str, str] | None:
    number = str(row.get("odno") or "").strip()
    day = str(row.get("ord_dt") or "").strip()
    if not number.isascii() or not number.isdigit() or not number.lstrip("0"):
        return None
    try:
        if len(day) != 8:
            return None
        datetime.strptime(day, "%Y%m%d")
    except ValueError:
        return None
    return number.lstrip("0"), day


def is_proven_zero_close(row: Mapping[str, Any]) -> bool:
    if broker_number(row.get("tot_ccld_qty")) != 0:
        return False
    ordered = broker_number(row.get("ord_qty"))
    rejected = broker_number(row.get("rjct_qty"))
    return broker_number(row.get("rmn_qty")) == 0 and (
        str(row.get("cncl_yn") or "").strip().upper() == "Y"
        or (ordered is not None and ordered > 0 and rejected == ordered)
    )


def full_mock_fills(
    rows: list[dict[str, Any]], *, run_id: UUID
) -> list[ExecutionLedgerUpsert]:
    """Book only full, original-order cumulative executions from the mock REST feed."""
    fills: dict[tuple[str, str], ExecutionLedgerUpsert] = {}
    for row in rows:
        if str(row.get("orgn_odno") or "").strip().strip("0"):
            continue
        quantity = broker_number(row.get("tot_ccld_qty"))
        ordered = broker_number(row.get("ord_qty"))
        if (
            quantity is None
            or quantity <= 0
            or quantity != ordered
            or quantity != quantity.to_integral_value()
        ):
            continue
        key = mock_order_key(row)
        symbol = str(row.get("pdno") or "").strip()
        side_code = str(row.get("sll_buy_dvsn_cd") or "").strip()
        order_time = str(row.get("ord_tmd") or "").strip()
        if (
            key is None
            or len(symbol) != 6
            or not symbol.isascii()
            or not symbol.isdigit()
            or side_code not in {"01", "02"}
            or len(order_time) != 6
            or not order_time.isascii()
            or not order_time.isdigit()
        ):
            raise ValueError("malformed full KIS mock order identity")
        number, day = key
        total = broker_number(row.get("tot_ccld_amt"))
        average = total / quantity if total else broker_number(row.get("avg_prvs"))
        if not average:
            raise ValueError("full KIS mock order has no execution price")
        fill = to_execution_ledger_upsert(
            {
                "symbol": symbol,
                "instrument_type": "equity_kr",
                "side": "sell" if side_code == "01" else "buy",
                "quantity": quantity,
                "price": average,
                "total_amount": total or quantity * average,
                "currency": "KRW",
                "order_id": number,
                "venue": "krx",
                "fill_seq": _stable_int32_hash(f"mock-rest-full:{day}:{number}"),
                "filled_at": _kis_datetime(day, order_time),
                "filled_at_basis": "broker_order_time",
            },
            broker="kis",
            account_mode="mock",
            source_run_id=run_id,
        )
        previous = fills.setdefault(key, fill)
        if previous != fill:
            raise ValueError("conflicting full KIS mock executions")
    return list(fills.values())
