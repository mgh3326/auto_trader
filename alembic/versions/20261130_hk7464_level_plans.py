"""Add append-only level-plan batches and plans for fillwire (hk 7464)."""

# expand-contract: contract-step 7464

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261130_hk7464_level_plans"
down_revision: str | Sequence[str] | None = "20261129_hk7372_upbit_pilot"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BATCHES = "level_plan_batches"
PLANS = "level_plans"
TABLES = (PLANS, BATCHES)
TRIGGER_FUNCTION = "level_plans_reject_mutation"

MARKET_VALUES = ("kr", "kr_nxt", "us", "us_day", "upbit", "binance")
MARKET_SYMBOL_CHECK = (
    "(market IN (" + ",".join(f"'{value}'" for value in MARKET_VALUES) + ") AND ("
    "(market IN ('kr','kr_nxt') AND symbol ~ '^[0-9A-Z]{6}$') OR "
    "(market IN ('us','us_day') AND symbol ~ '^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$') OR "
    "(market = 'upbit' AND symbol ~ '^KRW-[A-Z0-9]{1,20}$') OR "
    "(market = 'binance' AND symbol ~ '^[A-Z0-9]{5,20}$')))"
)
#: Closed rationale vocabulary; tests compare it to the Python tuple.
RATIONALE_VALUES = (
    "swing_support",
    "atr_support_fallback",
    "swing_resistance",
    "atr_target_fallback",
    "atr_stop",
    "support_invalidation",
    "recent_range_target",
    "budget_default",
    "budget_watchlist",
    "watchlist_bounds_applied",
    "watchlist_max_buy_clamped",
    "watchlist_min_sell_raised",
    "daily_plan_bounds_applied",
    "daily_plan_max_buy_clamped",
    "fx_converted_budget",
    "flow_supportive",
    "flow_against",
    "disclosure_recent_unclassified",
    "consensus_upside",
    "mock_unlisted_candidate",
    "mock_venue",
    "insufficient_history",
    "bars_unavailable",
    "stale_bars",
    "price_missing",
    "zone_empty",
    "risk_too_wide",
    "target_too_close",
    "budget_below_one_share",
    "budget_below_min_notional",
    "calendar_unknown",
    "watchlist_side_sell_only",
    "watchlist_max_buy_below_zone",
    "daily_plan_row_not_actionable",
    "fx_unavailable",
    "halted_suspect",
    "symbol_not_nxt_eligible",
    "expiry_passed",
)
RATIONALE_CHECK = (
    "cardinality(rationale_codes) > 0 AND rationale_codes <@ ARRAY["
    + ",".join(f"'{value}'" for value in RATIONALE_VALUES)
    + "]::text[]"
)
ACTIVE_CHECK = (
    "(state = 'active') = ("
    "buy_limit_price IS NOT NULL AND buy_max_price IS NOT NULL AND "
    "quantity IS NOT NULL AND notional IS NOT NULL AND "
    "sell_target_price IS NOT NULL AND stop_price IS NOT NULL AND "
    "invalidation_price IS NOT NULL AND valid_until IS NOT NULL AND "
    "reason_code IS NULL) AND "
    "(state = 'watch') = (reason_code IS NOT NULL)"
)

# Idempotent guard DDL. The test schema bootstrap reads this tuple (one source).
GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION public.{TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    *(
        statement
        for table in TABLES
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_{table}_insert_only ON {table}",
            f"CREATE TRIGGER trg_{table}_insert_only BEFORE UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
            f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}",
            f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION public.{TRIGGER_FUNCTION}()",
        )
    ),
)
# Stage-4 role may not exist in development or CI databases.
GRANT_DDL = (
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT SELECT, INSERT ON public.{BATCHES} TO at_app;
    GRANT SELECT, INSERT ON public.{PLANS} TO at_app;
    GRANT USAGE, SELECT ON SEQUENCE public.{BATCHES}_id_seq TO at_app;
    GRANT USAGE, SELECT ON SEQUENCE public.{PLANS}_id_seq TO at_app;
    END IF; END $$""",
)


def upgrade() -> None:
    op.create_table(
        BATCHES,
        sa.Column("id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column("market", sa.String(12), nullable=False),
        sa.Column("observed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("cutoff_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("rules_version", sa.String(40), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("watchlist_state", sa.String(10), nullable=False),
        sa.Column(
            "warnings",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("plan_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "market IN (" + ",".join(f"'{value}'" for value in MARKET_VALUES) + ")",
            name="market",
        ),
        sa.CheckConstraint(
            "watchlist_state IN ('present', 'absent')", name="watchlist"
        ),
        sa.CheckConstraint("plan_count >= 0", name="plan_count"),
        sa.CheckConstraint("cutoff_at <= observed_at", name="cutoff"),
    )
    op.create_table(
        PLANS,
        sa.Column("id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column(
            "batch_id",
            sa.BigInteger(),
            sa.ForeignKey(f"public.{BATCHES}.id"),
            nullable=False,
        ),
        sa.Column("market", sa.String(12), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("reason_code", sa.Text(), nullable=True),
        sa.Column("rationale_codes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("quote_currency", sa.String(8), nullable=False),
        sa.Column("buy_limit_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("buy_max_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=True),
        sa.Column("notional", sa.Numeric(38, 12), nullable=True),
        sa.Column("sell_target_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("stop_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("invalidation_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("valid_until", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("budget", sa.Numeric(38, 12), nullable=False),
        sa.Column("budget_source", sa.String(10), nullable=False),
        sa.Column("data_cutoff", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("last_bar_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("mock_only", sa.Boolean(), nullable=False),
        sa.Column("atr", sa.Numeric(38, 12), nullable=True),
        sa.Column("support_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("resistance_price", sa.Numeric(38, 12), nullable=True),
        sa.Column("reason_detail", sa.Text(), nullable=True),
        sa.Column("input_sha256", sa.String(64), nullable=False),
        sa.Column("inputs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(MARKET_SYMBOL_CHECK, name="market_symbol"),
        sa.CheckConstraint("state IN ('active', 'watch')", name="state"),
        sa.CheckConstraint(ACTIVE_CHECK, name="state_fields"),
        sa.CheckConstraint(RATIONALE_CHECK, name="rationale_codes"),
        sa.CheckConstraint(
            "(buy_limit_price IS NULL OR buy_limit_price > 0) AND "
            "(buy_max_price IS NULL OR buy_max_price > 0) AND "
            "(sell_target_price IS NULL OR sell_target_price > 0) AND "
            "(stop_price IS NULL OR stop_price > 0) AND "
            "(invalidation_price IS NULL OR invalidation_price > 0) AND "
            "(quantity IS NULL OR quantity > 0) AND "
            "(notional IS NULL OR notional > 0)",
            name="positive_fields",
        ),
        sa.CheckConstraint("plan_version > 0", name="plan_version"),
        sa.CheckConstraint("budget >= 0", name="budget"),
        sa.CheckConstraint(
            "budget_source IN ('default', 'watchlist')", name="budget_source"
        ),
        sa.CheckConstraint(
            "quote_currency IN ('KRW', 'USD', 'USDT')", name="quote_currency"
        ),
        sa.CheckConstraint("input_sha256 ~ '^[0-9a-f]{64}$'", name="input_sha256"),
        sa.CheckConstraint(
            "valid_until IS NULL OR valid_until > data_cutoff", name="valid_until"
        ),
        sa.UniqueConstraint(
            "market", "symbol", "plan_version", name="uq_level_plans_version"
        ),
    )
    op.create_index("ix_level_plans_batch", PLANS, ["batch_id", "symbol"], unique=False)
    # expand-contract: contract-step 7464
    for statement in GUARD_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7464
    for statement in GRANT_DDL:
        op.execute(statement)


def downgrade() -> None:
    connection = op.get_bind()
    for table in TABLES:
        connection.execute(
            sa.text(f"LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE")
        )
    for table in TABLES:
        count = connection.execute(
            sa.text(f"SELECT count(*) FROM public.{table}")
        ).scalar_one()
        if count:
            raise RuntimeError(f"refusing to downgrade: {table} contains records")
    for table in TABLES:
        # expand-contract: contract-step 7464
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        # expand-contract: contract-step 7464
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_insert_only ON {table}")
    op.drop_index("ix_level_plans_batch", table_name=PLANS)
    op.drop_table(PLANS)
    op.drop_table(BATCHES)
    # expand-contract: contract-step 7464
    op.execute(f"DROP FUNCTION IF EXISTS public.{TRIGGER_FUNCTION}()")
