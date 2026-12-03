"""Insert-only KOFIA FreeSIS daily statistics (hk 8200).

Three tables, one per series family. ``trade_date`` is the provider's own date.
``first_received_at`` is our receipt clock at the first insert and is never rewritten.
A NULL value always has a closed reason in ``null_reasons``; a provider zero stays 0.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import TIMESTAMP, Date, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class _KofiaDailyMixin:
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    null_reasons: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )


class KofiaMarketFundsDaily(_KofiaDailyMixin, Base):
    """STATSCU0100000060 증시자금추이. Amounts in KRW, ratio in percent."""

    __tablename__ = "kofia_market_funds_daily"

    investor_deposit_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    derivatives_deposit_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    rp_balance_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    unsettled_receivable_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    forced_liquidation_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    forced_liquidation_ratio_pct: Mapped[Decimal | None] = mapped_column(Numeric())


class KofiaCreditBalanceDaily(_KofiaDailyMixin, Base):
    """STATSCU0100000070 신용공여 잔고 추이. Amounts in KRW; settlement-date basis."""

    __tablename__ = "kofia_credit_balance_daily"

    margin_loan_total_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    margin_loan_kospi_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    margin_loan_kosdaq_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    stock_loan_total_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    stock_loan_kospi_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    stock_loan_kosdaq_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    subscription_loan_krw: Mapped[Decimal | None] = mapped_column(Numeric())
    securities_collateral_loan_krw: Mapped[Decimal | None] = mapped_column(Numeric())


class KofiaSecuritiesLendingDaily(_KofiaDailyMixin, Base):
    """STATSCU0100000140 대차거래추이, market-wide (종목 선택 = 전체). Shares and KRW."""

    __tablename__ = "kofia_securities_lending_daily"

    execution_shares: Mapped[Decimal | None] = mapped_column(Numeric())
    repayment_shares: Mapped[Decimal | None] = mapped_column(Numeric())
    balance_shares: Mapped[Decimal | None] = mapped_column(Numeric())
    balance_amount_krw: Mapped[Decimal | None] = mapped_column(Numeric())
