"""Read the latest KR short/lending/credit values and the date each is from (hk 7288).

Values are exact decimal strings. A series with no stored row is ``None`` (unknown),
never a zero. Read-only: SELECT only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kr_short_credit import (
    KRCreditTradesDaily,
    KRSecuritiesLendingDaily,
    KRShortSellingDaily,
)
from app.services.kr_short_credit.rows import SERIES_MARGIN_LOAN, SERIES_STOCK_LOAN

SERIES_SHORT_SELLING = "short_selling"
SERIES_SECURITIES_LENDING = "securities_lending"
SERIES_CREDIT_MARGIN_LOAN = "credit_margin_loan"
SERIES_CREDIT_STOCK_LOAN = "credit_stock_loan"


@dataclass(frozen=True)
class LatestSeries:
    series: str
    trade_date: date
    provider_updated_at: datetime
    values: dict[str, str | None]
    null_reasons: dict[str, str]


_VALUE_COLUMNS: dict[str, tuple[str, ...]] = {
    SERIES_SHORT_SELLING: (
        "short_selling_volume",
        "short_selling_amount",
        "short_selling_volume_rate",
        "short_selling_amount_rate",
    ),
    SERIES_SECURITIES_LENDING: (
        "execution_quantity",
        "repayment_quantity",
        "balance_quantity",
        "balance_amount",
    ),
    SERIES_CREDIT_MARGIN_LOAN: (
        "new_quantity",
        "return_quantity",
        "balance_quantity",
        "balance_rate",
        "trading_rate",
    ),
    SERIES_CREDIT_STOCK_LOAN: (
        "new_quantity",
        "return_quantity",
        "balance_quantity",
        "balance_rate",
        "trading_rate",
    ),
}


def _text(value: Any) -> str | None:
    """Plain-notation text of an exact decimal; the Decimal's own str() may use exponents."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


def _latest(
    series: str,
    row: Any,
    columns: tuple[str, ...],
    null_reasons: Mapping[str, str],
) -> LatestSeries:
    return LatestSeries(
        series=series,
        trade_date=row.trade_date,
        provider_updated_at=row.provider_updated_at,
        values={column: _text(getattr(row, column)) for column in columns},
        null_reasons=dict(null_reasons),
    )


async def read_latest_short_credit(
    session: AsyncSession, symbol: str
) -> dict[str, LatestSeries | None]:
    """Latest stored row per series for ``symbol``; ``None`` when nothing is stored."""
    out: dict[str, LatestSeries | None] = {}
    short = (
        await session.execute(
            select(KRShortSellingDaily)
            .where(KRShortSellingDaily.symbol == symbol)
            .order_by(KRShortSellingDaily.trade_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    out[SERIES_SHORT_SELLING] = (
        None
        if short is None
        else _latest(
            SERIES_SHORT_SELLING,
            short,
            _VALUE_COLUMNS[SERIES_SHORT_SELLING],
            short.null_reasons or {},
        )
    )
    lending = (
        await session.execute(
            select(KRSecuritiesLendingDaily)
            .where(KRSecuritiesLendingDaily.symbol == symbol)
            .order_by(KRSecuritiesLendingDaily.trade_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    out[SERIES_SECURITIES_LENDING] = (
        None
        if lending is None
        else _latest(
            SERIES_SECURITIES_LENDING,
            lending,
            _VALUE_COLUMNS[SERIES_SECURITIES_LENDING],
            {},  # the lending model defines no null_reasons column
        )
    )
    for series, credit_series in (
        (SERIES_CREDIT_MARGIN_LOAN, SERIES_MARGIN_LOAN),
        (SERIES_CREDIT_STOCK_LOAN, SERIES_STOCK_LOAN),
    ):
        credit = (
            await session.execute(
                select(KRCreditTradesDaily)
                .where(
                    KRCreditTradesDaily.symbol == symbol,
                    KRCreditTradesDaily.series == credit_series,
                )
                .order_by(KRCreditTradesDaily.trade_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        out[series] = (
            None
            if credit is None
            else _latest(
                series,
                credit,
                _VALUE_COLUMNS[series],
                credit.null_reasons or {},
            )
        )
    return out


@dataclass(frozen=True)
class StoredSeries:
    """One stored short/lending/credit row with the times needed for a point-in-time read."""

    series: str
    trade_date: date
    provider_updated_at: datetime
    first_received_at: datetime
    values: dict[str, str | None]
    null_reasons: dict[str, str]


async def read_short_credit_as_of(
    session: AsyncSession, symbol: str, as_of: datetime, *, per_series: int = 3
) -> list[StoredSeries]:
    """Newest rows per series whose provider time is at or before ``as_of`` (hk 8849).

    Rows are returned whatever their first receipt, so the caller can tell a value known at
    ``as_of`` from one received later. Read-only; an unreadable series is never zero.
    """
    specs = (
        (SERIES_SHORT_SELLING, KRShortSellingDaily, None),
        (SERIES_SECURITIES_LENDING, KRSecuritiesLendingDaily, None),
        (SERIES_CREDIT_MARGIN_LOAN, KRCreditTradesDaily, SERIES_MARGIN_LOAN),
        (SERIES_CREDIT_STOCK_LOAN, KRCreditTradesDaily, SERIES_STOCK_LOAN),
    )
    out: list[StoredSeries] = []
    for series, model, credit_series in specs:
        stmt = select(model).where(
            model.symbol == symbol, model.provider_updated_at <= as_of
        )
        if credit_series is not None:
            stmt = stmt.where(model.series == credit_series)
        rows = (
            (
                await session.execute(
                    stmt.order_by(model.trade_date.desc()).limit(per_series)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            out.append(
                StoredSeries(
                    series=series,
                    trade_date=row.trade_date,
                    provider_updated_at=row.provider_updated_at,
                    first_received_at=row.first_received_at,
                    values={
                        column: _text(getattr(row, column))
                        for column in _VALUE_COLUMNS[series]
                    },
                    null_reasons=dict(getattr(row, "null_reasons", None) or {}),
                )
            )
    return out
