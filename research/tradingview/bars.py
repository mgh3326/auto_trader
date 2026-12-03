"""Bar CSV input for the TradingView ↔ AT export comparison.

There is deliberately no database or broker access here: the caller exports the
bars it already has into a CSV and the comparison reads that file. The shape is
fixed and closed — ``time,open,high,low,close[,volume]`` — so a file that would
silently drop a column fails instead.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

REQUIRED_COLUMNS: tuple[str, ...] = ("time", "open", "high", "low", "close")
OPTIONAL_COLUMNS: tuple[str, ...] = ("volume",)


class BarCsvError(ValueError):
    """The bars CSV is not in the documented shape."""


@dataclass(frozen=True, slots=True)
class BarRow:
    """One bar. ``time`` is the bar end (close) in UTC."""

    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None


def _parse_time(value: str, line: int) -> datetime:
    text = value.strip()
    if not text:
        raise BarCsvError(f"line {line}: empty time")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise BarCsvError(f"line {line}: unparsable time {text!r}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BarCsvError(
            f"line {line}: time {text!r} has no timezone; bars must be UTC-stamped"
        )
    return parsed.astimezone(UTC)


def _parse_decimal(value: str, column: str, line: int) -> Decimal:
    text = value.strip()
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError) as error:
        raise BarCsvError(f"line {line}: unparsable {column} {text!r}") from error
    if not parsed.is_finite():
        raise BarCsvError(f"line {line}: non-finite {column} {text!r}")
    return parsed


def read_bars_csv(path: str | Path) -> list[BarRow]:
    """Read a bars CSV, validating the header, values and ordering."""
    source = Path(path)
    try:
        with source.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if header is None:
                raise BarCsvError("bars CSV is empty")
            names = [column.strip() for column in header]
            unknown = [
                column
                for column in names
                if column not in REQUIRED_COLUMNS + OPTIONAL_COLUMNS
            ]
            if unknown:
                raise BarCsvError(f"unknown bars CSV column(s): {sorted(unknown)}")
            missing = [column for column in REQUIRED_COLUMNS if column not in names]
            if missing:
                raise BarCsvError(f"missing bars CSV column(s): {sorted(missing)}")
            positions = {column: names.index(column) for column in names}
            rows: list[BarRow] = []
            for line, record in enumerate(reader, start=2):
                if not any(field.strip() for field in record):
                    continue
                if len(record) != len(names):
                    raise BarCsvError(
                        f"line {line}: expected {len(names)} fields, got {len(record)}"
                    )
                volume: Decimal | None = None
                if "volume" in positions and record[positions["volume"]].strip():
                    volume = _parse_decimal(record[positions["volume"]], "volume", line)
                row = BarRow(
                    time=_parse_time(record[positions["time"]], line),
                    open=_parse_decimal(record[positions["open"]], "open", line),
                    high=_parse_decimal(record[positions["high"]], "high", line),
                    low=_parse_decimal(record[positions["low"]], "low", line),
                    close=_parse_decimal(record[positions["close"]], "close", line),
                    volume=volume,
                )
                _validate_bar(row, line)
                if rows and row.time <= rows[-1].time:
                    raise BarCsvError(f"line {line}: bars are not strictly ascending")
                rows.append(row)
    except OSError as error:
        raise BarCsvError(f"cannot read bars CSV {source}: {error.strerror}") from error
    if not rows:
        raise BarCsvError("bars CSV has no data rows")
    return rows


def _validate_bar(row: BarRow, line: int) -> None:
    if min(row.open, row.high, row.low, row.close) <= 0:
        raise BarCsvError(f"line {line}: non-positive price")
    if row.high < max(row.open, row.close) or row.low > min(row.open, row.close):
        raise BarCsvError(f"line {line}: high/low does not contain open/close")
    if row.high < row.low:
        raise BarCsvError(f"line {line}: high < low")
    if row.volume is not None and row.volume < 0:
        raise BarCsvError(f"line {line}: negative volume")


__all__ = [
    "BarCsvError",
    "BarRow",
    "OPTIONAL_COLUMNS",
    "REQUIRED_COLUMNS",
    "read_bars_csv",
]
