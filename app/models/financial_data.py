"""Data-type tables for company financial data (hk 8730).

Table names say what the data is, not who published it: every row carries a
``source`` column (``fnguide`` today). All tables are insert-only (UPDATE, DELETE and
TRUNCATE are rejected by a trigger); a changed value is a new ``revision_seq``.
Only ``app.services.financial_data.writer`` inserts into them.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func, text

from app.models.base import Base

STATEMENT_CATEGORIES = (
    "income",
    "balance",
    "cashflow",
    "valuation_index",
    "dividend",
    "price_range",
)
PERIOD_SCOPES = ("annual", "interim")
CONSENSUS_LOOKBACKS = ("current", "1m_ago", "3m_ago", "6m_ago", "1y_ago")
OBSERVATION_DATASETS = ("financial_statements", "consensus_estimates")
VALUE_REASONS = ("missing", "unparsable")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class FinancialStatementValue(Base):
    """One revision of one fact: a figure of one account for one period."""

    __tablename__ = "financial_statement_values"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "symbol",
            "category",
            "account_code",
            "account_name",
            "account_group",
            "qualifier",
            "period_end",
            "period_scope",
            "revision_seq",
            name="uq_financial_statement_values_fact_revision",
        ),
        CheckConstraint("market = 'kr'", name="ck_financial_statement_values_market"),
        CheckConstraint(
            "symbol ~ '^[0-9]{6}$'", name="ck_financial_statement_values_symbol"
        ),
        CheckConstraint(
            _in("category", STATEMENT_CATEGORIES),
            name="ck_financial_statement_values_category",
        ),
        CheckConstraint(
            _in("period_scope", PERIOD_SCOPES),
            name="ck_financial_statement_values_scope",
        ),
        CheckConstraint(
            "(value IS NULL) <> (value_reason IS NULL)",
            name="ck_financial_statement_values_value_or_reason",
        ),
        CheckConstraint(
            "value_reason IS NULL OR " + _in("value_reason", VALUE_REASONS),
            name="ck_financial_statement_values_reason",
        ),
        CheckConstraint(
            "revision_seq >= 1", name="ck_financial_statement_values_revision"
        ),
        Index(
            "ix_financial_statement_values_symbol_period",
            "source",
            "symbol",
            "category",
            "period_end",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    market: Mapped[str] = mapped_column(String(8), nullable=False, server_default="kr")
    symbol: Mapped[str] = mapped_column(String(6), nullable=False)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    account_code: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=""
    )
    account_name: Mapped[str] = mapped_column(Text, nullable=False)
    account_group: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=""
    )
    qualifier: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    period_scope: Mapped[str] = mapped_column(String(8), nullable=False)
    period_label: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[Decimal | None] = mapped_column(Numeric)
    value_reason: Mapped[str | None] = mapped_column(String(16))
    unit: Mapped[str | None] = mapped_column(Text)
    digit: Mapped[int | None] = mapped_column(SmallInteger)
    line_level: Mapped[int | None] = mapped_column(SmallInteger)
    parent_account_code: Mapped[str | None] = mapped_column(String(20))
    line_seq: Mapped[int | None] = mapped_column(Integer)
    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    observed_date: Mapped[date] = mapped_column(Date, nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    backfilled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # A backfilled row's original commit time in the legacy table (NULL: not provable).
    # A live row's commit time is the row's own xmin; this column stays NULL for it.
    source_committed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )


class ConsensusEstimate(Base):
    """One revision of one consensus figure as published on one observation date."""

    __tablename__ = "consensus_estimates"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "symbol",
            "metric",
            "lookback",
            "observed_date",
            "revision_seq",
            name="uq_consensus_estimates_observation_revision",
        ),
        CheckConstraint("market = 'kr'", name="ck_consensus_estimates_market"),
        CheckConstraint("symbol ~ '^[0-9]{6}$'", name="ck_consensus_estimates_symbol"),
        CheckConstraint(
            _in("lookback", CONSENSUS_LOOKBACKS), name="ck_consensus_estimates_lookback"
        ),
        CheckConstraint(
            "(value IS NULL) <> (value_reason IS NULL)",
            name="ck_consensus_estimates_value_or_reason",
        ),
        CheckConstraint(
            "value_reason IS NULL OR " + _in("value_reason", VALUE_REASONS),
            name="ck_consensus_estimates_reason",
        ),
        CheckConstraint("revision_seq >= 1", name="ck_consensus_estimates_revision"),
        Index(
            "ix_consensus_estimates_symbol_metric",
            "source",
            "symbol",
            "metric",
            "lookback",
            "observed_date",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    market: Mapped[str] = mapped_column(String(8), nullable=False, server_default="kr")
    symbol: Mapped[str] = mapped_column(String(6), nullable=False)
    metric: Mapped[str] = mapped_column(Text, nullable=False)
    lookback: Mapped[str] = mapped_column(String(8), nullable=False)
    source_label: Mapped[str | None] = mapped_column(Text)
    value: Mapped[Decimal | None] = mapped_column(Numeric)
    value_reason: Mapped[str | None] = mapped_column(String(16))
    unit: Mapped[str | None] = mapped_column(Text)
    digit: Mapped[int | None] = mapped_column(SmallInteger)
    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    observed_date: Mapped[date] = mapped_column(Date, nullable=False)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    backfilled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )


class CollectionObservation(Base):
    """One fetch of one source page: when it was seen and whether it held values."""

    __tablename__ = "collection_observations"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "dataset",
            "page",
            "symbol",
            "observed_date",
            name="uq_collection_observations_page_day",
        ),
        CheckConstraint(
            "symbol ~ '^[0-9]{6}$'", name="ck_collection_observations_symbol"
        ),
        CheckConstraint(
            _in("dataset", OBSERVATION_DATASETS),
            name="ck_collection_observations_dataset",
        ),
        CheckConstraint(
            "(status = 'parsed' AND row_count > 0)"
            " OR (status = 'no_values' AND reason IS NOT NULL AND row_count = 0)",
            name="ck_collection_observations_status_reason",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    dataset: Mapped[str] = mapped_column(String(24), nullable=False)
    page: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(6), nullable=False)
    observed_date: Mapped[date] = mapped_column(Date, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    company_name: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(48))
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    backfilled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # A backfilled row's original commit time in the legacy table (NULL: not provable).
    # A live row's commit time is the row's own xmin; this column stays NULL for it.
    source_committed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )


class AnalystReport(Base):
    """One broker research report listed for a symbol."""

    __tablename__ = "analyst_reports"
    __table_args__ = (
        UniqueConstraint(
            "source", "symbol", "report_hash", name="uq_analyst_reports_natural"
        ),
        CheckConstraint("symbol ~ '^[0-9]{6}$'", name="ck_analyst_reports_symbol"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(6), nullable=False)
    report_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    report_date: Mapped[date | None] = mapped_column(Date)
    broker: Mapped[str | None] = mapped_column(Text)
    analyst: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    source_report_id: Mapped[str | None] = mapped_column(Text)
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    backfilled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )
