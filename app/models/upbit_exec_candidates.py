"""Append-only Upbit watch-vs-executable candidate snapshots (hk 7356).

One header row per snapshot and one row per candidate market. No row is ever
updated or deleted: a later retro reads exactly what the live session saw.
``app/services/upbit_exec_candidates/store.py`` is the only writer; the
insert-only triggers are installed by
``alembic/versions/20261129_hk7356_upbit_exec_candidates.py``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

#: Closed reason vocabulary (mirrors ``upbit_exec_candidates.contracts``).
REASON_VALUES: tuple[str, ...] = (
    "spread_wide",
    "depth_thin",
    "stale_book",
    "book_unavailable",
    "warning",
    "caution",
    "unknown_event_state",
    "deposit_withdrawal_suspended",
    "delisting_notice",
)
REASONS_CHECK = (
    "reasons <@ ARRAY["
    + ",".join(f"'{value}'" for value in REASON_VALUES)
    + "]::text[] AND (executable = (cardinality(reasons) = 0))"
)


class UpbitExecCandidateSnapshot(Base):
    __tablename__ = "upbit_exec_candidate_snapshots"
    __table_args__ = (
        CheckConstraint("origin IN ('mcp', 'cli')", name="origin"),
        CheckConstraint(
            "candidate_count >= 0 AND executable_count >= 0 "
            "AND executable_count <= candidate_count",
            name="counts",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    anchor_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    rules_version: Mapped[str] = mapped_column(String(40), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    universe_size: Mapped[int] = mapped_column(Integer, nullable=False)
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False)
    executable_count: Mapped[int] = mapped_column(Integer, nullable=False)
    benchmark_known: Mapped[bool] = mapped_column(Boolean, nullable=False)
    notice_feed: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    warnings: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )


class UpbitExecCandidateRow(Base):
    __tablename__ = "upbit_exec_candidate_rows"
    __table_args__ = (
        CheckConstraint("market ~ '^KRW-[A-Z0-9]{1,20}$'", name="market"),
        CheckConstraint(REASONS_CHECK, name="reasons"),
    )

    snapshot_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("upbit_exec_candidate_snapshots.id"),
        primary_key=True,
    )
    market: Mapped[str] = mapped_column(String(30), primary_key=True)
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    strength_rank_1h: Mapped[int | None] = mapped_column(Integer)
    strength_rank_24h: Mapped[int | None] = mapped_column(Integer)
    value_rank_24h: Mapped[int | None] = mapped_column(Integer)
    relative_strength_1h_pp: Mapped[Decimal | None] = mapped_column(Numeric)
    relative_strength_24h_pp: Mapped[Decimal | None] = mapped_column(Numeric)
    traded_value_24h_krw: Mapped[Decimal | None] = mapped_column(Numeric)
    best_bid: Mapped[Decimal | None] = mapped_column(Numeric)
    best_ask: Mapped[Decimal | None] = mapped_column(Numeric)
    spread_bp: Mapped[Decimal | None] = mapped_column(Numeric)
    book_received_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    market_event_state: Mapped[str] = mapped_column(Text, nullable=False)
    deposit_withdrawal: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
