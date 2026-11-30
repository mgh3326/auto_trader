"""Insert-only TradingView alert observations."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TradingViewAlert(Base):
    __tablename__ = "tradingview_alerts"
    __table_args__ = (
        Index(
            "ix_tradingview_alerts_contract_bar_close",
            "strategy",
            "strategy_version",
            "symbol",
            "timeframe",
            "bar_close",
        ),
        UniqueConstraint("signal_id", name="uq_tradingview_alerts_signal_id"),
        {"schema": "research"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    signal_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_version: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    timeframe: Mapped[str] = mapped_column(Text, nullable=False)
    bar_close: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    side: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    alert_fired_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class TradingViewAlertDuplicate(Base):
    """Append-only receipt for a repeated signal_id delivery."""

    __tablename__ = "tradingview_alert_duplicates"
    __table_args__ = (
        Index("ix_tradingview_alert_duplicates_received_at", "received_at"),
        {"schema": "research"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    signal_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("research.tradingview_alerts.signal_id", ondelete="RESTRICT"),
        nullable=False,
    )
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


__all__ = ["TradingViewAlert", "TradingViewAlertDuplicate"]
