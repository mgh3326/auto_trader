"""Pure mapping from strict Toss trend records to insert-only table rows (hk 7288).

Provider values arrive as exact ``Decimal`` (the DTO rejects floats). A field the
provider sends as ``null`` is stored as NULL with reason ``provider_null``; a field
absent from the record is NULL with reason ``not_provided``. Nothing is ever 0-filled.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

SOURCE = "toss_openapi"
SERIES_MARGIN_LOAN = "margin_loan"
SERIES_STOCK_LOAN = "stock_loan"
REASON_PROVIDER_NULL = "provider_null"
REASON_NOT_PROVIDED = "not_provided"
_MISSING: Any = object()


@dataclass
class SymbolRows:
    """Rows one symbol contributes, keyed by the target table name."""

    short_selling: list[dict[str, Any]] = field(default_factory=list)
    securities_lending: list[dict[str, Any]] = field(default_factory=list)
    credit_trades: list[dict[str, Any]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "kr_short_selling_daily": len(self.short_selling),
            "kr_securities_lending_daily": len(self.securities_lending),
            "kr_credit_trades_daily": len(self.credit_trades),
        }


def _value(
    record: Mapping[str, Any], key: str, column: str, reasons: dict[str, str]
) -> Any:
    raw = record.get(key, _MISSING)
    if raw is _MISSING:
        reasons[column] = REASON_NOT_PROVIDED
        return None
    if raw is None:
        reasons[column] = REASON_PROVIDER_NULL
        return None
    return raw


def _common(
    record: Mapping[str, Any], symbol: str, received_at: datetime
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "trade_date": record["date"],
        "provider_updated_at": record["updated_at"],
        "source": SOURCE,
        "first_received_at": received_at,
    }


def short_selling_row(
    record: Mapping[str, Any], *, symbol: str, received_at: datetime
) -> dict[str, Any]:
    reasons: dict[str, str] = {}
    row = _common(record, symbol, received_at)
    row["short_selling_volume"] = record["shortSellingVolume"]
    row["short_selling_amount"] = record["shortSellingAmount"]
    row["short_selling_volume_rate"] = _value(
        record, "shortSellingVolumeRate", "short_selling_volume_rate", reasons
    )
    row["short_selling_amount_rate"] = _value(
        record, "shortSellingAmountRate", "short_selling_amount_rate", reasons
    )
    row["null_reasons"] = reasons
    return row


def securities_lending_row(
    record: Mapping[str, Any], *, symbol: str, received_at: datetime
) -> dict[str, Any]:
    row = _common(record, symbol, received_at)
    row["execution_quantity"] = record["executionQuantity"]
    row["repayment_quantity"] = record["repaymentQuantity"]
    row["balance_quantity"] = record["balanceQuantity"]
    row["balance_amount"] = record["balanceAmount"]
    return row


_CREDIT_FIELDS: tuple[tuple[str, str], ...] = (
    ("newQuantity", "new_quantity"),
    ("returnQuantity", "return_quantity"),
    ("balanceQuantity", "balance_quantity"),
    ("balanceRate", "balance_rate"),
    ("tradingRate", "trading_rate"),
)


def credit_trade_rows(
    record: Mapping[str, Any], *, symbol: str, received_at: datetime
) -> list[dict[str, Any]]:
    """One row per credit series for the date; a null series keeps a row with NULLs."""
    rows: list[dict[str, Any]] = []
    for series, key in (
        (SERIES_MARGIN_LOAN, "marginLoan"),
        (SERIES_STOCK_LOAN, "stockLoan"),
    ):
        reasons: dict[str, str] = {}
        row = _common(record, symbol, received_at)
        row["series"] = series
        nested = record.get(key, _MISSING)
        if nested is _MISSING:
            reasons["series"] = REASON_NOT_PROVIDED
            nested = None
        elif nested is None:
            reasons["series"] = REASON_PROVIDER_NULL
        for provider_name, column in _CREDIT_FIELDS:
            row[column] = (
                None
                if nested is None
                else _value(nested, provider_name, column, reasons)
            )
        row["null_reasons"] = reasons
        rows.append(row)
    return rows


def build_symbol_rows(
    *,
    symbol: str,
    short_selling: Sequence[Mapping[str, Any]],
    securities_lending: Sequence[Mapping[str, Any]],
    credit_trades: Sequence[Mapping[str, Any]],
    received_at: Mapping[str, datetime],
) -> SymbolRows:
    """Map each endpoint's records; ``received_at`` is keyed by endpoint name."""
    out = SymbolRows()
    for record in short_selling:
        out.short_selling.append(
            short_selling_row(
                record, symbol=symbol, received_at=received_at["short_selling"]
            )
        )
    for record in securities_lending:
        out.securities_lending.append(
            securities_lending_row(
                record, symbol=symbol, received_at=received_at["securities_lending"]
            )
        )
    for record in credit_trades:
        out.credit_trades.extend(
            credit_trade_rows(
                record, symbol=symbol, received_at=received_at["credit_trades"]
            )
        )
    return out
