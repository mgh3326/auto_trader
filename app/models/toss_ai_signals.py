"""Append-only Toss AI signal store (hk 7857).

One row per capture ``trace_id`` with the detail payload (signal id, product
code, mapped symbol, asset type, direction, provider timestamps, reasoning
and related-reasoning payloads) plus one row per cited news item keyed by
``(trace_id, news_id)``. No row is ever updated or deleted: a later loader run
or a retro read sees exactly what the capture saw.

Times: ``observed_at`` is the provider ``createdAt`` (raw kept in
``observed_at_raw``), ``base_date`` is the provider ``baseDate`` as a calendar
date, ``first_received_at`` is the receipt of the detail line that supplied the
row's values, and ``ingested_at`` is when the loader committed the row (server
``now()``). ``app/services/candidate_scoring/event_direction.py`` (hk 7859)
reads ``symbol``/``base_date``/``signal_direction``/``observed_at``/
``first_received_at`` from this table, so those names and the ``DATE`` type of
``base_date`` are part of that consumer's contract.
``app/services/toss_ai_signals/store.py`` is the only writer; the insert-only
triggers are installed by
``alembic/versions/20261201_hk7857_toss_ai_signals.py``.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TossAISignal(Base):
    __tablename__ = "toss_ai_signals"
    __table_args__ = (
        CheckConstraint(
            "symbol IS NOT NULL OR symbol_reason IS NOT NULL",
            name="toss_ai_signals_symbol_or_reason",
        ),
        CheckConstraint("source = 'toss_ai_capture'", name="toss_ai_signals_source"),
    )

    trace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    signal_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    product_code: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str | None] = mapped_column(Text, nullable=True)
    symbol_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    asset_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    signal_direction: Mapped[str | None] = mapped_column(Text, nullable=True)
    category_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    investment_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    serving_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    base_date_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    observed_at_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    profit_loss_rate: Mapped[Decimal | None] = mapped_column(Numeric(), nullable=True)
    reasoning_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    keywords: Mapped[Any] = mapped_column(JSONB, nullable=False)
    issue_payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    related_payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    ingested_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    source: Mapped[str] = mapped_column(String(30), nullable=False)


class TossAISignalNews(Base):
    __tablename__ = "toss_ai_signal_news"
    __table_args__ = (
        ForeignKeyConstraint(
            ["trace_id"],
            ["toss_ai_signals.trace_id"],
            name="fk_toss_ai_news_trace",
        ),
    )

    trace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    news_id: Mapped[str] = mapped_column(Text, primary_key=True)
    news_source: Mapped[str | None] = mapped_column(Text, nullable=True)
    agency_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_created_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    provider_created_at_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
