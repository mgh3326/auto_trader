"""Append-only KRX short-balance daily facts from an operator extract (hk 7347).

Source: KRX MDCSTAT30501 (short-selling balance), delivered as an operator extract
outside git. Every row is a backfill: ``backfilled`` is always true and
``first_received_at`` is the import time, not the time KRX published the value.

``available_at`` is the earliest time a reader may use the row. It is derived from the
trade date with the provisional rule ``inferred_t_plus_2_sessions`` (09:00 KST on the
second XKRX session after the trade date) until the publication time is measured.
Numeric columns hold exact decimals; ``balance_ratio_pct`` is a percentage (0.06 = 0.06%).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import TIMESTAMP, Boolean, CheckConstraint, Date, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KrxShortBalanceDaily(Base):
    __tablename__ = "kr_krx_short_balance_daily"
    __table_args__ = (
        CheckConstraint("market IN ('KOSPI', 'KOSDAQ')", name="market_known"),
        CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_format"),
        CheckConstraint(
            "balance_quantity >= 0 AND listed_shares >= 0 AND balance_amount >= 0 "
            "AND market_cap >= 0 AND balance_ratio_pct >= 0",
            name="values_non_negative",
        ),
        CheckConstraint(
            "available_at_basis = 'inferred_t_plus_2_sessions'",
            name="available_at_basis_known",
        ),
        CheckConstraint("backfilled", name="backfilled_true"),
        CheckConstraint(
            "source = 'krx_mdcstat30501_operator_extract'", name="source_known"
        ),
        CheckConstraint(
            "source_sha256 ~ '^[0-9a-f]{64}$'", name="source_sha256_format"
        ),
        Index(
            "ix_kr_krx_short_balance_daily_symbol_trade_date",
            "symbol",
            "trade_date",
        ),
    )

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    market: Mapped[str] = mapped_column(String(6), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    balance_quantity: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    listed_shares: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    balance_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    market_cap: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    balance_ratio_pct: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    available_at_basis: Mapped[str] = mapped_column(String(40), nullable=False)
    backfilled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(String(60), nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
