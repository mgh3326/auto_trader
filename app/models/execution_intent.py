"""ROB-1440 — stored execution intents and the child request write-ahead journal.

Intents are immutable once inserted. A child row commits before any broker call;
``sending`` therefore means "a forward may have happened, outcome not recorded".
Fills are never recorded here. They stay in the broker ledgers and execution
ledger, which only broker evidence can write.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

#: hk 5441. A v1 row is a kis_mock KRX intent with exactly the bounds it always
#: had and none of the v2 columns; a v2 row is an upbit_live intent with decimal
#: quantities, a mandate and a sleeve. Every term is definite: a NULL can never
#: slip a CHECK through as UNKNOWN.
INTENT_ACCOUNT_BY_VERSION_SQL = (
    "(schema_version = 1 AND account = 'kis_mock' AND venue = 'krx') "
    "OR (schema_version = 2 AND account = 'upbit_live' AND venue = 'upbit') "
    "OR (schema_version = 3 AND account = 'kis_mock' AND venue = 'krx') "
    "OR (schema_version = 3 AND account = 'kis_live' AND venue IN ('krx', 'nxt')) "
    "OR (schema_version = 3 AND account = 'toss_live' AND venue = 'us') "
    "OR (schema_version = 3 AND account = 'upbit_live' AND venue = 'upbit') "
    "OR (schema_version = 3 AND account = 'alpaca_paper' AND venue = 'us')"
)
INTENT_V1_SHAPE_SQL = (
    "schema_version <> 1 OR ("
    "max_quantity IS NOT NULL AND max_quantity BETWEEN 1 AND 1000000 "
    "AND max_notional_krw BETWEEN 1 AND 5000000 "
    "AND limit_price_krw BETWEEN 1 AND 10000000 "
    "AND position_at_authorization IS NOT NULL "
    "AND min_position_after IS NOT NULL AND max_position_after IS NOT NULL "
    "AND position_at_authorization >= 0 AND min_position_after >= 0 "
    "AND min_position_after <= max_position_after "
    "AND mandate_id IS NULL AND sleeve_id IS NULL AND execution_mode IS NULL "
    "AND strategy_code_sha IS NULL AND decision_ref IS NULL AND origin IS NULL "
    "AND operator_exit_id IS NULL AND max_quantity_decimal IS NULL "
    "AND position_at_authorization_decimal IS NULL "
    "AND min_position_after_decimal IS NULL "
    "AND max_position_after_decimal IS NULL)"
)
INTENT_V2_SHAPE_SQL = (
    "schema_version <> 2 OR ("
    "max_quantity IS NULL AND position_at_authorization IS NULL "
    "AND min_position_after IS NULL AND max_position_after IS NULL "
    "AND mandate_id IS NOT NULL AND sleeve_id IS NOT NULL "
    "AND execution_mode IS NOT NULL AND execution_mode IN ('shadow', 'live') "
    "AND strategy_code_sha IS NOT NULL AND strategy_code_sha ~ '^[0-9a-f]{40}$' "
    "AND decision_ref IS NOT NULL AND char_length(decision_ref) BETWEEN 1 AND 128 "
    "AND origin IS NOT NULL AND origin IN ('strategy', 'operator_exit') "
    "AND (origin = 'operator_exit') = (operator_exit_id IS NOT NULL) "
    "AND (origin <> 'operator_exit' OR side = 'sell') "
    "AND symbol ~ '^KRW-[A-Z0-9]{2,10}$' "
    "AND max_quantity_decimal IS NOT NULL AND max_quantity_decimal > 0 "
    "AND max_quantity_decimal <= 1000000 "
    "AND max_notional_krw BETWEEN 5000 AND 1000000000000 "
    "AND limit_price_krw BETWEEN 1 AND 10000000000 "
    "AND position_at_authorization_decimal IS NOT NULL "
    "AND min_position_after_decimal IS NOT NULL "
    "AND max_position_after_decimal IS NOT NULL "
    "AND position_at_authorization_decimal >= 0 "
    "AND min_position_after_decimal >= 0 "
    "AND min_position_after_decimal <= max_position_after_decimal)"
)
#: hk 6991 / hk 8004. A v3 row is a v1-shaped kis_mock KRX intent bound to one
#: plan row: the v1 bounds, none of the v2 columns, the lock identity columns, and
#: exactly one of two bindings. A daily_plan binding (design 6939 §1.3) carries
#: its head, row key and action; an entry (new/add) buys and carries its
#: invalidation price below the limit, a trim sells and carries none. A level plan
#: binding (hk 8004) carries its plan row, batch and scoring run and no daily_plan
#: column; it buys and carries its invalidation price below the limit. A level plan
#: *reduce* binding (hk 8063) sells instead: it names its price leg and its delivery,
#: carries no invalidation price and no slippage, and its inventory range is exactly
#: ``[held - quantity, held]``, so it can never authorize more than the position.
INTENT_V3_SHAPE_SQL = (
    "schema_version <> 3 OR ("
    "max_quantity IS NOT NULL AND max_quantity BETWEEN 1 AND 1000000 "
    "AND max_notional_krw BETWEEN 1 AND 5000000 "
    "AND limit_price_krw BETWEEN 1 AND 10000000 "
    "AND position_at_authorization IS NOT NULL "
    "AND min_position_after IS NOT NULL AND max_position_after IS NOT NULL "
    "AND position_at_authorization >= 0 AND min_position_after >= 0 "
    "AND min_position_after <= max_position_after "
    "AND mandate_id IS NULL AND sleeve_id IS NULL AND execution_mode IS NULL "
    "AND strategy_code_sha IS NULL AND decision_ref IS NULL AND origin IS NULL "
    "AND operator_exit_id IS NULL AND max_quantity_decimal IS NULL "
    "AND position_at_authorization_decimal IS NULL "
    "AND min_position_after_decimal IS NULL "
    "AND max_position_after_decimal IS NULL "
    "AND plan_version IS NOT NULL AND plan_version > 0 "
    "AND plan_account_ref IS NOT NULL AND plan_venue IS NOT NULL "
    "AND plan_venue = 'KRX' AND plan_session IS NOT NULL "
    "AND ("
    "(plan_head_id IS NOT NULL AND plan_row_key IS NOT NULL "
    "AND plan_action IS NOT NULL AND plan_action IN ('new', 'add', 'trim') "
    "AND level_plan_id IS NULL AND level_plan_batch_id IS NULL "
    "AND scoring_run_id IS NULL AND level_plan_side IS NULL "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND (plan_action = 'trim') = (side = 'sell') "
    "AND (plan_action = 'trim') = (invalidation_price_krw IS NULL) "
    "AND (invalidation_price_krw IS NULL "
    "OR invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1)) "
    "OR (plan_head_id IS NULL AND plan_row_key IS NULL AND plan_action IS NULL "
    "AND level_plan_id IS NOT NULL AND level_plan_id > 0 "
    "AND level_plan_batch_id IS NOT NULL AND level_plan_batch_id > 0 "
    "AND scoring_run_id IS NOT NULL AND level_plan_side IS NOT NULL "
    "AND ("
    "(level_plan_side = 'buy' AND side = 'buy' "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND invalidation_price_krw IS NOT NULL "
    "AND invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1) "
    "OR (level_plan_side = 'reduce' AND side = 'sell' "
    "AND level_plan_leg IS NOT NULL AND level_plan_leg IN ('target', 'stop') "
    "AND level_plan_delivery IS NOT NULL "
    "AND level_plan_delivery IN ('pre_submit', 'trigger') "
    "AND invalidation_price_krw IS NULL AND max_slippage_bps = 0 "
    "AND min_position_after = position_at_authorization - max_quantity "
    "AND max_position_after = position_at_authorization)))))"
)
# Keep the legacy expression above unchanged: existing daily-plan and mock
# level-plan records retain their exact shape. The live branch can only bind a
# level plan and cannot exceed the approved stage-one order limits.
#: The hk 8219 base: the reduce shape with NXT admitted, which the KIS branch
#: repeats byte for byte.
_V3_LIVE_KIS_BASE_SQL = INTENT_V3_SHAPE_SQL.replace(
    "AND plan_venue = 'KRX' AND plan_session IS NOT NULL ",
    "AND plan_venue IN ('KRX', 'NXT') AND plan_session IS NOT NULL ",
)
#: The same base with the US venue, which only the Toss branch reads.
_V3_LIVE_BASE_SQL = INTENT_V3_SHAPE_SQL.replace(
    "AND plan_venue = 'KRX' AND plan_session IS NOT NULL ",
    "AND plan_venue IN ('KRX', 'NXT', 'US') AND plan_session IS NOT NULL ",
)
#: hk 8354: the Toss US branch. Whole USD cents in the ``*_krw`` columns, a buy with
#: its invalidation price below the limit, and the inventory range a buy leaves
#: exactly ``[held, held + quantity]``. The notional/price ceiling is the shared
#: ``MAX_INTENT_NOTIONAL_KRW`` (5,000,000 — USD 50,000 in this account's cents) and,
#: tighter, the hk 8217 stage-one order bound in cents (1,500 USD = 150,000): an
#: order is floor(cap / limit) whole shares, one share only at or below the cap.
_TOSS_LIVE_BRANCH = (
    "account = 'toss_live' AND schema_version = 3 AND (" + _V3_LIVE_BASE_SQL + ") "
    "AND level_plan_id IS NOT NULL AND level_plan_side = 'buy' "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND venue = 'us' AND plan_venue = 'US' AND plan_session = 'us_regular' "
    "AND invalidation_price_krw IS NOT NULL "
    "AND limit_price_krw IS NOT NULL AND max_notional_krw IS NOT NULL "
    "AND max_notional_krw >= max_quantity * limit_price_krw "
    "AND max_notional_krw <= 150000 "
    "AND max_quantity * limit_price_krw <= 150000 "
    "AND min_position_after = position_at_authorization "
    "AND max_position_after = position_at_authorization + max_quantity"
)
#: The hk 8219 definition with the Toss account taken out of its legacy branch; the
#: KIS and legacy predicates are that migration's bytes, and the Toss branch is the
#: only addition (hk 8354).
_LIVE_KIS_SQL = (
    "(account <> 'kis_live' AND (" + INTENT_V3_SHAPE_SQL + ")) OR ("
    "account = 'kis_live' AND schema_version = 3 AND (" + _V3_LIVE_KIS_BASE_SQL + ") "
    "AND level_plan_id IS NOT NULL "
    "AND ((venue = 'krx' AND plan_venue = 'KRX' AND plan_session = 'krx_regular') "
    "OR (venue = 'nxt' AND plan_venue = 'NXT' "
    "AND plan_session IN ('nxt_pre', 'nxt_after'))) "
    "AND limit_price_krw IS NOT NULL AND max_notional_krw IS NOT NULL "
    "AND limit_price_krw <= 1500000 "
    "AND max_notional_krw >= max_quantity * limit_price_krw "
    "AND (max_quantity * limit_price_krw <= 1000000 OR max_quantity = 1) "
    "AND (max_notional_krw <= 1000000 "
    "OR (max_quantity = 1 AND max_notional_krw <= 1500000)) "
    "AND (level_plan_side <> 'buy' OR "
    "(min_position_after = position_at_authorization "
    "AND max_position_after = position_at_authorization + max_quantity)))"
)
INTENT_V3_WITH_LIVE_KIS_SQL = (
    _LIVE_KIS_SQL.replace(
        "(account <> 'kis_live' AND (",
        "(account <> 'kis_live' AND account <> 'toss_live' AND (",
    )
    + " OR ("
    + _TOSS_LIVE_BRANCH
    + ")"
)
# The existing v3 branches remain unchanged. An Upbit plan instead uses the
# decimal columns and binds its own account fingerprint and plan identity.
UPBIT_LEVEL_PLAN_BRANCH_SQL = (
    "account = 'upbit_live' AND venue = 'upbit' AND schema_version = 3 "
    "AND execution_mode IS NOT NULL AND execution_mode = 'live' "
    "AND mandate_id IS NULL AND sleeve_id IS NULL "
    "AND strategy_code_sha IS NULL AND origin IS NULL AND operator_exit_id IS NULL "
    "AND decision_ref IS NOT NULL AND char_length(decision_ref) BETWEEN 1 AND 128 "
    "AND symbol ~ '^KRW-[A-Z0-9]{2,10}$' "
    "AND max_quantity IS NULL AND position_at_authorization IS NULL "
    "AND min_position_after IS NULL AND max_position_after IS NULL "
    "AND max_quantity_decimal IS NOT NULL "
    "AND max_quantity_decimal > 0 AND max_quantity_decimal <= 1000000 "
    "AND max_notional_krw BETWEEN 5000 AND 5000000 "
    "AND limit_price_krw BETWEEN 1 AND 10000000000 "
    "AND max_notional_krw >= max_quantity_decimal * limit_price_krw "
    "AND position_at_authorization_decimal IS NOT NULL "
    "AND min_position_after_decimal IS NOT NULL "
    "AND max_position_after_decimal IS NOT NULL "
    "AND position_at_authorization_decimal BETWEEN 0 AND 1000000000 "
    "AND min_position_after_decimal BETWEEN 0 AND 1000000000 "
    "AND max_position_after_decimal BETWEEN 0 AND 1000000000 "
    "AND max_position_after_decimal >= min_position_after_decimal "
    "AND plan_head_id IS NULL AND plan_row_key IS NULL AND plan_action IS NULL "
    "AND plan_version IS NOT NULL AND plan_version > 0 "
    "AND plan_account_ref IS NOT NULL "
    "AND plan_account_ref ~ '^upbit:upbit:[0-9a-f]{64}$' "
    "AND plan_venue IS NOT NULL AND plan_venue = 'UPBIT' "
    "AND plan_session IS NOT NULL AND plan_session = 'crypto_24h' "
    "AND level_plan_id IS NOT NULL AND level_plan_id > 0 "
    "AND level_plan_batch_id IS NOT NULL AND level_plan_batch_id > 0 "
    "AND scoring_run_id IS NOT NULL AND level_plan_side IS NOT NULL "
    "AND ((level_plan_side = 'buy' AND side = 'buy' "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND invalidation_price_krw IS NOT NULL "
    "AND invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1 "
    "AND min_position_after_decimal = position_at_authorization_decimal "
    "AND max_position_after_decimal = position_at_authorization_decimal + max_quantity_decimal) "
    "OR (level_plan_side = 'reduce' AND side = 'sell' "
    "AND level_plan_leg IS NOT NULL AND level_plan_leg IN ('target', 'stop') "
    "AND level_plan_delivery IS NOT NULL "
    "AND level_plan_delivery IN ('pre_submit', 'trigger') "
    "AND invalidation_price_krw IS NULL AND max_slippage_bps = 0 "
    "AND min_position_after_decimal = position_at_authorization_decimal - max_quantity_decimal "
    "AND max_position_after_decimal = position_at_authorization_decimal))"
)
INTENT_V3_WITH_UPBIT_SQL = (
    "((account <> 'upbit_live' OR schema_version <> 3) AND ("
    + INTENT_V3_WITH_LIVE_KIS_SQL
    + ")) OR ("
    + UPBIT_LEVEL_PLAN_BRANCH_SQL
    + ")"
)
ALPACA_PAPER_LEVEL_PLAN_SQL = (
    "account = 'alpaca_paper' AND schema_version = 3 AND (" + _V3_LIVE_BASE_SQL + ") "
    "AND level_plan_id IS NOT NULL AND venue = 'us' AND plan_venue = 'US' "
    "AND plan_session IN ('us_pre', 'us_regular', 'us_post') "
    "AND max_notional_krw >= max_quantity * limit_price_krw "
    "AND (level_plan_side <> 'buy' OR "
    "(min_position_after = position_at_authorization "
    "AND max_position_after = position_at_authorization + max_quantity))"
)
INTENT_V3_WITH_ALPACA_SQL = (
    "(account <> 'alpaca_paper' AND ("
    + INTENT_V3_WITH_UPBIT_SQL
    + ")) OR ("
    + ALPACA_PAPER_LEVEL_PLAN_SQL
    + ")"
)
#: hk 8793: the Binance Spot Demo (mock) account. Same v3 table, a decimal-quantity
#: branch like Upbit's, but a price in whole units of 1e-8 USDT: ``limit_price_krw``
#: and ``max_notional_krw`` carry USDT x 1e8 for this account (the Toss account's
#: cents are the precedent), ``invalidation_price_krw`` too. A buy leaves the position
#: in ``[held, held + quantity]``; a reduce sells at most what it holds. The notional
#: ceiling is hk 8701's 1,000 USDT per order (100,000,000,000 in this unit).
INTENT_ACCOUNT_BY_VERSION_WITH_BINANCE_SQL = (
    INTENT_ACCOUNT_BY_VERSION_SQL
    + " OR (schema_version = 3 AND account = 'binance_spot_demo' "
    "AND venue = 'binance')"
)
BINANCE_DEMO_LEVEL_PLAN_BRANCH_SQL = (
    "account = 'binance_spot_demo' AND venue = 'binance' AND schema_version = 3 "
    "AND execution_mode IS NULL AND mandate_id IS NULL AND sleeve_id IS NULL "
    "AND strategy_code_sha IS NULL AND origin IS NULL AND operator_exit_id IS NULL "
    "AND decision_ref IS NOT NULL AND char_length(decision_ref) BETWEEN 1 AND 128 "
    "AND symbol ~ '^[A-Z0-9]{2,16}USDT$' "
    "AND max_quantity IS NULL AND position_at_authorization IS NULL "
    "AND min_position_after IS NULL AND max_position_after IS NULL "
    "AND max_quantity_decimal IS NOT NULL "
    "AND max_quantity_decimal > 0 AND max_quantity_decimal <= 1000000000 "
    "AND max_notional_krw BETWEEN 1 AND 100000000000 "
    "AND limit_price_krw BETWEEN 1 AND 1000000000000000 "
    "AND max_notional_krw >= max_quantity_decimal * limit_price_krw "
    "AND position_at_authorization_decimal IS NOT NULL "
    "AND min_position_after_decimal IS NOT NULL "
    "AND max_position_after_decimal IS NOT NULL "
    "AND position_at_authorization_decimal >= 0 "
    "AND min_position_after_decimal >= 0 "
    "AND max_position_after_decimal >= min_position_after_decimal "
    "AND plan_head_id IS NULL AND plan_row_key IS NULL AND plan_action IS NULL "
    "AND plan_version IS NOT NULL AND plan_version > 0 "
    "AND plan_account_ref IS NOT NULL "
    "AND plan_account_ref ~ '^binance_spot_demo:sha256:[0-9a-f]{64}$' "
    "AND plan_venue IS NOT NULL AND plan_venue = 'BINANCE' "
    "AND plan_session IS NOT NULL AND plan_session = 'crypto_24h' "
    "AND level_plan_id IS NOT NULL AND level_plan_id > 0 "
    "AND level_plan_batch_id IS NOT NULL AND level_plan_batch_id > 0 "
    "AND level_plan_side IS NOT NULL "
    "AND ((level_plan_side = 'buy' AND side = 'buy' "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND invalidation_price_krw IS NOT NULL "
    "AND invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1 "
    "AND min_position_after_decimal = position_at_authorization_decimal "
    "AND max_position_after_decimal = position_at_authorization_decimal + max_quantity_decimal) "
    "OR (level_plan_side = 'reduce' AND side = 'sell' "
    "AND level_plan_leg IS NOT NULL AND level_plan_leg IN ('target', 'stop') "
    "AND level_plan_delivery IS NOT NULL "
    "AND level_plan_delivery IN ('pre_submit', 'trigger') "
    "AND invalidation_price_krw IS NULL AND max_slippage_bps = 0 "
    "AND min_position_after_decimal = position_at_authorization_decimal - max_quantity_decimal "
    "AND max_position_after_decimal = position_at_authorization_decimal))"
)
INTENT_V3_WITH_BINANCE_SQL = (
    "((account <> 'binance_spot_demo' OR schema_version <> 3) AND ("
    + INTENT_V3_WITH_ALPACA_SQL
    + ")) OR ("
    + BINANCE_DEMO_LEVEL_PLAN_BRANCH_SQL
    + ")"
)
INTENT_PLAN_COLUMNS_V3_ONLY_SQL = (
    "schema_version = 3 OR (plan_head_id IS NULL AND plan_version IS NULL "
    "AND plan_row_key IS NULL AND plan_account_ref IS NULL "
    "AND plan_venue IS NULL AND plan_session IS NULL AND plan_action IS NULL "
    "AND invalidation_price_krw IS NULL AND level_plan_id IS NULL "
    "AND level_plan_batch_id IS NULL AND scoring_run_id IS NULL "
    "AND level_plan_side IS NULL AND level_plan_leg IS NULL "
    "AND level_plan_delivery IS NULL)"
)
CHILD_ORDER_VALUES_SQL = (
    "(action = 'cancel' AND quantity IS NULL AND quantity_decimal IS NULL "
    "AND limit_price_krw IS NULL) "
    "OR (action <> 'cancel' AND limit_price_krw IS NOT NULL AND limit_price_krw > 0 "
    "AND ((quantity IS NOT NULL AND quantity > 0 AND quantity_decimal IS NULL) "
    "OR (quantity IS NULL AND quantity_decimal IS NOT NULL "
    "AND quantity_decimal > 0)))"
)


class ExecutionIntent(Base):
    __tablename__ = "execution_intents"
    __table_args__ = (
        CheckConstraint("schema_version IN (1, 2, 3)", name="schema_version"),
        CheckConstraint(
            INTENT_ACCOUNT_BY_VERSION_WITH_BINANCE_SQL, name="account_by_version"
        ),
        CheckConstraint("side IN ('buy', 'sell')", name="side"),
        CheckConstraint("max_slippage_bps BETWEEN 0 AND 500", name="slippage"),
        CheckConstraint(
            "char_length(strategy) BETWEEN 1 AND 128 "
            "AND char_length(policy_version) BETWEEN 1 AND 128 "
            "AND char_length(authorization_ref) BETWEEN 1 AND 128",
            name="references",
        ),
        CheckConstraint(INTENT_V1_SHAPE_SQL, name="v1_shape"),
        CheckConstraint(INTENT_V2_SHAPE_SQL, name="v2_shape"),
        CheckConstraint(INTENT_V3_WITH_BINANCE_SQL, name="v3_shape"),
        CheckConstraint(INTENT_PLAN_COLUMNS_V3_ONLY_SQL, name="plan_columns_v3_only"),
        CheckConstraint(
            "cap_remaining_quantity_decimal IS NULL OR "
            "(schema_version = 3 AND account = 'upbit_live' AND side = 'sell' "
            "AND cap_remaining_quantity_decimal > 0 "
            "AND cap_remaining_quantity_decimal <= 1000000)",
            name="upbit_cap_remaining",
        ),
        Index(
            "ix_execution_intents_plan_lock", "plan_account_ref", "symbol", "plan_venue"
        ),
        Index("ix_execution_intents_sleeve", "sleeve_id"),
        {"schema": "review"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    account: Mapped[str] = mapped_column(Text, nullable=False)
    venue: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    # v1 only (whole shares); NULL on a v2 row.
    max_quantity: Mapped[int | None] = mapped_column(BigInteger)
    max_notional_krw: Mapped[int] = mapped_column(BigInteger, nullable=False)
    limit_price_krw: Mapped[int] = mapped_column(BigInteger, nullable=False)
    max_slippage_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    position_at_authorization: Mapped[int | None] = mapped_column(BigInteger)
    min_position_after: Mapped[int | None] = mapped_column(BigInteger)
    max_position_after: Mapped[int | None] = mapped_column(BigInteger)
    # v2 only (upbit_live, hk 5441); NULL on a v1 row.
    mandate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review.execution_mandates.id", ondelete="RESTRICT"),
    )
    sleeve_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("review.strategy_sleeves.id", ondelete="RESTRICT")
    )
    execution_mode: Mapped[str | None] = mapped_column(Text)
    strategy_code_sha: Mapped[str | None] = mapped_column(Text)
    decision_ref: Mapped[str | None] = mapped_column(Text)
    origin: Mapped[str | None] = mapped_column(Text)
    operator_exit_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review.execution_operator_exits.id", ondelete="RESTRICT"),
    )
    max_quantity_decimal: Mapped[Decimal | None] = mapped_column(Numeric(28, 8))
    cap_remaining_quantity_decimal: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8)
    )
    position_at_authorization_decimal: Mapped[Decimal | None] = mapped_column(
        Numeric(28, 8)
    )
    min_position_after_decimal: Mapped[Decimal | None] = mapped_column(Numeric(28, 8))
    max_position_after_decimal: Mapped[Decimal | None] = mapped_column(Numeric(28, 8))
    # v3 only (hk 6991): the bound daily_plan row; NULL on v1 and v2 rows.
    # No foreign key: daily_plan heads are append-only (never deleted), and a
    # constraint would tie the plan tables' DDL to the journal's.
    plan_head_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    plan_version: Mapped[int | None] = mapped_column(Integer)
    plan_row_key: Mapped[str | None] = mapped_column(Text)
    plan_account_ref: Mapped[str | None] = mapped_column(Text)
    plan_venue: Mapped[str | None] = mapped_column(Text)
    plan_session: Mapped[str | None] = mapped_column(Text)
    plan_action: Mapped[str | None] = mapped_column(Text)
    invalidation_price_krw: Mapped[int | None] = mapped_column(BigInteger)
    # v3 only, level plan binding (hk 8004): the ``public.level_plans`` row, its
    # batch and the scoring run that fed it; NULL on a daily_plan-bound v3 row.
    # No foreign keys: the plan tables are append-only and the issuer reads the
    # row before it stores the intent.
    level_plan_id: Mapped[int | None] = mapped_column(BigInteger)
    level_plan_batch_id: Mapped[int | None] = mapped_column(BigInteger)
    scoring_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    level_plan_side: Mapped[str | None] = mapped_column(Text)
    # v3 only, level plan *reduce* binding (hk 8063): which price leg this sell
    # intent is (``target`` or ``stop``) and how its plan version is delivered
    # (``pre_submit`` or ``trigger``); NULL on every other row.
    level_plan_leg: Mapped[str | None] = mapped_column(Text)
    level_plan_delivery: Mapped[str | None] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_version: Mapped[str | None] = mapped_column(Text)
    authorization_ref: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    intent_digest: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class ExecutionChildRequest(Base):
    __tablename__ = "execution_child_requests"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_execution_child_requests_key"),
        CheckConstraint("action IN ('submit', 'amend', 'cancel')", name="action"),
        CheckConstraint(
            "state IN ('sending', 'accepted', 'uncertain', 'refused', "
            "'shadowed', 'not_sent')",
            name="state",
        ),
        CheckConstraint(
            "(state IN ('refused', 'not_sent')) = (refusal_reason IS NOT NULL)",
            name="refusal",
        ),
        CheckConstraint(
            "(state = 'sending') = (finished_at IS NULL)", name="finished_at"
        ),
        CheckConstraint(
            "(action = 'submit') = (target_idempotency_key IS NULL)", name="target"
        ),
        CheckConstraint(CHILD_ORDER_VALUES_SQL, name="order_values"),
        Index("ix_execution_child_requests_intent", "intent_id", "id"),
        {"schema": "review"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    intent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review.execution_intents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_idempotency_key: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[int | None] = mapped_column(BigInteger)
    #: The Upbit quantity (hk 5441); ``quantity`` is NULL on such a row.
    quantity_decimal: Mapped[Decimal | None] = mapped_column(Numeric(28, 8))
    limit_price_krw: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    refusal_reason: Mapped[str | None] = mapped_column(Text)
    broker_order_id: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
