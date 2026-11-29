"""Append-only KRX daily short-selling cross-section (hk 7302)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import TIMESTAMP, CheckConstraint, Date, Numeric, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KRXShortDaily(Base):
    __tablename__ = "krx_short_daily"
    __table_args__ = (
        CheckConstraint("symbol ~ '^[0-9A-Z]{6}$'", name="symbol_short_code"),
        CheckConstraint("market IN ('kospi','kosdaq')", name="market"),
        CheckConstraint(
            "cvsrtsell_trdvol IS NULL OR cvsrtsell_trdvol >= 0",
            name="cvsrtsell_trdvol_nonnegative",
        ),
        CheckConstraint(
            "acc_trdvol IS NULL OR acc_trdvol >= 0",
            name="acc_trdvol_nonnegative",
        ),
        CheckConstraint(
            "cvsrtsell_trdval IS NULL OR cvsrtsell_trdval >= 0",
            name="cvsrtsell_trdval_nonnegative",
        ),
        CheckConstraint(
            "acc_trdval IS NULL OR acc_trdval >= 0",
            name="acc_trdval_nonnegative",
        ),
    )

    symbol: Mapped[str] = mapped_column(String(6), primary_key=True)
    session_date: Mapped[date] = mapped_column(Date, primary_key=True)
    market: Mapped[str] = mapped_column(String(10), nullable=False)
    name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    secugrp_nm: Mapped[str | None] = mapped_column(String(40), nullable=True)
    cvsrtsell_trdvol: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    uptick_appl_trdvol: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    uptick_excpt_trdvol: Mapped[Decimal | None] = mapped_column(
        Numeric(), nullable=True
    )
    acc_trdvol: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    trdvol_wt: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    cvsrtsell_trdval: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    uptick_appl_trdval: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    uptick_excpt_trdval: Mapped[Decimal | None] = mapped_column(
        Numeric(), nullable=True
    )
    acc_trdval: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    trdval_wt: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    field_reasons: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    provider_observed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    provider_time_raw: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
