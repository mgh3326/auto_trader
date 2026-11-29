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
