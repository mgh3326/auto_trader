"""Append-only USD-M demo income evidence (hk 7369).

One row per ``GET /fapi/v1/income`` flow kept by the collector
(``FUNDING_FEE`` / ``COMMISSION`` / ``REALIZED_PNL``), with the provider's
``tranId``, ``time`` and decimal ``income`` preserved. ``signal_key`` is a
logical reference to the TREND-TSMOM signal whose ``[entered_at, exit_at)``
window claimed the row — deliberately a plain Text column with no FK: the
trend tables are owned by their own lane's boundary rules.

``app/services/brokers/binance/usdm_income/store.py`` is the only writer;
the database triggers are installed by
``alembic/versions/20261129_hk7369_usdm_income.py``.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

INCOME_TYPES = ("FUNDING_FEE", "COMMISSION", "REALIZED_PNL")
ATTRIBUTIONS = ("matched", "no_symbol", "no_window")


def _in_list(values: tuple[str, ...]) -> str:
    return ",".join(f"'{value}'" for value in values)


class BinanceUsdmIncome(Base):
    __tablename__ = "binance_usdm_income"
    __table_args__ = (
        UniqueConstraint(
            "income_type", "tran_id", name="uq_binance_usdm_income_type_tran"
        ),
        CheckConstraint(
            f"income_type IN ({_in_list(INCOME_TYPES)})",
            name="ck_binance_usdm_income_type",
        ),
        CheckConstraint(
            f"attribution IN ({_in_list(ATTRIBUTIONS)})",
            name="ck_binance_usdm_income_attribution",
        ),
        CheckConstraint(
            "btrim(tran_id) <> '' AND btrim(asset) <> ''",
            name="ck_binance_usdm_income_nonblank",
        ),
        Index("ix_binance_usdm_income_signal", "signal_key"),
        Index("ix_binance_usdm_income_time", "income_time"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tran_id: Mapped[str] = mapped_column(Text, nullable=False)
    income_type: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str | None] = mapped_column(Text)
    income: Mapped[Decimal] = mapped_column(Numeric(38, 18), nullable=False)
    asset: Mapped[str] = mapped_column(Text, nullable=False)
    income_time: Mapped[dt.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    trade_id: Mapped[str | None] = mapped_column(Text)
    info: Mapped[str | None] = mapped_column(Text)
    signal_key: Mapped[str | None] = mapped_column(Text)
    attribution: Mapped[str] = mapped_column(Text, nullable=False)
    first_received_at: Mapped[dt.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text("clock_timestamp()"),
    )
