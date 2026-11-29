"""Streaming reader for the operator-extracted KRX short-balance file (hk 7347).

Pure: no database, no network. The file is a gzip CSV with the MDCSTAT30501 columns.
Only the numeric and code columns are kept; the Korean ``name`` column is read past
and never returned. Malformed rows are counted by reason, never guessed at.

The extract must be sorted by trade date ascending. Duplicate detection keeps one
set per trade date, so memory stays bounded; an unsorted file is a format error.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from app.core.symbol import KR_SHORT_CODE
from app.services.krx_short_balance.availability import AVAILABLE_AT_BASIS

SOURCE = "krx_mdcstat30501_operator_extract"
EXPECTED_HEADER: tuple[str, ...] = (
    "date",
    "mkt",
    "code",
    "name",
    "bal_qty",
    "list_shrs",
    "bal_amt",
    "mktcap",
    "bal_rto",
)
_MARKETS = {"1": "KOSPI", "2": "KOSDAQ"}
_DATE = re.compile(r"[0-9]{8}")
_COUNT = re.compile(r"[0-9]+")
_RATIO = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_HASH_BLOCK = 1 << 20


class ExtractFormatError(ValueError):
    """The file is not the expected extract; the whole import must stop."""


@dataclass(frozen=True)
class ImportRow:
    trade_date: date
    market: str
    symbol: str
    balance_quantity: Decimal
    listed_shares: Decimal
    balance_amount: Decimal
    market_cap: Decimal
    balance_ratio_pct: Decimal
    available_at: datetime

    def as_values(self, *, source_sha256: str, first_received_at: datetime) -> dict:
        return {
            "trade_date": self.trade_date,
            "market": self.market,
            "symbol": self.symbol,
            "balance_quantity": self.balance_quantity,
            "listed_shares": self.listed_shares,
            "balance_amount": self.balance_amount,
            "market_cap": self.market_cap,
            "balance_ratio_pct": self.balance_ratio_pct,
            "available_at": self.available_at,
            "available_at_basis": AVAILABLE_AT_BASIS,
            "backfilled": True,
            "source": SOURCE,
            "source_sha256": source_sha256,
            "first_received_at": first_received_at,
        }


@dataclass
class ExtractReport:
    rows_read: int = 0
    valid: int = 0
    rejected: Counter = field(default_factory=Counter)
    trade_dates: set[date] = field(default_factory=set)
    symbols: set[str] = field(default_factory=set)

    def record_valid(self, row: ImportRow) -> None:
        self.valid += 1
        self.trade_dates.add(row.trade_date)
        self.symbols.add(row.symbol)

    def as_dict(self) -> dict:
        dates = sorted(self.trade_dates)
        return {
            "rows_read": self.rows_read,
            "valid": self.valid,
            "rejected": dict(sorted(self.rejected.items())),
            "rejected_total": sum(self.rejected.values()),
            "trade_dates": len(dates),
            "first_trade_date": dates[0].isoformat() if dates else None,
            "last_trade_date": dates[-1].isoformat() if dates else None,
            "symbols": len(self.symbols),
        }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_HASH_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _parse_fields(
    fields: list[str],
) -> tuple[
    tuple[date, str, str, Decimal, Decimal, Decimal, Decimal, Decimal] | None,
    str | None,
]:
    if len(fields) != len(EXPECTED_HEADER):
        return None, "column_count"
    raw_date, mkt, code, _name, qty, shrs, amt, cap, ratio = (f.strip() for f in fields)
    if not _DATE.fullmatch(raw_date):
        return None, "bad_date"
    try:
        trade_date = date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:]))
    except ValueError:
        return None, "bad_date"
    market = _MARKETS.get(mkt)
    if market is None:
        return None, "bad_market"
    if KR_SHORT_CODE.fullmatch(code) is None:
        return None, "bad_symbol"
    if not all(_COUNT.fullmatch(value) for value in (qty, shrs, amt, cap)):
        return None, "bad_number"
    if _RATIO.fullmatch(ratio) is None:
        return None, "bad_ratio"
    return (
        trade_date,
        market,
        code,
        Decimal(qty),
        Decimal(shrs),
        Decimal(amt),
        Decimal(cap),
        Decimal(ratio),
    ), None


def iter_import_rows(
    path: Path,
    report: ExtractReport,
    available_at: Callable[[date], datetime | None],
) -> Iterator[ImportRow]:
    """Yield valid rows; rejections are counted on ``report`` and never yielded."""
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None or tuple(cell.strip() for cell in header) != EXPECTED_HEADER:
            raise ExtractFormatError("unexpected header")
        last_date: date | None = None
        seen: set[tuple[str, str]] = set()
        for fields in reader:
            report.rows_read += 1
            parsed, reason = _parse_fields(fields)
            if parsed is None:
                report.rejected[reason or "malformed"] += 1
                continue
            trade_date, market, symbol, qty, shrs, amt, cap, ratio = parsed
            if last_date is not None and trade_date < last_date:
                raise ExtractFormatError("rows must be sorted by trade date ascending")
            if trade_date != last_date:
                seen.clear()
                last_date = trade_date
            key = (market, symbol)
            if key in seen:
                report.rejected["duplicate_key"] += 1
                continue
            seen.add(key)
            visible_at = available_at(trade_date)
            if visible_at is None:
                report.rejected["available_at_unresolved"] += 1
                continue
            row = ImportRow(
                trade_date=trade_date,
                market=market,
                symbol=symbol,
                balance_quantity=qty,
                listed_shares=shrs,
                balance_amount=amt,
                market_cap=cap,
                balance_ratio_pct=ratio,
                available_at=visible_at,
            )
            report.record_valid(row)
            yield row
