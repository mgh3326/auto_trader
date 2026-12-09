"""Append-only KRX Open API official daily trading facts (hk 6586)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Numeric,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KRXOfficialDaily(Base):
    __tablename__ = "krx_official_daily"
    __table_args__ = (
        CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_short_code"),
        CheckConstraint("market IN ('kospi','kosdaq')", name="market"),
        CheckConstraint("volume IS NULL OR volume >= 0", name="volume_nonnegative"),
        CheckConstraint(
            "trade_value IS NULL OR trade_value >= 0",
            name="trade_value_nonnegative",
        ),
        CheckConstraint(
            "(volume IS NULL AND full_day_zero_volume IS NULL) "
            "OR (volume IS NOT NULL AND full_day_zero_volume IS NOT NULL "
            "AND full_day_zero_volume = (volume = 0))",
            name="zero_volume_matches_volume",
        ),
    )

    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    open_price: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    high_price: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    low_price: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    close_price: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    volume: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    trade_value: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    listed_shares: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    full_day_zero_volume: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    field_reasons: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )


class KRXOfficialDailyMarketCompletion(Base):
    """Append-only counts describing one received official market list."""

    __tablename__ = "krx_official_daily_market_completions"
    __table_args__ = (
        CheckConstraint("market IN ('kospi','kosdaq')", name="market"),
        CheckConstraint("row_count > 0", name="row_count_positive"),
        CheckConstraint("rejected_count >= 0", name="rejected_count_nonnegative"),
        CheckConstraint(
            "(first_received_at AT TIME ZONE 'Asia/Seoul')::date > session_date",
            name="received_after_session",
        ),
    )

    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    market: Mapped[str] = mapped_column(String(10), primary_key=True)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), primary_key=True
    )
    row_count: Mapped[int] = mapped_column(nullable=False)
    rejected_count: Mapped[int] = mapped_column(nullable=False)


class KRXOfficialDailySettled(Base):
    """First received clean, next-date official values for screener ranking."""

    __tablename__ = "krx_official_daily_settled"
    __table_args__ = (
        ForeignKeyConstraint(
            ["symbol", "session_date"],
            ["krx_official_daily.symbol", "krx_official_daily.session_date"],
        ),
        CheckConstraint(
            "(first_received_at AT TIME ZONE 'Asia/Seoul')::date > session_date",
            name="received_after_session",
        ),
    )

    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    close_price: Mapped[Decimal | None] = mapped_column(Numeric())
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric())
    listed_shares: Mapped[Decimal | None] = mapped_column(Numeric())
    trade_value: Mapped[Decimal | None] = mapped_column(Numeric())
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
