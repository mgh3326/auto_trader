"""Read a TradingView ``List of trades`` CSV export (closed header contract).

The Strategy Tester's trade list is exported as one row per entry and one row
per exit, numbered consecutively. This module validates that numbering and the
entry/exit pairing instead of joining rows by side alone, and fails closed on
anything outside the contract: an unknown column, an unparsable value, a
duplicate or non-consecutive trade number, an exit without its entry, a side
mismatch or an exit before its entry. A file that ends on an entry is reported
as an open trade, never fabricated into a round trip.

TradingView fills are backtester simulation only — they are never treated as
broker fills here.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TIME_COLUMNS: tuple[str, ...] = ("Date and time", "Date/Time", "Date time")
#: Headers TradingView emits verbatim (the ``%`` rows carry no currency).
EXACT_COLUMNS: frozenset[str] = frozenset(
    {
        "Trade #",
        "Type",
        "Signal",
        "Contracts",
        "Profit %",
        "Cum. Profit %",
        "Run-up %",
        "Drawdown %",
        "Position size",
        "Position size (qty)",
        "Position value",
    }
)
#: Headers that carry the quote currency as a suffix (``Price USD``).
PREFIX_COLUMNS: tuple[str, ...] = (
    "Price ",
    "Profit ",
    "Cum. Profit ",
    "Run-up ",
    "Drawdown ",
    "Position value ",
)
ROW_TYPES: dict[str, tuple[str, str]] = {
    "Entry long": ("entry", "long"),
    "Exit long": ("exit", "long"),
    "Entry short": ("entry", "short"),
    "Exit short": ("exit", "short"),
}
_ROW_TYPES_LOWER = {name.lower(): kind for name, kind in ROW_TYPES.items()}


class ExportFormatError(ValueError):
    """The trades CSV is outside the documented export contract."""


@dataclass(frozen=True, slots=True)
class TvTrade:
    """One completed (entry, exit) pair in Strategy Tester order."""

    side: str  # "long" | "short"
    entry_time: datetime
    entry_price: Decimal
    exit_time: datetime
    exit_price: Decimal
    quantity: Decimal | None
    profit: Decimal | None
    entry_row: int
    exit_row: int


@dataclass(frozen=True, slots=True)
class ExportTrades:
    """Parsed export: closed trades plus the count of trailing open entries."""

    trades: tuple[TvTrade, ...]
    quote_currency: str | None
    open_entries: int


def resolve_export_timezone(value: str | None) -> tzinfo:
    """UTC, an IANA zone name, or a fixed ``+HH:MM`` offset."""
    if value is None:
        return UTC
    text = value.strip()
    if not text:
        raise ExportFormatError("empty --export-tz")
    if text.upper() == "UTC":
        return UTC
    if text[0] in "+-" and ":" in text:
        try:
            return datetime.fromisoformat(f"2000-01-01T00:00:00{text}").tzinfo or UTC
        except ValueError as error:
            raise ExportFormatError(f"bad --export-tz offset {text!r}") from error
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ExportFormatError(f"unknown --export-tz zone {text!r}") from error


def _parse_time(value: str, tz: tzinfo | None, line: int) -> datetime:
    text = value.strip()
    if not text:
        raise ExportFormatError(f"line {line}: empty date")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise ExportFormatError(f"line {line}: unparsable date {text!r}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        if tz is None:
            raise ExportFormatError(
                f"line {line}: date {text!r} has no timezone; pass --export-tz"
            )
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)


def _parse_decimal(
    value: str, column: str, line: int, *, optional: bool
) -> Decimal | None:
    text = value.strip()
    if not text:
        if optional:
            return None
        raise ExportFormatError(f"line {line}: empty {column}")
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError) as error:
        raise ExportFormatError(f"line {line}: unparsable {column} {text!r}") from error
    if not parsed.is_finite():
        raise ExportFormatError(f"line {line}: non-finite {column} {text!r}")
    return parsed


def _parse_trade_number(value: str, line: int) -> int:
    text = value.strip()
    try:
        number = int(text)
    except ValueError as error:
        raise ExportFormatError(f"line {line}: unparsable Trade # {text!r}") from error
    if number <= 0:
        raise ExportFormatError(f"line {line}: Trade # must be positive, got {text!r}")
    return number


def _is_currency_column(header: str) -> bool:
    for prefix in PREFIX_COLUMNS:
        if header.startswith(prefix) and len(header) > len(prefix):
            return True
    return False


def read_trades_csv(
    path: str | Path, *, export_tz: tzinfo | None = None
) -> ExportTrades:
    """Read and pair trades, validating numbering, pairing and chronology."""
    source = Path(path)
    try:
        handle = source.open(newline="", encoding="utf-8-sig")
    except OSError as error:
        raise ExportFormatError(
            f"cannot read export CSV {source}: {error.strerror}"
        ) from error
    with handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None:
            raise ExportFormatError("export CSV is empty")
        names = [column.strip() for column in header]
        time_columns = [column for column in names if column in TIME_COLUMNS]
        if len(time_columns) != 1:
            raise ExportFormatError(
                "export CSV must have exactly one date column "
                f"({', '.join(TIME_COLUMNS)})"
            )
        for column in names:
            if column in EXACT_COLUMNS or column in TIME_COLUMNS:
                continue
            if _is_currency_column(column):
                continue
            raise ExportFormatError(f"unknown export CSV column {column!r}")
        for required in ("Type", "Trade #", time_columns[0]):
            if required not in names:
                raise ExportFormatError(f"export CSV is missing column {required!r}")
        price_columns = [c for c in names if c.startswith("Price ")]
        if len(price_columns) != 1:
            raise ExportFormatError(
                "export CSV must have exactly one 'Price <currency>' column"
            )
        price_column = price_columns[0]
        quote_currency = price_column[len("Price ") :].strip() or None
        #: Only the currency-qualified monetary column is P&L. ``Profit %`` is
        #: never money, and a profit column in another currency is not ours.
        profit_column = (
            f"Profit {quote_currency}"
            if quote_currency and f"Profit {quote_currency}" in names
            else None
        )
        qty_column = next(
            (c for c in ("Contracts", "Position size (qty)") if c in names), None
        )
        positions = {column: index for index, column in enumerate(names)}
        time_index = positions[time_columns[0]]
        type_index = positions["Type"]
        number_index = positions["Trade #"]

        groups: list[dict[str, object]] = []
        current_number: int | None = None
        current: dict[str, object] | None = None
        for line, record in enumerate(reader, start=2):
            if not any(field.strip() for field in record):
                continue
            if len(record) != len(names):
                raise ExportFormatError(
                    f"line {line}: expected {len(names)} fields, got {len(record)}"
                )
            number = _parse_trade_number(record[number_index], line)
            if current is None or number != current_number:
                if current is not None:
                    groups.append(current)
                    if number != int(current_number) + 1:
                        raise ExportFormatError(
                            f"line {line}: Trade # {number} does not follow"
                            f" {current_number}; trade numbers must ascend by one"
                        )
                current_number = number
                current = {"number": number, "entry": None, "exit": None}
            kind = _ROW_TYPES_LOWER.get(record[type_index].strip().lower())
            if kind is None:
                raise ExportFormatError(
                    f"line {line}: unknown trade type {record[type_index]!r}"
                )
            side = kind[1]
            moment = _parse_time(record[time_index], export_tz, line)
            price = _parse_decimal(
                record[positions[price_column]], price_column, line, optional=False
            )
            assert price is not None
            if price <= 0:
                raise ExportFormatError(f"line {line}: non-positive price")
            slot = kind[0]
            if current[slot] is not None:
                raise ExportFormatError(
                    f"line {line}: Trade # {number} has two {slot} rows"
                )
            quantity = (
                _parse_decimal(
                    record[positions[qty_column]], qty_column, line, optional=True
                )
                if slot == "entry" and qty_column is not None
                else None
            )
            profit = (
                _parse_decimal(
                    record[positions[profit_column]],
                    profit_column,
                    line,
                    optional=True,
                )
                if slot == "exit" and profit_column is not None
                else None
            )
            current[slot] = {
                "side": side,
                "time": moment,
                "price": price,
                "quantity": quantity,
                "profit": profit,
                "row": line,
            }
        if current is not None:
            groups.append(current)

        trades: list[TvTrade] = []
        open_entries = 0
        for position, group in enumerate(groups):
            entry_row = group["entry"]
            exit_row = group["exit"]
            if entry_row is None:
                assert isinstance(exit_row, dict)
                raise ExportFormatError(
                    f"line {exit_row['row']}: Trade # {group['number']} has an"
                    f" exit {exit_row['side']} without an entry"
                )
            if exit_row is None:
                assert isinstance(entry_row, dict)
                if position != len(groups) - 1:
                    raise ExportFormatError(
                        f"line {entry_row['row']}: Trade # {group['number']} has"
                        f" an entry without an exit before later trades"
                    )
                # Only a trailing open trade is reported; it is never turned
                # into a round trip.
                open_entries += 1
                continue
            assert isinstance(entry_row, dict)
            if entry_row["side"] != exit_row["side"]:
                raise ExportFormatError(
                    f"line {exit_row['row']}: exit {exit_row['side']} closes an"
                    f" entry {entry_row['side']} in Trade # {group['number']}"
                )
            if exit_row["time"] < entry_row["time"]:
                raise ExportFormatError(
                    f"line {exit_row['row']}: exit {exit_row['side']} is before"
                    f" its entry on line {entry_row['row']}"
                )
            trades.append(
                TvTrade(
                    side=exit_row["side"],
                    entry_time=entry_row["time"],
                    entry_price=entry_row["price"],
                    exit_time=exit_row["time"],
                    exit_price=exit_row["price"],
                    quantity=entry_row["quantity"],
                    profit=exit_row["profit"],
                    entry_row=entry_row["row"],
                    exit_row=exit_row["row"],
                )
            )
    return ExportTrades(
        trades=tuple(trades),
        quote_currency=quote_currency,
        open_entries=open_entries,
    )


__all__ = [
    "EXACT_COLUMNS",
    "ExportFormatError",
    "ExportTrades",
    "PREFIX_COLUMNS",
    "ROW_TYPES",
    "TIME_COLUMNS",
    "TvTrade",
    "read_trades_csv",
    "resolve_export_timezone",
]
