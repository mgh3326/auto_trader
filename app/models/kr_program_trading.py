"""Append-only KR program-trading observations from Naver trendProgram (hk 8035)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import TIMESTAMP, Date, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KRProgramTradingObservation(Base):
    __tablename__ = "kr_program_trading_observations"

    market: Mapped[str] = mapped_column(String(10), primary_key=True)
    venue: Mapped[str] = mapped_column(String(10), primary_key=True)
    bizdate: Mapped[date] = mapped_column(Date, primary_key=True)
    period_type: Mapped[str] = mapped_column(String(10), primary_key=True)
    time_bucket: Mapped[str] = mapped_column(String(6), primary_key=True)
    revision_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    basis: Mapped[str] = mapped_column(String(12), nullable=False)
    arb_buy_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    arb_sell_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    arb_net_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    nonarb_buy_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    nonarb_sell_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    nonarb_net_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    total_buy_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    total_sell_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    total_net_amount: Mapped[Decimal] = mapped_column(Numeric(), nullable=False)
    amount_unit: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    batch_id: Mapped[str] = mapped_column(String(64), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
