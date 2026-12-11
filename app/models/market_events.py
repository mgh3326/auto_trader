"""Market events foundation models (ROB-128).

Stores ingested market-wide events (US earnings via Finnhub, KR DART disclosures,
crypto exchange notices, etc.) plus per-day ingestion state for retryable partitions.

Python writes go through MarketEventsRepository. Fillwire may insert DART
disclosures into market_events under docs/contracts/market-data-writer.md.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func, text

from app.models.base import Base

PUBLICATION_CHECK = """
(published_precision IS NULL AND published_at IS NULL AND published_date IS NULL AND published_offset IS NULL)
OR (published_precision IS NOT NULL AND (
    (published_precision = 'date' AND published_at IS NULL AND published_date IS NOT NULL)
    OR (published_precision IN ('second', 'minute', 'datetime') AND published_at IS NOT NULL AND published_date IS NULL)
))
"""


class MarketEvent(Base):
    __tablename__ = "market_events"
    __table_args__ = (
        Index(
            "uq_market_events_source_event_id",
            "source",
            "category",
            "market",
            "source_event_id",
            unique=True,
            postgresql_where=text("source_event_id IS NOT NULL"),
        ),
        Index(
            "uq_market_events_natural_key",
            "source",
            "category",
            "market",
            text("coalesce(symbol, '')"),
            "event_date",
            text("coalesce(fiscal_year, 0)"),
            text("coalesce(fiscal_quarter, 0)"),
            unique=True,
            postgresql_where=text("source_event_id IS NULL"),
        ),
        CheckConstraint(
            PUBLICATION_CHECK,
            name="publication",
        ),
        CheckConstraint(
            "instrument_type IN ('equity_kr', 'equity_us', 'crypto', 'index', 'fx')",
            name="instrument_type",
        ),
        CheckConstraint(
            "relevance IN ('direct', 'sector', 'market')",
            name="relevance",
        ),
        CheckConstraint(
            "relevance_state IN ('known', 'unknown')",
            name="relevance_state",
        ),
        CheckConstraint(
            "relevance_basis IN ('recorded', 'inferred')",
            name="relevance_basis",
        ),
        Index("ix_market_events_event_date", "event_date"),
        Index("ix_market_events_symbol", "symbol"),
        Index(
            "ix_market_events_category_market_date", "category", "market", "event_date"
        ),
        # hk 8674: candidate-scoring receipt scan filters one market by receipt time.
        Index("ix_market_events_market_first_received", "market", "first_received_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_uuid: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
        unique=True,
        server_default=text("gen_random_uuid()"),
    )

    category: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    country: Mapped[str | None] = mapped_column(Text)
    currency: Mapped[str | None] = mapped_column(Text)
    symbol: Mapped[str | None] = mapped_column(Text)
    company_name: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)

    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    release_time_utc: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    release_time_local: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=False)
    )
    source_timezone: Mapped[str | None] = mapped_column(Text)
    time_hint: Mapped[str | None] = mapped_column(Text)

    importance: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="scheduled"
    )

    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_event_id: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)

    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    fiscal_quarter: Mapped[int | None] = mapped_column(Integer)

    raw_payload_json: Mapped[dict | None] = mapped_column(JSONB)

    # hk 6513 — provider evidence timestamps kept as given plus aware UTC, and
    # our own first-observation clock. ``first_received_at`` is written on
    # insert only; a later ingest of the same record never rewrites it.
    provider_created_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    provider_created_raw: Mapped[str | None] = mapped_column(Text)
    provider_updated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    provider_updated_raw: Mapped[str | None] = mapped_column(Text)
    first_received_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    published_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    published_date: Mapped[date | None] = mapped_column(Date())
    published_offset: Mapped[str | None] = mapped_column(Text())
    published_precision: Mapped[str | None] = mapped_column(Text())
    revised_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    effective_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    relevance: Mapped[str | None] = mapped_column(Text())
    relevance_state: Mapped[str | None] = mapped_column(Text())
    relevance_basis: Mapped[str | None] = mapped_column(Text())
    instrument_type: Mapped[str | None] = mapped_column(Text())
    group_key: Mapped[str | None] = mapped_column(Text())
    redistributable: Mapped[bool | None] = mapped_column(Boolean())
    symbols: Mapped[list[str] | None] = mapped_column(ARRAY(Text()))
    backfilled: Mapped[bool | None] = mapped_column(Boolean())

    fetched_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    @property
    def event_ref(self) -> str:
        return "evt-" + hashlib.sha256(self.event_uuid.bytes).hexdigest()[:20]


class MarketEventSource(Base):
    """An immutable observation of an original provider record."""

    __tablename__ = "market_event_sources"
    __table_args__ = (
        UniqueConstraint(
            "source", "source_event_id", name="uq_market_event_sources_provider"
        ),
        CheckConstraint(
            PUBLICATION_CHECK,
            name="publication",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("market_events.id"), nullable=False
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text())
    published_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    published_date: Mapped[date | None] = mapped_column(Date())
    published_offset: Mapped[str | None] = mapped_column(Text())
    published_precision: Mapped[str | None] = mapped_column(Text())
    first_received_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    revised_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    raw_hash: Mapped[str | None] = mapped_column(Text())


class MarketEventValue(Base):
    __tablename__ = "market_event_values"
    __table_args__ = (
        Index(
            "uq_market_event_values_event_metric_period",
            "event_id",
            "metric_name",
            text("coalesce(period, '')"),
            unique=True,
        ),
        Index("ix_market_event_values_event_id", "event_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("market_events.id", ondelete="CASCADE"), nullable=False
    )
    metric_name: Mapped[str] = mapped_column(Text, nullable=False)
    period: Mapped[str | None] = mapped_column(Text)

    actual: Mapped[float | None] = mapped_column(Numeric(28, 8))
    forecast: Mapped[float | None] = mapped_column(Numeric(28, 8))
    previous: Mapped[float | None] = mapped_column(Numeric(28, 8))
    revised_previous: Mapped[float | None] = mapped_column(Numeric(28, 8))
    unit: Mapped[str | None] = mapped_column(Text)
    surprise: Mapped[float | None] = mapped_column(Numeric(28, 8))
    surprise_pct: Mapped[float | None] = mapped_column(Numeric(12, 4))
    value_details: Mapped[dict[str, str | None] | None] = mapped_column(
        JSONB(none_as_null=True)
    )

    released_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class MarketEventRevision(Base):
    """Append-only provider revision log for market_events (hk 6513).

    A provider record that comes back changed (same ``source_event_id``, new
    ``updated`` or different values) is stored as a new revision row instead of
    silently overwriting the previous state. The current state stays in
    ``market_events``; this table keeps every distinct provider version with
    the payload it arrived as.

    Uniqueness is by (source, category, market, source_event_id, revision_seq)
    only: the same provider content may legitimately reappear after a different
    version (A → B → A), and that third observation is a real revision that the
    newest-row rule must see. Re-ingesting an *unchanged* payload inserts
    nothing because the caller compares against the newest revision's
    ``content_hash`` before appending.
    """

    __tablename__ = "market_event_revisions"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "category",
            "market",
            "source_event_id",
            "revision_seq",
            name="uq_market_event_revisions_seq",
        ),
        Index(
            "ix_market_event_revisions_key",
            "source",
            "category",
            "market",
            "source_event_id",
        ),
        # hk 8674: candidate-scoring receipt scan filters on observation time.
        Index("ix_market_event_revisions_observed_at", "observed_at"),
        CheckConstraint(
            "source_event_id <> ''",
            name="ck_market_event_revisions_source_event_id_not_empty",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)

    source: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    source_event_id: Mapped[str] = mapped_column(Text, nullable=False)

    revision_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)

    provider_created_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    provider_updated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    observed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )

    changed_fields: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    source_revision_id: Mapped[str | None] = mapped_column(Text())

    raw_payload_json: Mapped[dict | None] = mapped_column(JSONB)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class MarketEventIngestionPartition(Base):
    __tablename__ = "market_event_ingestion_partitions"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "category",
            "market",
            "partition_date",
            name="uq_market_event_ingestion_partitions_source",
        ),
        Index(
            "ix_market_event_ingestion_partitions_status_date",
            "status",
            "partition_date",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    partition_date: Mapped[date] = mapped_column(Date, nullable=False)

    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    event_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    source_request_hash: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
