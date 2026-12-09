"""Trade review system models (review schema)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    TIMESTAMP,
    VARCHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv
from sqlalchemy.sql import func, text

from app.models.base import Base
from app.models.decision_vocabulary import DECISION_BUCKETS, sql_in_list
from app.models.trading import InstrumentType


class DecisionEvidenceRow(Base):
    """Metadata for the migration-owned append-only decision table."""

    __tablename__ = "decision_evidence"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="decision_evidence_pkey"),
        UniqueConstraint("decision_id", name="decision_evidence_decision_id_key"),
        Index(
            "ix_decision_evidence_market_symbol_time",
            "market",
            "symbol",
            "decided_at",
            "id",
        ),
        CheckConstraint(
            "decision_kind IN ('proposal','direct_order','declined')",
            name=conv("decision_evidence_decision_kind_check"),
        ),
        CheckConstraint(
            "market IN ('equity_kr','equity_us','crypto')",
            name=conv("decision_evidence_market_check"),
        ),
        CheckConstraint(
            "account_mode IN ('kis_live','toss_live','upbit')",
            name=conv("decision_evidence_account_mode_check"),
        ),
        CheckConstraint(
            "side IN ('buy','sell')", name=conv("decision_evidence_side_check")
        ),
        CheckConstraint(
            "candidate_link_basis IN ('recorded','inference')",
            name=conv("decision_evidence_candidate_link_basis_check"),
        ),
        CheckConstraint(
            "currency IN ('KRW','USD')", name=conv("decision_evidence_currency_check")
        ),
        CheckConstraint(
            "stop_basis IN ('support','pct_floor','volatility')",
            name=conv("decision_evidence_stop_basis_check"),
        ),
        CheckConstraint(
            "stop_source IN ('exit_plan','order_argument')",
            name=conv("decision_evidence_stop_source_check"),
        ),
        CheckConstraint(
            "horizon_sessions > 0",
            name=conv("decision_evidence_horizon_sessions_check"),
        ),
        CheckConstraint(
            "evidence_hash ~ '^[0-9a-f]{64}$'",
            name=conv("decision_evidence_evidence_hash_check"),
        ),
        CheckConstraint(
            "candidate_call_id IS NULL OR candidate_symbol IS NOT NULL",
            name=conv("decision_evidence_check"),
        ),
        CheckConstraint(
            "candidate_call_id IS NULL OR candidate_link_basis IS NOT NULL",
            name=conv("decision_evidence_check1"),
        ),
        CheckConstraint(
            "stop_price IS NULL OR stop_source IS NOT NULL",
            name=conv("decision_evidence_check2"),
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    decision_id: Mapped[uuid.UUID] = mapped_column(PG_UUID)
    decision_kind: Mapped[str] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now()
    )
    decided_by: Mapped[str] = mapped_column(Text)
    market: Mapped[str] = mapped_column(Text)
    account_mode: Mapped[str | None] = mapped_column(Text)
    symbol: Mapped[str] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(Text)
    strategy: Mapped[str | None] = mapped_column(Text)
    sleeve_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "review.strategy_sleeves.id",
            name="decision_evidence_sleeve_id_fkey",
            ondelete="RESTRICT",
        ),
    )
    candidate_call_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID)
    candidate_symbol: Mapped[str | None] = mapped_column(Text)
    candidate_link_basis: Mapped[str | None] = mapped_column(Text)
    currency: Mapped[str | None] = mapped_column(Text)
    stop_price: Mapped[Decimal | None] = mapped_column(Numeric(38, 12))
    stop_basis: Mapped[str | None] = mapped_column(Text)
    stop_source: Mapped[str | None] = mapped_column(Text)
    target_price: Mapped[Decimal | None] = mapped_column(Numeric(38, 12))
    horizon_sessions: Mapped[int | None] = mapped_column(Integer)
    forecast_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(PG_UUID))
    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID)
    policy_version: Mapped[str | None] = mapped_column(Text)
    policy_content_hash: Mapped[str | None] = mapped_column(Text)
    evidence_hash: Mapped[str] = mapped_column(Text)


class DecisionReferencePriceRow(Base):
    """Metadata for migration-owned decision reference prices."""

    __tablename__ = "decision_reference_prices"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="decision_reference_prices_pkey"),
        Index("ix_decision_reference_prices_decision_id_id", "decision_id", "id"),
        Index(
            "uq_decision_reference_prices",
            "decision_id",
            text("COALESCE(rung_index, -1)"),
            "kind",
            unique=True,
        ),
        CheckConstraint(
            "rung_index >= 0", name=conv("decision_reference_prices_rung_index_check")
        ),
        CheckConstraint(
            "kind IN ('limit','approval_price','quote_at_decision','candidate_price')",
            name=conv("decision_reference_prices_kind_check"),
        ),
        CheckConstraint(
            "price > 0", name=conv("decision_reference_prices_price_check")
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    decision_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID,
        ForeignKey(
            "review.decision_evidence.decision_id",
            name="decision_reference_prices_decision_id_fkey",
        ),
    )
    rung_index: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(Text)
    price: Mapped[Decimal] = mapped_column(Numeric(38, 12))
    asof: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now()
    )


# ---------------------------------------------------------------------------
# review.trades — executed trade records
# ---------------------------------------------------------------------------
class Trade(Base):
    __tablename__ = "trades"
    __table_args__ = (
        UniqueConstraint("account", "order_id", name="uq_review_trades_account_order"),
        CheckConstraint("side IN ('buy','sell')", name="review_trades_side"),
        CheckConstraint("currency IN ('KRW','USD')", name="review_trades_currency"),
        Index("ix_review_trades_trade_date", "trade_date"),
        Index("ix_review_trades_symbol", "symbol"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[InstrumentType] = mapped_column(
        Enum(InstrumentType, name="instrument_type", create_type=False), nullable=False
    )
    side: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False)
    quantity: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    total_amount: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False)
    fee: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0)
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="KRW")
    account: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# review.trade_snapshots — indicator snapshot at execution time
# ---------------------------------------------------------------------------
class TradeSnapshot(Base):
    __tablename__ = "trade_snapshots"
    __table_args__ = (
        UniqueConstraint("trade_id", name="uq_review_trade_snapshots_trade_id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_id: Mapped[int] = mapped_column(
        ForeignKey("review.trades.id", ondelete="CASCADE"), nullable=False
    )
    rsi_14: Mapped[float | None] = mapped_column(Numeric(6, 2))
    rsi_7: Mapped[float | None] = mapped_column(Numeric(6, 2))
    ema_20: Mapped[float | None] = mapped_column(Numeric(20, 4))
    ema_200: Mapped[float | None] = mapped_column(Numeric(20, 4))
    macd: Mapped[float | None] = mapped_column(Numeric(20, 4))
    macd_signal: Mapped[float | None] = mapped_column(Numeric(20, 4))
    adx: Mapped[float | None] = mapped_column(Numeric(6, 2))
    stoch_rsi_k: Mapped[float | None] = mapped_column(Numeric(6, 2))
    volume_ratio: Mapped[float | None] = mapped_column(Numeric(10, 2))
    fear_greed: Mapped[int | None] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# review.trade_reviews — post-trade evaluation
# ---------------------------------------------------------------------------
class TradeReview(Base):
    __tablename__ = "trade_reviews"
    __table_args__ = (
        CheckConstraint(
            "verdict IN ('good','neutral','bad')", name="review_trade_reviews_verdict"
        ),
        CheckConstraint(
            "review_type IN ('daily','weekly','monthly','manual')",
            name="review_trade_reviews_review_type",
        ),
        Index("ix_review_trade_reviews_trade_type", "trade_id", "review_type"),
        Index("ix_review_trade_reviews_review_date", "review_date"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_id: Mapped[int] = mapped_column(
        ForeignKey("review.trades.id", ondelete="CASCADE"), nullable=False
    )
    review_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    price_at_review: Mapped[float | None] = mapped_column(Numeric(20, 4))
    pnl_pct: Mapped[float | None] = mapped_column(Numeric(8, 4))
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)
    review_type: Mapped[str] = mapped_column(Text, nullable=False, default="daily")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# review.pending_snapshots — unfilled order monitoring
# ---------------------------------------------------------------------------
class PendingSnapshot(Base):
    __tablename__ = "pending_snapshots"
    __table_args__ = (
        CheckConstraint("side IN ('buy','sell')", name="review_pending_side"),
        CheckConstraint(
            "resolved_as IN ('pending','filled','cancelled','expired')",
            name="review_pending_resolved_as",
        ),
        Index("ix_review_pending_resolved_date", "resolved_as", "snapshot_date"),
        Index(
            "ix_review_pending_account_order_date",
            "account",
            "order_id",
            "snapshot_date",
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    snapshot_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[InstrumentType] = mapped_column(
        Enum(InstrumentType, name="instrument_type", create_type=False), nullable=False
    )
    side: Mapped[str] = mapped_column(Text, nullable=False)
    order_price: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False)
    quantity: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    current_price: Mapped[float | None] = mapped_column(Numeric(20, 4))
    gap_pct: Mapped[float | None] = mapped_column(Numeric(8, 4))
    days_pending: Mapped[int | None] = mapped_column(Integer)
    account: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[str | None] = mapped_column(Text)
    resolved_as: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# review.kis_mock_order_ledger — KIS official-mock execution records (ROB-37)
# Fully isolated from live review.trades / TradeJournal paths.
# ---------------------------------------------------------------------------
class KISMockOrderLedger(Base):
    __tablename__ = "kis_mock_order_ledger"
    __table_args__ = (
        UniqueConstraint("order_no", name="uq_kis_mock_ledger_order_no"),
        CheckConstraint("side IN ('buy','sell')", name="kis_mock_ledger_side"),
        CheckConstraint("currency IN ('KRW','USD')", name="kis_mock_ledger_currency"),
        CheckConstraint(
            "account_mode = 'kis_mock'", name="kis_mock_ledger_account_mode_kis_mock"
        ),
        CheckConstraint("broker = 'kis'", name="kis_mock_ledger_broker_kis"),
        CheckConstraint(
            "status IN ('accepted','rejected','unknown')",
            name="kis_mock_ledger_status_allowed",
        ),
        CheckConstraint(
            "lifecycle_state IN ("
            "'planned','previewed','submitted','accepted','pending','fill',"
            "'reconciled','stale','failed','anomaly','cancelled','expired'"
            ")",
            name="kis_mock_ledger_lifecycle_state_allowed",
        ),
        Index("ix_kis_mock_ledger_trade_date", "trade_date"),
        Index("ix_kis_mock_ledger_symbol", "symbol"),
        Index("ix_kis_mock_ledger_lifecycle_state", "lifecycle_state"),
        Index("ix_kis_mock_ledger_correlation_id", "correlation_id"),
        Index("ix_kis_mock_ledger_report_item_uuid", "report_item_uuid"),
        Index(
            "ix_kis_mock_ledger_mirror_cohort_created", "mirror_cohort", "created_at"
        ),
        Index(
            "ux_kis_mock_mirror_report_item_once",
            "mirror_cohort",
            "report_item_uuid",
            unique=True,
            postgresql_where=text(
                "mirror_cohort = 'mock_counterfactual' AND report_item_uuid IS NOT NULL"
            ),
        ),
        CheckConstraint(
            "mirror_cohort IS NULL OR mirror_cohort IN ('mock_counterfactual')",
            name="ck_kis_mock_ledger_mirror_cohort",
        ),
        CheckConstraint(
            "mirror_source_bucket IS NULL OR mirror_source_bucket IN "
            "('place_original','watch_trigger','deferred_min_rung')",
            name="ck_kis_mock_ledger_mirror_source_bucket",
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[InstrumentType] = mapped_column(
        Enum(InstrumentType, name="instrument_type", create_type=False), nullable=False
    )
    side: Mapped[str] = mapped_column(Text, nullable=False)
    order_type: Mapped[str] = mapped_column(Text, nullable=False, default="limit")
    quantity: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    price: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False)
    amount: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0)
    fee: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False, default=0)
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="KRW")

    order_no: Mapped[str | None] = mapped_column(Text)
    order_time: Mapped[str | None] = mapped_column(Text)
    krx_fwdg_ord_orgno: Mapped[str | None] = mapped_column(Text)

    account_mode: Mapped[str] = mapped_column(Text, nullable=False, default="kis_mock")
    broker: Mapped[str] = mapped_column(Text, nullable=False, default="kis")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="unknown")
    response_code: Mapped[str | None] = mapped_column(Text)
    response_message: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict | None] = mapped_column(JSONB)
    # Bounded, non-evidence execution telemetry.  This is separate from the
    # broker response so latency attribution cannot be mistaken for broker
    # evidence during reconciliation.
    extra_metadata: Mapped[dict | None] = mapped_column(JSONB)

    reason: Mapped[str | None] = mapped_column(Text)
    thesis: Mapped[str | None] = mapped_column(Text)
    strategy: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)

    # ROB-102 lifecycle columns
    lifecycle_state: Mapped[str] = mapped_column(
        Text, nullable=False, default="anomaly"
    )
    holdings_baseline_qty: Mapped[float | None] = mapped_column(Numeric(20, 8))
    reconcile_attempts: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    last_reconcile_detail: Mapped[dict | None] = mapped_column(JSONB)

    # ROB-321 round-trip scalping columns (additive, nullable). A buy/sell
    # round trip shares one correlation_id; the exit leg carries exit_reason +
    # gross/net PnL once paired from execution evidence.
    correlation_id: Mapped[str | None] = mapped_column(Text)
    scalping_role: Mapped[str | None] = mapped_column(Text)  # 'entry' | 'exit'
    exit_reason: Mapped[str | None] = mapped_column(
        Text
    )  # stop_loss|take_profit|time_stop
    gross_pnl: Mapped[float | None] = mapped_column(Numeric(20, 4))
    net_pnl: Mapped[float | None] = mapped_column(Numeric(20, 4))

    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    mirror_cohort: Mapped[str | None] = mapped_column(Text)
    mirror_source_bucket: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class KISMockSignalLedger(Base):
    """Durable pre-submit signal record for the kis_mock lane.

    Written BEFORE the broker send, never after: the row is the proof that a
    decision was made and *what strategy owns it*. ``correlation_id`` is the
    single key that joins this row to ``review.kis_mock_order_ledger`` and to
    every downstream lifecycle event.

    Why this table exists at all: ``kis_mock_order_ledger.correlation_id`` and
    ``.strategy`` are nullable (ROB-321/ROB-730 added them additively), and the
    native place path minted the correlation id *after* the broker responded.
    An order that was sent but whose ledger write was lost therefore carried no
    attribution anywhere — the ROB-1093 failure mode, where a nullable column
    meant "passes without being filled in" rather than "may be filled in".

    Signals that never become orders are recorded too (``decision='no_order'``).
    Counting only the signals that produced orders skews the denominator of any
    hit-rate/attribution measurement, so suppression is first-class evidence.
    """

    __tablename__ = "kis_mock_signal_ledger"
    __table_args__ = (
        UniqueConstraint(
            "correlation_id", name="uq_kis_mock_signal_ledger_correlation_id"
        ),
        CheckConstraint(
            "account_mode = 'kis_mock'", name="ck_kis_mock_signal_account_mode"
        ),
        CheckConstraint(
            "decision IN ('order','no_order')", name="ck_kis_mock_signal_decision"
        ),
        CheckConstraint(
            "outcome_state IN ('recorded','submitted','suppressed','failed')",
            name="ck_kis_mock_signal_outcome_state",
        ),
        CheckConstraint(
            "side IS NULL OR side IN ('buy','sell')", name="ck_kis_mock_signal_side"
        ),
        # The whole point of the table: attribution can never be blank. Unlike a
        # nullable column, a blank-rejecting CHECK makes "unattributed" an
        # insert-time error rather than a silent NULL discovered months later.
        CheckConstraint(
            "length(btrim(strategy)) > 0", name="ck_kis_mock_signal_strategy_nonblank"
        ),
        CheckConstraint(
            "length(btrim(signal_source)) > 0",
            name="ck_kis_mock_signal_source_nonblank",
        ),
        CheckConstraint(
            "length(btrim(correlation_id)) > 0",
            name="ck_kis_mock_signal_correlation_nonblank",
        ),
        Index("ix_kis_mock_signal_kst_date", "kst_date"),
        Index("ix_kis_mock_signal_strategy", "strategy"),
        Index("ix_kis_mock_signal_symbol", "symbol"),
        Index("ix_kis_mock_signal_outcome_state", "outcome_state"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    signal_source: Mapped[str] = mapped_column(Text, nullable=False)
    account_mode: Mapped[str] = mapped_column(Text, nullable=False, default="kis_mock")

    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(Text)
    intended_quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    intended_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))

    decision: Mapped[str] = mapped_column(Text, nullable=False)
    outcome_state: Mapped[str] = mapped_column(Text, nullable=False, default="recorded")
    suppressed_reason: Mapped[str | None] = mapped_column(Text)

    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    detail: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    kst_date: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


#: #1250 — the four kis_mock ledger rows named by operator decision Q-46.
KIS_MOCK_INFERENCE_EXPIRY_LEDGER_IDS_SQL = "ledger_id IN (63, 64, 66, 80)"


class KISMockInferenceExpiryEvent(Base):
    """#1250 — append-only audit of the Q-46 ``expired[inference]`` close.

    One row per closed ``review.kis_mock_order_ledger`` row (``ledger_id``
    UNIQUE, so a row is closed once), grouped by ``batch_id``. The DB rejects
    UPDATE/DELETE/TRUNCATE on this table, and a CHECK confines it to the four
    ledger ids of the decision. No foreign key, so the audit survives any later
    ledger maintenance.
    """

    __tablename__ = "kis_mock_inference_expiry_events"
    __table_args__ = (
        UniqueConstraint("ledger_id", name="uq_kis_mock_inference_expiry_ledger"),
        CheckConstraint(KIS_MOCK_INFERENCE_EXPIRY_LEDGER_IDS_SQL, name="ledger_id"),
        CheckConstraint("action = 'expire_inference'", name="action"),
        CheckConstraint("operator_decision_ref = 'Q-46'", name="decision_ref"),
        CheckConstraint("after_state = 'expired'", name="after_state"),
        CheckConstraint("before_state IN ('accepted', 'pending')", name="before_state"),
        CheckConstraint("btrim(reason) <> ''", name="reason_nonblank"),
        CheckConstraint("btrim(actor) <> ''", name="actor_nonblank"),
        Index("ix_kis_mock_inference_expiry_events_batch", "batch_id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    ledger_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    operator_decision_ref: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    before_state: Mapped[str] = mapped_column(Text, nullable=False)
    after_state: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class KISLiveOrderLedger(Base):
    """ROB-395 — KIS live (real-money) order lifecycle ledger.

    Records every accepted/rejected live KR order at SEND time, carrying the
    buy/sell intent. Fills/journals/realized_pnl are NOT booked here; they are
    applied only by kis_live_reconcile_orders from order-id-keyed broker fill
    evidence. Keyed by order_no so multi-order-same-symbol cannot double-book
    (unlike holdings-delta attribution — see ROB-400).
    """

    __tablename__ = "kis_live_order_ledger"
    __table_args__ = (
        UniqueConstraint("order_no", name="uq_kis_live_ledger_order_no"),
        Index("ix_kis_live_ledger_status", "status"),
        Index("ix_kis_live_ledger_symbol", "symbol"),
        Index("ix_kis_live_ledger_report_item_uuid", "report_item_uuid"),
        # ROB-714 — learning-loop provenance spine join index.
        Index("ix_kis_live_ledger_correlation_id", "correlation_id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    order_type: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    fee: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    currency: Mapped[str | None] = mapped_column(Text)

    order_no: Mapped[str | None] = mapped_column(Text)
    order_time: Mapped[str | None] = mapped_column(Text)
    krx_fwdg_ord_orgno: Mapped[str | None] = mapped_column(Text)
    account_mode: Mapped[str] = mapped_column(Text, nullable=False, default="kis_live")
    broker: Mapped[str] = mapped_column(Text, nullable=False, default="kis")

    # send-time status: accepted | rejected ; reconcile updates to
    # filled | partial | pending | cancelled | anomaly
    status: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(Text, nullable=False)
    response_code: Mapped[str | None] = mapped_column(Text)
    response_message: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict | None] = mapped_column(JSONB)

    # buy/sell intent captured at send, consumed by reconcile
    reason: Mapped[str | None] = mapped_column(Text)
    thesis: Mapped[str | None] = mapped_column(Text)
    strategy: Mapped[str | None] = mapped_column(Text)
    target_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    min_hold_days: Mapped[int | None] = mapped_column(SmallInteger)
    notes: Mapped[str | None] = mapped_column(Text)
    exit_reason: Mapped[str | None] = mapped_column(Text)
    exit_intent: Mapped[str | None] = mapped_column(Text)  # ROB-800: 'loss_cut'
    indicators_snapshot: Mapped[dict | None] = mapped_column(JSONB)

    # ROB-473 — audit linkage to the report item that drove this order.
    # send-time, immutable through reconcile; NO FK (mirrors
    # AlpacaPaperOrderLedger.candidate_uuid). nullable: legacy/unlinked → NULL.
    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))

    # ROB-653 P6-B — content approval-hash + local idempotency key (additive).
    approval_hash: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    # ROB-714 — learning-loop provenance spine (send-time mint, immutable).
    # Links this order to its place-time forecast + reconcile-time journal +
    # retrospective. NULL for legacy rows. See app.services.live_correlation.
    correlation_id: Mapped[str | None] = mapped_column(Text)

    # reconcile outcomes
    filled_qty: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    trade_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_id: Mapped[int | None] = mapped_column(BigInteger)
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class LiveOrderLedger(Base):
    """ROB-407 — 제네릭 live (real-money) order lifecycle ledger.

    US/해외(`equity_us`)·crypto(`crypto`) live 주문을 전송 시 accepted-only로 기록한다.
    KISLiveOrderLedger(KR domestic 전용)와 동일 evidence-gated 계약을 따르되,
    broker/market 디스크리미네이터와 시장별 메타(exchange/market_symbol)를 갖는다.
    fill/journal/realized_pnl은 live_reconcile_orders가 broker 체결 증거로만 반영한다.
    """

    __tablename__ = "live_order_ledger"
    __table_args__ = (
        UniqueConstraint(
            "broker", "account_scope", "order_no", name="uq_live_ledger_order"
        ),
        Index("ix_live_ledger_status", "status"),
        Index("ix_live_ledger_market_symbol", "market", "symbol"),
        Index("ix_live_ledger_report_item_uuid", "report_item_uuid"),
        # ROB-714 — learning-loop provenance spine join index.
        Index("ix_live_ledger_correlation_id", "correlation_id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )

    # discriminators / market metadata
    broker: Mapped[str] = mapped_column(Text, nullable=False)  # kis | upbit
    account_scope: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # kis_live | upbit_live
    market: Mapped[str] = mapped_column(Text, nullable=False)  # us | crypto
    symbol: Mapped[str] = mapped_column(Text, nullable=False)  # DB dot-format
    exchange: Mapped[str | None] = mapped_column(Text)  # US: NASD/NYSE/AMEX
    market_symbol: Mapped[str | None] = mapped_column(Text)  # crypto: KRW-BTC

    side: Mapped[str] = mapped_column(Text, nullable=False)  # buy | sell
    order_kind: Mapped[str] = mapped_column(Text, nullable=False)  # market | limit
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    currency: Mapped[str | None] = mapped_column(Text)

    order_no: Mapped[str | None] = mapped_column(Text)  # KIS odno / Upbit uuid
    order_time: Mapped[str | None] = mapped_column(Text)

    # send-time status: accepted | rejected ; reconcile updates to
    # filled | partial | pending | cancelled | anomaly
    status: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(Text, nullable=False)
    response_code: Mapped[str | None] = mapped_column(Text)
    response_message: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict | None] = mapped_column(JSONB)

    # buy/sell intent captured at send, consumed by reconcile
    reason: Mapped[str | None] = mapped_column(Text)
    thesis: Mapped[str | None] = mapped_column(Text)
    strategy: Mapped[str | None] = mapped_column(Text)
    target_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    min_hold_days: Mapped[int | None] = mapped_column(SmallInteger)
    notes: Mapped[str | None] = mapped_column(Text)
    exit_reason: Mapped[str | None] = mapped_column(Text)
    exit_intent: Mapped[str | None] = mapped_column(Text)  # ROB-800: 'loss_cut'
    indicators_snapshot: Mapped[dict | None] = mapped_column(JSONB)

    # ROB-473 — audit linkage to the report item that drove this order (see
    # KISLiveOrderLedger.report_item_uuid). send-time, immutable, no FK.
    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))

    # ROB-653 P6-B — content approval-hash + local idempotency key (additive).
    approval_hash: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    # ROB-714 — learning-loop provenance spine (send-time mint, immutable).
    # Links this order to its place-time forecast + reconcile-time journal +
    # retrospective. NULL for legacy rows. See app.services.live_correlation.
    correlation_id: Mapped[str | None] = mapped_column(Text)

    # ROB-164 defensive-trim approval audit, captured at send so the
    # evidence-gated journal close (reconcile) can still append the
    # defensive-trim note to the closed journal.
    dt_approval_issue_id: Mapped[str | None] = mapped_column(Text)
    dt_requester_agent_id: Mapped[str | None] = mapped_column(Text)
    dt_caller_source: Mapped[str | None] = mapped_column(Text)

    # reconcile outcomes (filled_qty = 이미 booked된 누적 체결량, 델타 멱등용)
    filled_qty: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    trade_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_id: Mapped[int | None] = mapped_column(BigInteger)
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    last_reconcile_detail: Mapped[dict | None] = mapped_column(JSONB)

    buy_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    sell_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    fx_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    security_pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    security_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    total_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    fx_rate_source: Mapped[str | None] = mapped_column(Text)
    fx_pnl_accuracy: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class KISUSInferenceExpiryEvent(Base):
    __tablename__ = "kis_us_inference_expiry_events"
    __table_args__ = (
        UniqueConstraint("ledger_id", name="uq_kis_us_inference_expiry_ledger"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("review.live_order_ledger.id"), nullable=False
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    decision_ref: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    facts: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class OrderSendIntent(Base):
    """ROB-653 P6-B — KIS pre-send reservation for local double-send protection.

    KIS has no broker idempotency field, so a UNIQUE (account_scope,
    idempotency_key) row is inserted immediately before the order POST. A
    same-key insert the same trading day raises IntegrityError → fail-closed.
    Never read by reconcile; purely a send-time guard.
    """

    __tablename__ = "order_send_intents"
    __table_args__ = (
        UniqueConstraint(
            "account_scope",
            "idempotency_key",
            name="uq_order_send_intent_scope_key",
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_scope: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class TossLiveOrderLedger(Base):
    """ROB-538 — Toss live order lifecycle ledger.

    Toss orders are recorded accepted-only at send time. Fills, journals, and
    realized PnL are booked only by toss_reconcile_orders from GET
    /orders/{orderId} evidence.
    """

    __tablename__ = "toss_live_order_ledger"
    __table_args__ = (
        UniqueConstraint("client_order_id", name="uq_toss_live_ledger_client_order_id"),
        UniqueConstraint("broker_order_id", name="uq_toss_live_ledger_broker_order_id"),
        CheckConstraint("broker = 'toss'", name="toss_live_ledger_broker_toss"),
        CheckConstraint(
            "account_mode = 'toss_live'",
            name="toss_live_ledger_account_mode_toss_live",
        ),
        CheckConstraint(
            "operation_kind IN ('place','modify','cancel')",
            name="toss_live_ledger_operation_kind",
        ),
        CheckConstraint("market IN ('kr','us')", name="toss_live_ledger_market"),
        CheckConstraint("side IN ('buy','sell')", name="toss_live_ledger_side"),
        CheckConstraint(
            "order_type IN ('limit','market')", name="toss_live_ledger_order_type"
        ),
        CheckConstraint(
            "status IN ("
            "'accepted','rejected','pending','partial','filled','cancelled',"
            "'replaced','cancel_rejected','replace_rejected','anomaly',"
            "'expired'"
            ")",
            name="toss_live_ledger_status",
        ),
        Index("ix_toss_live_ledger_status", "status"),
        Index("ix_toss_live_ledger_market_symbol", "market", "symbol"),
        Index("ix_toss_live_ledger_broker_status", "broker_status"),
        Index("ix_toss_live_ledger_report_item_uuid", "report_item_uuid"),
        Index("ix_toss_live_ledger_replaced_by", "replaced_by_order_id"),
        # ROB-714 — learning-loop provenance spine join index.
        Index("ix_toss_live_ledger_correlation_id", "correlation_id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )

    broker: Mapped[str] = mapped_column(Text, nullable=False, default="toss")
    account_mode: Mapped[str] = mapped_column(Text, nullable=False, default="toss_live")
    operation_kind: Mapped[str] = mapped_column(Text, nullable=False)

    market: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    order_type: Mapped[str] = mapped_column(Text, nullable=False)
    time_in_force: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    order_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    currency: Mapped[str | None] = mapped_column(Text)

    client_order_id: Mapped[str] = mapped_column(Text, nullable=False)
    broker_order_id: Mapped[str | None] = mapped_column(Text)
    original_order_id: Mapped[str | None] = mapped_column(Text)
    replaced_by_order_id: Mapped[str | None] = mapped_column(Text)

    status: Mapped[str] = mapped_column(Text, nullable=False)
    broker_status: Mapped[str | None] = mapped_column(Text)
    response_code: Mapped[str | None] = mapped_column(Text)
    response_message: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict | None] = mapped_column(JSONB)
    requires_manual_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    manual_review_reason: Mapped[str | None] = mapped_column(Text)
    last_reconcile_error: Mapped[dict | None] = mapped_column(JSONB)

    reason: Mapped[str | None] = mapped_column(Text)
    thesis: Mapped[str | None] = mapped_column(Text)
    strategy: Mapped[str | None] = mapped_column(Text)
    target_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    min_hold_days: Mapped[int | None] = mapped_column(SmallInteger)
    notes: Mapped[str | None] = mapped_column(Text)
    exit_intent: Mapped[str | None] = mapped_column(Text)
    exit_reason: Mapped[str | None] = mapped_column(Text)
    retrospective_id: Mapped[int | None] = mapped_column(BigInteger)
    approval_issue_id: Mapped[str | None] = mapped_column(Text)
    indicators_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    approval_hash: Mapped[str | None] = mapped_column(Text)
    # ROB-714 — learning-loop provenance spine (send-time mint, immutable).
    # Links this order to its place-time forecast + reconcile-time journal +
    # retrospective. NULL for legacy rows. See app.services.live_correlation.
    correlation_id: Mapped[str | None] = mapped_column(Text)

    filled_qty: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    commission: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    tax: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    settlement_date: Mapped[date | None] = mapped_column(Date)
    trade_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_id: Mapped[int | None] = mapped_column(BigInteger)
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    # ROB-691 — broker DAY-expiry timestamp (Toss canceledAt), populated only
    # when broker evidence classifies the order as expired.
    expired_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    buy_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    sell_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    fx_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    security_pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    security_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    total_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    fx_rate_source: Mapped[str | None] = mapped_column(Text)
    fx_pnl_accuracy: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


#: hk 4703 (3797 T-P1) — Kiwoom mock lifecycle vocabulary. ``uncertain`` is
#: the send-outcome-unknown state (design §2.2); ``anomaly`` and
#: ``requires_manual_review`` are the reconcile escalation states.
KIWOOM_MOCK_ORDER_STATUSES = (
    "accepted",
    "rejected",
    "pending",
    "partial",
    "filled",
    "cancelled",
    "expired",
    "replaced",
    "uncertain",
    "anomaly",
    "requires_manual_review",
)
#: Statuses after which a modify/cancel row no longer blocks a competing
#: correction or cancel on the same original order.
KIWOOM_MOCK_TERMINAL_STATUSES = (
    "rejected",
    "filled",
    "cancelled",
    "expired",
    "replaced",
)
_KIWOOM_MOCK_OPEN_OPERATION_WHERE = (
    "operation_kind IN ('modify','cancel') AND status NOT IN ("
    + ", ".join(f"'{s}'" for s in KIWOOM_MOCK_TERMINAL_STATUSES)
    + ")"
)


class KiwoomMockOrderLedger(Base):
    """hk 4703 — Kiwoom mock order lifecycle ledger (schema only).

    Design: docs/design/3797-kiwoom-mock-ledger.md §2.1. KR (``kiwoom_mock``)
    and US (``kiwoom_mock_us``) mock orders share this table; ``market``,
    ``account_mode`` and ``currency`` are CHECK-bound to agree. ``client_order_id``
    is the issued idempotency key (the broker body carries no client field).
    No writer exists yet; T-P2 owns the service and send-path wiring.

    CHECK constraints use short names here; the naming convention prefixes them
    with ``ck_<table>_``, which is the spelling migration
    20261115_hk4703_kiwoom_ledger pins with ``op.f``.
    """

    __tablename__ = "kiwoom_mock_order_ledger"
    __table_args__ = (
        UniqueConstraint(
            "client_order_id", name="uq_kiwoom_mock_order_ledger_client_order_id"
        ),
        UniqueConstraint(
            "account_mode",
            "trading_day",
            "broker_order_id",
            name="uq_kiwoom_mock_order_ledger_account_day_broker_order",
        ),
        CheckConstraint("broker = 'kiwoom'", name="broker"),
        CheckConstraint(
            "account_mode IN ('kiwoom_mock','kiwoom_mock_us')",
            name="account_mode",
        ),
        CheckConstraint("market IN ('kr','us')", name="market"),
        CheckConstraint(
            "instrument_type IN ('equity_kr','equity_us')",
            name="instrument_type",
        ),
        CheckConstraint("currency IN ('KRW','USD')", name="currency"),
        # market, account_mode, instrument_type and currency must describe one
        # account: a KR mock row cannot carry a US instrument or USD currency.
        CheckConstraint(
            "(account_mode = 'kiwoom_mock' AND market = 'kr' "
            "AND instrument_type = 'equity_kr' AND currency = 'KRW') "
            "OR (account_mode = 'kiwoom_mock_us' AND market = 'us' "
            "AND instrument_type = 'equity_us' AND currency = 'USD')",
            name="account_market_currency",
        ),
        CheckConstraint(
            "operation_kind IN ('place','modify','cancel')",
            name="operation_kind",
        ),
        CheckConstraint("side IS NULL OR side IN ('buy','sell')", name="side"),
        CheckConstraint(
            "order_type IS NULL OR order_type IN ('limit','market')",
            name="order_type",
        ),
        CheckConstraint(
            "market <> 'kr' OR order_type IS NULL OR order_type = 'limit'",
            name="kr_limit_only",
        ),
        CheckConstraint(
            "status IN ("
            + ", ".join(f"'{s}'" for s in KIWOOM_MOCK_ORDER_STATUSES)
            + ")",
            name="status",
        ),
        CheckConstraint(
            "status <> 'accepted' OR broker_order_id IS NOT NULL",
            name="accepted_has_broker_order_id",
        ),
        # NULLs are distinct in the unique index below, so a modify/cancel
        # without its original order id must be refused here.
        CheckConstraint(
            "operation_kind = 'place' OR original_order_id IS NOT NULL",
            name="original_required_for_correction",
        ),
        Index("ix_kiwoom_mock_order_ledger_status", "status"),
        Index("ix_kiwoom_mock_order_ledger_market_symbol", "market", "symbol"),
        Index("ix_kiwoom_mock_order_ledger_report_item_uuid", "report_item_uuid"),
        Index(
            "uq_kiwoom_mock_order_ledger_open_operation",
            "account_mode",
            "trading_day",
            "original_order_id",
            unique=True,
            postgresql_where=text(_KIWOOM_MOCK_OPEN_OPERATION_WHERE),
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trade_date: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    trading_day: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    raw_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str | None] = mapped_column(Text)
    order_type: Mapped[str | None] = mapped_column(Text)
    operation_kind: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    currency: Mapped[str] = mapped_column(Text, nullable=False)

    client_order_id: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    approval_hash: Mapped[str | None] = mapped_column(Text)
    correlation_id: Mapped[str | None] = mapped_column(Text)
    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    broker_order_id: Mapped[str | None] = mapped_column(Text)
    original_order_id: Mapped[str | None] = mapped_column(Text)

    account_mode: Mapped[str] = mapped_column(Text, nullable=False)
    broker: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle_state: Mapped[str | None] = mapped_column(Text)
    response_code: Mapped[str | None] = mapped_column(Text)
    response_message: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict | None] = mapped_column(JSONB)

    filled_qty: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    fee: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    trade_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_id: Mapped[int | None] = mapped_column(BigInteger)
    reconcile_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    last_reconcile_detail: Mapped[dict | None] = mapped_column(JSONB)
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    strategy: Mapped[str | None] = mapped_column(Text)
    thesis: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    exit_intent: Mapped[str | None] = mapped_column(Text)
    exit_reason: Mapped[str | None] = mapped_column(Text)
    indicators_snapshot: Mapped[dict | None] = mapped_column(JSONB)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class KiwoomMockSignalLedger(Base):
    """hk 4703 — Kiwoom mock pre-submit signal (attribution) ledger.

    Copy of ``KISMockSignalLedger`` for the Kiwoom mock accounts (design §2.4).
    The row is written before any broker send, so ``strategy`` and
    ``signal_source`` are blank-rejected at insert time. Unlike the KIS copy,
    ``account_mode`` has no default: a US row must never be attributed to the KR
    account by omission.
    """

    __tablename__ = "kiwoom_mock_signal_ledger"
    __table_args__ = (
        UniqueConstraint(
            "correlation_id", name="uq_kiwoom_mock_signal_ledger_correlation_id"
        ),
        CheckConstraint(
            "account_mode IN ('kiwoom_mock','kiwoom_mock_us')",
            name="account_mode",
        ),
        CheckConstraint("decision IN ('order','no_order')", name="decision"),
        CheckConstraint(
            "outcome_state IN ('recorded','submitted','suppressed','failed')",
            name="outcome_state",
        ),
        CheckConstraint("side IS NULL OR side IN ('buy','sell')", name="side"),
        CheckConstraint("length(btrim(strategy)) > 0", name="strategy_nonblank"),
        CheckConstraint("length(btrim(signal_source)) > 0", name="source_nonblank"),
        CheckConstraint(
            "length(btrim(correlation_id)) > 0", name="correlation_nonblank"
        ),
        Index("ix_kiwoom_mock_signal_ledger_kst_date", "kst_date"),
        Index("ix_kiwoom_mock_signal_ledger_strategy", "strategy"),
        Index("ix_kiwoom_mock_signal_ledger_symbol", "symbol"),
        Index("ix_kiwoom_mock_signal_ledger_outcome_state", "outcome_state"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    signal_source: Mapped[str] = mapped_column(Text, nullable=False)
    account_mode: Mapped[str] = mapped_column(Text, nullable=False)

    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(Text)
    intended_quantity: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    intended_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))

    decision: Mapped[str] = mapped_column(Text, nullable=False)
    outcome_state: Mapped[str] = mapped_column(Text, nullable=False, default="recorded")
    suppressed_reason: Mapped[str | None] = mapped_column(Text)

    report_item_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    detail: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    kst_date: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TossFillPollState(Base):
    """ROB-757 state for Toss REST fill polling.

    One row per scan scope. The cursor is intentionally a timestamp, not Toss's
    opaque page cursor, because Toss cursors are page-local and not stable across
    scheduled runs.
    """

    __tablename__ = "toss_fill_poll_state"
    __table_args__ = ({"schema": "review"},)

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    last_success_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    last_error: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


# ---------------------------------------------------------------------------
# review.alpaca_paper_order_ledger — Alpaca Paper execution lifecycle ledger (ROB-84/ROB-90)
# Records plan → preview → validation → submit → fill → position → close → final reconcile.
# Fully isolated from live trade paths and review.trades.
# All writes must go through AlpacaPaperLedgerService. No direct SQL writes.
# ---------------------------------------------------------------------------
class AlpacaPaperOrderLedger(Base):
    __tablename__ = "alpaca_paper_order_ledger"
    __table_args__ = (
        # ROB-90: partial unique indexes replace the old single-column unique constraint.
        # Non-validation records are unique by (client_order_id, record_kind).
        Index(
            "uq_alpaca_paper_ledger_client_order_kind",
            "client_order_id",
            "record_kind",
            unique=True,
            postgresql_where=text("validation_attempt_no IS NULL"),
        ),
        # Validation attempts are unique by (correlation_id, side, attempt_no).
        Index(
            "uq_alpaca_paper_ledger_validation_attempt",
            "lifecycle_correlation_id",
            "side",
            "validation_attempt_no",
            unique=True,
            postgresql_where=text("record_kind = 'validation_attempt'"),
        ),
        CheckConstraint("broker = 'alpaca'", name="alpaca_paper_ledger_broker"),
        CheckConstraint(
            "account_mode IN ('alpaca_paper','alpaca_paper_lab','alpaca_paper_crypto')",
            name="alpaca_paper_ledger_account_mode",
        ),
        CheckConstraint(
            "lifecycle_state IN ("
            "'planned','previewed','validated','submitted','filled',"
            "'position_reconciled','sell_validated','closed','final_reconciled','anomaly',"
            "'stale_preview_cleanup_required','canceled'"
            ")",
            name="alpaca_paper_ledger_lifecycle_state",
        ),
        CheckConstraint("side IN ('buy','sell')", name="alpaca_paper_ledger_side"),
        CheckConstraint(
            "order_type IN ('limit','market')", name="alpaca_paper_ledger_order_type"
        ),
        CheckConstraint(
            "currency IN ('USD','KRW')", name="alpaca_paper_ledger_currency"
        ),
        CheckConstraint(
            "record_kind IN ('plan','preview','validation_attempt','execution','reconcile','anomaly')",
            name="alpaca_paper_ledger_record_kind",
        ),
        CheckConstraint(
            "validation_outcome IN ('passed','failed','skipped','n_a')",
            name="alpaca_paper_ledger_validation_outcome",
        ),
        CheckConstraint(
            "leg_role IS NULL OR leg_role IN ('buy','sell','roundtrip')",
            name="alpaca_paper_ledger_leg_role",
        ),
        CheckConstraint(
            "fee_evidence_reason IS NULL OR fee_evidence_reason IN ("
            "'fee_activity_missing','fee_activity_unreadable','fee_activity_order_mismatch',"
            "'fee_activity_symbol_mismatch','fee_activity_type_unknown','fee_currency_ambiguous',"
            "'fee_fill_set_incomplete','fee_activity_coverage_incomplete',"
            "'broker_order_id_missing',"
            "'fee_exceeds_filled_quantity',"
            "'fee_activity_unattributable','fee_pending_eod')",
            name="alpaca_paper_ledger_fee_evidence_reason",
        ),
        CheckConstraint(
            "settlement_status IN ('pending','settled','failed','n_a')",
            name="alpaca_paper_ledger_settlement_status",
        ),
        Index("ix_alpaca_paper_ledger_broker_order_id", "broker_order_id"),
        Index("ix_alpaca_paper_ledger_lifecycle_state", "lifecycle_state"),
        Index("ix_alpaca_paper_ledger_created_at", "created_at"),
        Index("ix_alpaca_paper_ledger_terminalized_at", "terminalized_at"),
        Index("ix_alpaca_paper_ledger_candidate_uuid", "candidate_uuid"),
        Index(
            "ix_alpaca_paper_ledger_briefing_run_uuid",
            "briefing_artifact_run_uuid",
        ),
        Index("ix_alpaca_paper_ledger_execution_symbol", "execution_symbol"),
        Index("ix_alpaca_paper_ledger_correlation_id", "lifecycle_correlation_id"),
        Index("ix_alpaca_paper_ledger_record_kind", "record_kind"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)

    # Correlation key (per order leg)
    client_order_id: Mapped[str] = mapped_column(Text, nullable=False)

    # ROB-90: cross-leg correlation — buy and sell legs share this value.
    # Defaults to client_order_id for backwards compatibility.
    lifecycle_correlation_id: Mapped[str] = mapped_column(Text, nullable=False)

    # ROB-90: record type — distinguishes plan/preview/validation/execution/reconcile rows.
    record_kind: Mapped[str] = mapped_column(Text, nullable=False, default="execution")

    # Broker/mode identity — pinned, never live
    broker: Mapped[str] = mapped_column(Text, nullable=False, default="alpaca")
    account_mode: Mapped[str] = mapped_column(
        Text, nullable=False, default="alpaca_paper"
    )

    # Application lifecycle state (ROB-90 canonical)
    lifecycle_state: Mapped[str] = mapped_column(Text, nullable=False)

    # ROB-954: first transition into a retrospective-terminal lifecycle state.
    # Nullable for pre-migration rows and every still-open row; unlike updated_at,
    # this has no onupdate hook and metadata-only writes must never move it.
    terminalized_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    # ROB-90: buy/sell leg role — separate from broker `side` (order direction).
    leg_role: Mapped[str | None] = mapped_column(Text)

    # ROB-90: validation attempt tracking
    validation_attempt_no: Mapped[int | None] = mapped_column(SmallInteger)
    validation_outcome: Mapped[str | None] = mapped_column(Text)

    # ROB-90: confirm flag — false=validation-only, true=executed, null=plan/preview
    confirm_flag: Mapped[bool | None] = mapped_column(Boolean)

    # ROB-90: fee/settlement
    fee_amount: Mapped[float | None] = mapped_column(Numeric(38, 18))
    fee_currency: Mapped[str | None] = mapped_column(Text)
    fee_evidence_reason: Mapped[str | None] = mapped_column(Text)
    net_received_qty: Mapped[Decimal | None] = mapped_column(Numeric(38, 18))
    settlement_status: Mapped[str | None] = mapped_column(Text)
    settlement_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    # ROB-90: signed quantity effect (buy positive, sell negative, preview/validation null)
    qty_delta: Mapped[Decimal | None] = mapped_column(Numeric(38, 18))

    # Signal provenance (kept separate from execution)
    signal_symbol: Mapped[str | None] = mapped_column(Text)
    signal_venue: Mapped[str | None] = mapped_column(Text)
    # Strategy ownership is optional for legacy rows, but available for new
    # canonical routing so fills can be attributed without using account NAV.
    strategy_key: Mapped[str | None] = mapped_column(Text)

    # Execution venue/symbol
    execution_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    execution_venue: Mapped[str] = mapped_column(Text, nullable=False)
    execution_asset_class: Mapped[str | None] = mapped_column(Text)

    # Instrument
    instrument_type: Mapped[InstrumentType] = mapped_column(
        Enum(InstrumentType, name="instrument_type", create_type=False),
        nullable=False,
    )

    # Order parameters
    side: Mapped[str] = mapped_column(Text, nullable=False)
    order_type: Mapped[str] = mapped_column(Text, nullable=False, default="limit")
    time_in_force: Mapped[str | None] = mapped_column(Text)
    requested_qty: Mapped[Decimal | None] = mapped_column(Numeric(38, 18))
    requested_notional: Mapped[float | None] = mapped_column(Numeric(20, 4))
    requested_price: Mapped[Decimal | None] = mapped_column(Numeric(38, 18))
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="USD")

    # Sanitized event payloads
    preview_payload: Mapped[dict | None] = mapped_column(JSONB)
    validation_summary: Mapped[dict | None] = mapped_column(JSONB)

    # Broker order fields
    broker_order_id: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    order_status: Mapped[str | None] = mapped_column(Text)
    filled_qty: Mapped[Decimal | None] = mapped_column(Numeric(38, 18))
    filled_avg_price: Mapped[Decimal | None] = mapped_column(Numeric(38, 18))

    # Cancel tracking
    cancel_status: Mapped[str | None] = mapped_column(Text)
    canceled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    # Position snapshot — null=not checked; {qty,avg_entry_price,fetched_at}=checked
    position_snapshot: Mapped[dict | None] = mapped_column(JSONB)

    # Reconcile
    reconcile_status: Mapped[str | None] = mapped_column(Text)
    reconciled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    # Approval provenance (no FK; artifact is transient)
    briefing_artifact_run_uuid: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True)
    )
    briefing_artifact_status: Mapped[str | None] = mapped_column(Text)
    qa_evaluator_status: Mapped[str | None] = mapped_column(Text)
    approval_bridge_generated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True)
    )
    approval_bridge_status: Mapped[str | None] = mapped_column(Text)
    candidate_uuid: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))

    # Workflow context
    workflow_stage: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str | None] = mapped_column(Text)

    # Accumulated sanitized event map keyed by event type
    raw_responses: Mapped[dict | None] = mapped_column(JSONB)

    # Operator notes
    notes: Mapped[str | None] = mapped_column(Text)
    error_summary: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class WatchOrderIntentLedger(Base):
    """ROB-402 — watch-sourced order intent (kis_mock only). Audit of the
    auto-execute decision; the actual order lives in KISMockOrderLedger linked
    by correlation_id. Mirrors migration daf4130b13ce."""

    __tablename__ = "watch_order_intent_ledger"
    __table_args__ = (
        UniqueConstraint("correlation_id", name="uq_watch_intent_correlation_id"),
        CheckConstraint(
            "lifecycle_state IN ('previewed','failed')",
            name="watch_intent_ledger_lifecycle_state",
        ),
        CheckConstraint("side IN ('buy','sell')", name="watch_intent_ledger_side"),
        CheckConstraint(
            "account_mode = 'kis_mock'", name="watch_intent_ledger_account_mode"
        ),
        CheckConstraint(
            "execution_source = 'watch'", name="watch_intent_ledger_execution_source"
        ),
        CheckConstraint(
            "currency IS NULL OR currency IN ('KRW','USD')",
            name="watch_intent_ledger_currency",
        ),
        Index("ix_watch_intent_kst_date", "kst_date"),
        Index("ix_watch_intent_market_symbol", "market", "symbol"),
        Index("ix_watch_intent_state_created_at", "lifecycle_state", "created_at"),
        Index(
            "uq_watch_intent_previewed_idempotency",
            "idempotency_key",
            unique=True,
            postgresql_where=text("lifecycle_state = 'previewed'"),
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    target_kind: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    condition_type: Mapped[str] = mapped_column(Text, nullable=False)
    threshold: Mapped[float] = mapped_column(Numeric(18, 8), nullable=False)
    threshold_key: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    account_mode: Mapped[str] = mapped_column(Text, nullable=False)
    execution_source: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[float | None] = mapped_column(Numeric(18, 8))
    limit_price: Mapped[float | None] = mapped_column(Numeric(18, 8))
    notional: Mapped[float | None] = mapped_column(Numeric(18, 8))
    currency: Mapped[str | None] = mapped_column(Text)
    notional_krw_input: Mapped[float | None] = mapped_column(Numeric(18, 2))
    max_notional_krw: Mapped[float | None] = mapped_column(Numeric(18, 2))
    notional_krw_evaluated: Mapped[float | None] = mapped_column(Numeric(18, 2))
    fx_usd_krw_used: Mapped[float | None] = mapped_column(Numeric(18, 4))
    approval_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    execution_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    blocking_reasons: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    blocked_by: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    preview_line: Mapped[dict] = mapped_column(JSONB, nullable=False)
    triggered_value: Mapped[float | None] = mapped_column(Numeric(18, 8))
    kst_date: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class TradeJournalReview(Base):
    """ROB-405 Slice B — verdict (good/neutral/bad) for a trade_journal.

    Separate from TradeReview (which FKs review.trades). auto verdicts come from
    pnl_pct thresholds on closed mock journals; manual verdicts are overrides.
    """

    __tablename__ = "trade_journal_reviews"
    __table_args__ = (
        CheckConstraint(
            "verdict IN ('good','neutral','bad')",
            name="ck_trade_journal_reviews_verdict",
        ),
        CheckConstraint(
            "verdict_source IN ('auto','manual')",
            name="ck_trade_journal_reviews_source",
        ),
        Index("ix_trade_journal_reviews_journal_id", "journal_id"),
        Index(
            "uq_trade_journal_reviews_auto",
            "journal_id",
            unique=True,
            postgresql_where=text("verdict_source = 'auto'"),
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    journal_id: Mapped[int] = mapped_column(
        ForeignKey("review.trade_journals.id", ondelete="CASCADE"), nullable=False
    )
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    verdict_source: Mapped[str] = mapped_column(Text, nullable=False)
    pnl_pct: Mapped[float | None] = mapped_column(Numeric(8, 4))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class TradeJournalCounterfactual(Base):
    """ROB-405 Slice C — trigger vs actual fill vs no-action price for a
    watch-driven mock roundtrip. Quantifies the rule's effect. One row per
    correlation_id (idempotent)."""

    __tablename__ = "trade_journal_counterfactuals"
    __table_args__ = (
        UniqueConstraint(
            "correlation_id", name="uq_trade_journal_counterfactuals_correlation_id"
        ),
        Index("ix_trade_journal_counterfactuals_journal_id", "journal_id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    journal_id: Mapped[int] = mapped_column(
        ForeignKey("review.trade_journals.id", ondelete="CASCADE"), nullable=False
    )
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    trigger_price: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    triggered_value: Mapped[float | None] = mapped_column(Numeric(20, 8))
    actual_fill_price: Mapped[float | None] = mapped_column(Numeric(20, 8))
    no_action_price: Mapped[float | None] = mapped_column(Numeric(20, 8))
    no_action_as_of: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    fill_vs_trigger_pct: Mapped[float | None] = mapped_column(Numeric(10, 4))
    no_action_vs_fill_pct: Mapped[float | None] = mapped_column(Numeric(10, 4))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )


class TradeRetrospective(Base):
    """ROB-474 — structured trade retrospective (outcome + lesson + next strategy).

    Journal-side typed home for retro outcome so investment_report_items keeps its
    'no execution state on items' invariant. correlation_id is the idempotency key
    (NULL => ad-hoc append; set => upsert). journal_id uses SET NULL: a retro is a
    durable learning record that should survive journal deletion (deliberate
    deviation from the CASCADE used by sibling review tables).
    """

    __tablename__ = "trade_retrospectives"
    __table_args__ = (
        UniqueConstraint(
            "correlation_id",
            "account_mode",
            name="uq_trade_retrospectives_correlation_account",
        ),
        CheckConstraint(
            "account_mode IN ('kis_mock','kiwoom_mock','kis_live','toss_live',"
            "'alpaca_paper','alpaca_paper_lab','alpaca_paper_crypto','upbit_live','paper')",
            name="account_mode",
        ),
        CheckConstraint(
            "outcome IN ('filled','partially_filled','unfilled','rejected','cancelled')",
            name="ck_trade_retrospectives_outcome",
        ),
        CheckConstraint(
            "side IS NULL OR side IN ('buy','sell')",
            name="ck_trade_retrospectives_side",
        ),
        CheckConstraint(
            "realized_pnl_currency IS NULL OR realized_pnl_currency IN ('KRW','USD')",
            name="ck_trade_retrospectives_currency",
        ),
        CheckConstraint(
            "realized_pnl_source IS NULL OR "
            "realized_pnl_source IN ('caller_supplied','derived_from_journal')",
            name="ck_trade_retrospectives_pnl_source",
        ),
        # ROB-647 — postmortem structuring. trigger_type is deliberately
        # separate from outcome (expired collapses to cancelled at the outcome
        # layer; see kis_live_ledger.py). Kept in lock-step with
        # app/schemas/trade_retrospective.py VALID_TRIGGER_TYPES.
        CheckConstraint(
            "trigger_type IS NULL OR trigger_type IN ("
            "'fill','partial_fill','rejected_order','cancelled','expired',"
            "'thesis_change','policy_violation','stale_evidence','guardrail_block','stop_loss'"
            ")",
            name="ck_trade_retrospectives_trigger_type",
        ),
        CheckConstraint(
            "root_cause_class IS NULL OR root_cause_class IN ("
            "'user_input','analysis','policy','execution','harness'"
            ")",
            name="ck_trade_retrospectives_root_cause_class",
        ),
        Index("ix_trade_retrospectives_correlation_id", "correlation_id"),
        Index("ix_trade_retrospectives_journal_id", "journal_id"),
        Index("ix_trade_retrospectives_strategy_key", "strategy_key"),
        Index("ix_trade_retrospectives_symbol", "symbol"),
        Index("ix_trade_retrospectives_report_uuid", "report_uuid"),
        Index("ix_trade_retrospectives_report_item_uuid", "report_item_uuid"),
        Index("ix_trade_retrospectives_decision_id", "decision_id"),
        Index(
            "ix_trade_retrospectives_account_mode_created",
            "account_mode",
            "created_at",
        ),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    correlation_id: Mapped[str | None] = mapped_column(Text)
    decision_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    journal_id: Mapped[int | None] = mapped_column(
        ForeignKey("review.trade_journals.id", ondelete="SET NULL")
    )
    report_uuid: Mapped[str | None] = mapped_column(Text)
    report_item_uuid: Mapped[str | None] = mapped_column(Text)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[InstrumentType] = mapped_column(
        Enum(InstrumentType, name="instrument_type", create_type=False),
        nullable=False,
    )
    side: Mapped[str | None] = mapped_column(Text)
    account_mode: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str | None] = mapped_column(Text)
    strategy_key: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    plan_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    fill_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    realized_pnl: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    realized_pnl_currency: Mapped[str | None] = mapped_column(Text)
    realized_pnl_source: Mapped[str | None] = mapped_column(Text)
    pnl_pct: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))

    buy_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    sell_fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    fx_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    security_pnl_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    security_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    total_pnl_krw: Mapped[Decimal | None] = mapped_column(Numeric(20, 4))
    fx_rate_source: Mapped[str | None] = mapped_column(Text)
    fx_pnl_accuracy: Mapped[str | None] = mapped_column(Text)

    fill_evidence_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    rationale: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    lesson: Mapped[str | None] = mapped_column(Text)
    next_strategy: Mapped[str | None] = mapped_column(Text)
    evidence_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    created_by_profile: Mapped[str | None] = mapped_column(Text)

    # ROB-647 — postmortem structuring (all additive nullable). JSONB fields are
    # validated through app/schemas/trade_retrospective.py before write.
    trigger_type: Mapped[str | None] = mapped_column(Text)
    root_cause_class: Mapped[str | None] = mapped_column(Text)
    intended_vs_happened: Mapped[dict | None] = mapped_column(JSONB)
    next_actions: Mapped[list | None] = mapped_column(JSONB)
    guardrail_fired: Mapped[str | None] = mapped_column(Text)
    policy_version: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ---------------------------------------------------------------------------
# review.trade_retrospective_actions — canonical action lifecycle (ROB-878)
# ---------------------------------------------------------------------------
class TradeRetrospectiveAction(Base):
    """ROB-878 — canonical retrospective action with stable identity and lifecycle.

    Shadow mode: rows are backfilled from parent JSONB but not exposed to any
    reader. Canonical mode: all reads/writes move here; parent JSONB becomes a
    compatibility projection.
    """

    __tablename__ = "trade_retrospective_actions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["retrospective_id"],
            ["review.trade_retrospectives.id"],
            ondelete="CASCADE",
            name="fk_trade_retrospective_actions_retrospective",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "retrospective_id",
            "position",
            name="uq_trade_retrospective_actions_position",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(
            "status IN ('open','in_progress','done','obsolete','expired')",
            name="status",
        ),
        CheckConstraint(
            "status_source IN ('migration','retrospective_save','web','mcp','triage','reconciler')",
            name="status_source",
        ),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("position >= 0", name="position_col"),
        CheckConstraint(
            "(status IN ('done','obsolete','expired') AND resolved_at IS NOT NULL) "
            "OR (status IN ('open','in_progress') AND resolved_at IS NULL)",
            name="resolved_terminal",
        ),
        CheckConstraint(
            "(status NOT IN ('obsolete','expired')) "
            "OR (status_reason IS NOT NULL AND btrim(status_reason) <> '' "
            "AND length(status_reason) <= 2000)",
            name="reason_required",
        ),
        CheckConstraint(
            "(status <> 'expired') "
            "OR (status_evidence IS NOT NULL "
            "AND jsonb_typeof(status_evidence) = 'object')",
            name="evidence_required",
        ),
        Index(
            "ix_trade_retrospective_actions_parent_position",
            "retrospective_id",
            "position",
            "id",
        ),
        Index(
            "ix_trade_retrospective_actions_due_active",
            "due_kst_date",
            "id",
            postgresql_where=text("status IN ('open', 'in_progress')"),
        ),
        Index(
            "uq_trade_retrospective_actions_creation_key",
            "retrospective_id",
            "creation_key",
            unique=True,
            postgresql_where=text("creation_key IS NOT NULL"),
        ),
        Index(
            "ix_trade_retrospective_actions_issue_id",
            "issue_id",
            postgresql_where=text("issue_id IS NOT NULL"),
        ),
        Index(
            "ix_trade_retrospective_actions_status_updated",
            "status",
            "updated_at",
            "id",
        ),
        {"schema": "review"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    retrospective_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    creation_key: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    owner: Mapped[str | None] = mapped_column(Text)
    issue_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'open'")
    )
    due_kst_date: Mapped[date | None] = mapped_column(Date)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    status_changed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    status_actor: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    status_source: Mapped[str] = mapped_column(VARCHAR(32), nullable=False)
    status_reason: Mapped[str | None] = mapped_column(Text)
    status_evidence: Mapped[dict | None] = mapped_column(JSONB)
    legacy_payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class TradeRetrospectiveActionControl(Base):
    """ROB-878 — singleton lifecycle control row (shadow/canonical mode)."""

    __tablename__ = "trade_retrospective_action_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("mode IN ('shadow','canonical')", name="mode"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    cutover_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    cutover_action_count: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ---------------------------------------------------------------------------
# review.trade_forecasts — resolvable probabilistic forecasts (ROB-650)
# ---------------------------------------------------------------------------
class TradeForecast(Base):
    """ROB-650 — resolvable prediction ledger with deterministic scoring.

    A forecast records a probabilistic, resolvable claim made when composing a
    buy thesis or a profit-taking (WATCH→PLACE) verdict — e.g. "P(005930 touches
    129,600 support by 2026-07-15) = 0.65". Composition is a Claude session
    (LLM boundary); the record/resolve/score logic here is fully deterministic.

    ``forecast_id`` is the idempotency key (client-supplied to update while open,
    or auto-generated). ``forecast_target`` is a structured JSONB claim. The
    Versioned ``price_target`` claims retain their window high/low touch
    semantics; versionless legacy rows are quarantined. The additive
    ``terminal_close`` kind uses exactly the review-date regular-session close
    under a versioned equality contract. Corporate-action adjustment is
    intentionally unsupported pending ROB-1043. Other kinds resolve via an
    operator-supplied manual outcome (evidence required).
    ``correlation_id`` aligns with trade_retrospectives (ROB-647) so a postmortem
    can cite the forecast it graded.
    """

    __tablename__ = "trade_forecasts"
    __table_args__ = (
        UniqueConstraint("forecast_id", name="uq_trade_forecasts_forecast_id"),
        CheckConstraint(
            "status IN ('open','closed','closed_no_claim')",
            name="ck_trade_forecasts_status",
        ),
        CheckConstraint(
            "probability >= 0 AND probability <= 1",
            name="ck_trade_forecasts_probability",
        ),
        CheckConstraint(
            "(probability_range_low IS NULL AND probability_range_high IS NULL) OR "
            "(probability_range_low IS NOT NULL "
            "AND probability_range_high IS NOT NULL "
            "AND probability_range_low <= probability_range_high "
            "AND probability >= probability_range_low "
            "AND probability <= probability_range_high)",
            name="ck_trade_forecasts_probability_range",
        ),
        CheckConstraint(
            "brier_score IS NULL OR (brier_score >= 0 AND brier_score <= 1)",
            name="ck_trade_forecasts_brier_score",
        ),
        Index("ix_trade_forecasts_status_review_date", "status", "review_date"),
        Index("ix_trade_forecasts_symbol", "symbol"),
        Index("ix_trade_forecasts_created_by", "created_by"),
        Index("ix_trade_forecasts_correlation_id", "correlation_id"),
        Index("ix_trade_forecasts_report_item_uuid", "report_item_uuid"),
        # ROB-1283 — the negative class is scored from this column, so the
        # vocabulary is a DB property, not a convention. Built from the same
        # DECISION_BUCKETS tuple the report-item CHECK and the Pydantic
        # schemas use, so the three layers cannot drift.
        CheckConstraint(
            "decision_bucket IS NULL OR decision_bucket IN ("
            + sql_in_list(DECISION_BUCKETS)
            + ")",
            name="ck_trade_forecasts_decision_bucket",
        ),
        Index("ix_trade_forecasts_decision_bucket", "decision_bucket"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    forecast_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    # Loose reference links (no FK — a forecast is a durable learning record
    # that outlives the artifact/journal/report it was born from).
    artifact_uuid: Mapped[str | None] = mapped_column(Text)
    journal_id: Mapped[int | None] = mapped_column(BigInteger)
    report_uuid: Mapped[str | None] = mapped_column(Text)
    report_item_uuid: Mapped[str | None] = mapped_column(Text)
    correlation_id: Mapped[str | None] = mapped_column(Text)

    # ROB-1283 — the negative class ("we looked and did NOT buy") recorded on
    # the surface sessions actually call. Report items carry the same
    # vocabulary, but a forecast row is self-sufficient for scoring: bucket +
    # resolvable target + review_date + outcome/brier live together, so a
    # rejected candidate is gradeable even when no report item was created.
    # NULL means "not classified", never "not a rejection".
    decision_bucket: Mapped[str | None] = mapped_column(Text)

    # Attribution (calibration groups by these labels).
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    session_label: Mapped[str | None] = mapped_column(Text)
    model_label: Mapped[str | None] = mapped_column(Text)
    policy_version: Mapped[str | None] = mapped_column(Text)

    # The claim.
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    instrument_type: Mapped[InstrumentType] = mapped_column(
        Enum(InstrumentType, name="instrument_type", create_type=False),
        nullable=False,
    )
    forecast_target: Mapped[dict] = mapped_column(JSONB, nullable=False)
    horizon: Mapped[str | None] = mapped_column(Text)
    probability: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    probability_range_low: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    probability_range_high: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    evidence_ids: Mapped[list | None] = mapped_column(JSONB)
    contrary_evidence: Mapped[str | None] = mapped_column(Text)
    resolution_source: Mapped[str | None] = mapped_column(Text)
    forecast_start_date: Mapped[date | None] = mapped_column(Date)
    review_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'open'")
    )

    # Deterministic resolution outputs (populated at resolve time).
    outcome: Mapped[bool | None] = mapped_column(Boolean)
    observed_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    brier_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5))
    resolution_detail: Mapped[dict | None] = mapped_column(JSONB)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ---------------------------------------------------------------------------
# review.toss_manual_activity_alerts — ROB-866 idempotency marker
# ---------------------------------------------------------------------------
class TossManualActivityAlert(Base):
    """ROB-866 — records Toss manual (unbooked) orders that have been alerted.

    Toss has no execution websocket, so operator app-side trades are invisible to
    the system until reported. The manual-activity sweep diffs GET /orders against
    ``review.toss_live_order_ledger`` + proposal rungs to surface unbooked orders,
    then alerts Telegram + session_context. This table is the alert-idempotency
    marker only — it is NOT a fill/bookkeeping ledger (that is stage 2). Presence
    of a ``broker_order_id`` here means "already alerted; do not re-alert".
    """

    __tablename__ = "toss_manual_activity_alerts"
    __table_args__ = (
        Index("ix_toss_manual_activity_alerts_alerted_at", "alerted_at"),
        {"schema": "review"},
    )

    broker_order_id: Mapped[str] = mapped_column(Text, primary_key=True)
    symbol: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    market: Mapped[str | None] = mapped_column(Text)
    is_open: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    alerted_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
