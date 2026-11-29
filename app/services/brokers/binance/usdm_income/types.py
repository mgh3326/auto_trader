"""Shared types for the USD-M demo income evidence lane (hk 7369).

The lane reads ``GET /fapi/v1/income`` from the Futures Demo account and
stores every ``FUNDING_FEE`` / ``COMMISSION`` / ``REALIZED_PNL`` row
append-only in ``review.binance_usdm_income``. Rows are attributed to a
holding window (``HoldingWindow``) when one contains the row's symbol and
time; otherwise they are kept with an explicit unattributed reason — unknown
is never zero.

This package never names the TREND-TSMOM state tables: holding windows
arrive as plain ``HoldingWindow`` values mapped by the caller (the CLI
scripts), which keeps the trend lane's sole-writer boundary intact.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

#: The closed set of income types this lane stores (provider vocabulary).
INCOME_TYPES: tuple[str, ...] = ("FUNDING_FEE", "COMMISSION", "REALIZED_PNL")

#: Why a row could not be attributed to a holding window.
ATTRIBUTIONS: tuple[str, ...] = ("matched", "no_symbol", "no_window")

_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def income_time_ms_to_dt(time_ms: int) -> dt.datetime:
    """Provider epoch-ms ``time`` → aware UTC datetime (exact, no float)."""
    return _EPOCH + dt.timedelta(milliseconds=time_ms)


def require_aware(value: dt.datetime, *, field: str) -> dt.datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value


@dataclass(frozen=True)
class HoldingWindow:
    """One proven holding window ``[entered_at, exit_at)`` for a symbol.

    ``exit_at`` is ``None`` while the position is still managed (open-ended
    window). Callers map this from the lane's durable signal rows; ``side``
    is carried for reporting only — attribution is by symbol and time.
    """

    signal_key: str
    symbol: str
    side: str
    entered_at: dt.datetime
    exit_at: dt.datetime | None


@dataclass(frozen=True)
class IncomeFact:
    """The minimal projection of an income row the summaries consume."""

    signal_key: str | None
    attribution: str
    income_type: str
    income: Decimal
    income_time: dt.datetime
    symbol: str | None = None
    asset: str = ""


@dataclass(frozen=True)
class IncomeRecord:
    """One stored ``review.binance_usdm_income`` row (reader output)."""

    id: int
    tran_id: str
    income_type: str
    symbol: str | None
    income: Decimal
    asset: str
    income_time: dt.datetime
    trade_id: str | None
    info: str | None
    signal_key: str | None
    attribution: str
    first_received_at: dt.datetime
    created_at: dt.datetime

    def fact(self) -> IncomeFact:
        return IncomeFact(
            signal_key=self.signal_key,
            attribution=self.attribution,
            income_type=self.income_type,
            income=self.income,
            income_time=self.income_time,
            symbol=self.symbol,
            asset=self.asset,
        )


@dataclass(frozen=True)
class PositionIncomeSummary:
    """Per-position income totals for one holding window and one asset.

    Rows are grouped by ``(signal_key, asset)``: provider ``asset`` differs
    across flow types (e.g. USDT commission vs BNB commission), and amounts
    in different denominations are never summed together. ``funding_fee`` /
    ``commission`` / ``realized_pnl`` are signed provider sums where negative
    means paid out and positive means received. ``rows_by_type`` counts the
    observed rows per income type, so a ``0`` total is distinguishable from
    "no rows of that type were ever collected" — unknown cost is never
    reported as zero.
    """

    signal_key: str
    asset: str
    symbol: str
    side: str
    entered_at: dt.datetime
    exit_at: dt.datetime | None
    funding_fee: Decimal
    commission: Decimal
    realized_pnl: Decimal
    row_count: int
    rows_by_type: dict[str, int]
    first_income_time: dt.datetime | None
    last_income_time: dt.datetime | None


@dataclass(frozen=True)
class UnattributedIncome:
    """Income rows that matched no holding window, grouped by reason+symbol+asset."""

    reason: str
    symbol: str | None
    asset: str
    rows: int
    funding_fee: Decimal
    commission: Decimal
    realized_pnl: Decimal
    rows_by_type: dict[str, int]


@dataclass(frozen=True)
class IncomeSummary:
    positions: tuple[PositionIncomeSummary, ...]
    unattributed: tuple[UnattributedIncome, ...]
    total_rows: int


@dataclass(frozen=True)
class IncomeCollectReport:
    """What one collect run saw and (on ``--commit``) wrote."""

    from_ms: int
    to_ms: int
    pages: int
    fetched: int
    kept: int
    skipped_by_type: dict[str, int]
    matched: int
    unattributed: int
    inserted: int | None
    truncated: bool
    retention_floor_ms: int
    retention_limited: bool
    first_received_at: dt.datetime
    summary: IncomeSummary

    def to_json_dict(self) -> dict[str, Any]:
        """JSON-ready shape; Decimals/datetimes become strings."""

        def default(value: Any) -> Any:
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, dt.datetime):
                return value.isoformat()
            raise TypeError(f"not JSON serializable: {type(value).__name__}")

        return json.loads(json.dumps(dataclasses.asdict(self), default=default))


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def income_summary_to_json(summary: IncomeSummary) -> dict[str, Any]:
    """JSON-ready per-position funding/commission evidence (no floats)."""
    return {
        "total_rows": summary.total_rows,
        "positions": [
            {
                "signal_key": p.signal_key,
                "asset": p.asset,
                "symbol": p.symbol,
                "side": p.side,
                "entered_at": p.entered_at.isoformat(),
                "exit_at": _iso(p.exit_at),
                "funding_fee": str(p.funding_fee),
                "commission": str(p.commission),
                "realized_pnl": str(p.realized_pnl),
                "row_count": p.row_count,
                "rows_by_type": dict(p.rows_by_type),
                "first_income_time": _iso(p.first_income_time),
                "last_income_time": _iso(p.last_income_time),
            }
            for p in summary.positions
        ],
        "unattributed": [
            {
                "reason": u.reason,
                "symbol": u.symbol,
                "asset": u.asset,
                "rows": u.rows,
                "funding_fee": str(u.funding_fee),
                "commission": str(u.commission),
                "realized_pnl": str(u.realized_pnl),
                "rows_by_type": dict(u.rows_by_type),
            }
            for u in summary.unattributed
        ],
    }
