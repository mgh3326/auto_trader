"""Insert-only KR short-selling, securities-lending and credit daily facts (hk 7288)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import TIMESTAMP, CheckConstraint, Date, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KRShortSellingDaily(Base):
    __tablename__ = "kr_short_selling_daily"
    __table_args__ = (
        CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
    )

    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    provider_updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    short_selling_volume: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    short_selling_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    short_selling_volume_rate: Mapped[Decimal | None] = mapped_column(
        Numeric(), nullable=True
    )
    short_selling_amount_rate: Mapped[Decimal | None] = mapped_column(
        Numeric(), nullable=True
    )
    null_reasons: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )


class KRSecuritiesLendingDaily(Base):
    __tablename__ = "kr_securities_lending_daily"
    __table_args__ = (
        CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
    )

    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    provider_updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    execution_quantity: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    repayment_quantity: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    balance_quantity: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    balance_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )


class KRCreditTradesDaily(Base):
    __tablename__ = "kr_credit_trades_daily"
    __table_args__ = (
        CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
        CheckConstraint("series IN ('margin_loan', 'stock_loan')", name="series_known"),
    )

    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    series: Mapped[str] = mapped_column(String(20), primary_key=True)
    provider_updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    new_quantity: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    return_quantity: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    balance_quantity: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    balance_rate: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    trading_rate: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    null_reasons: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
