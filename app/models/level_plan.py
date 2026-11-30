"""Level-plan append-only tables (hk 7464) in the public schema."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from app.models.base import Base
from app.services.level_plans.vocabulary import (
    MARKETS,
    PLAN_STATES,
    QUOTE_CURRENCY,
    RATIONALE_CODES,
)


def _vocabulary(column: str, words: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(word) for word in words)})"


#: One row belongs to exactly one market, so the market/symbol clauses are
#: alternatives — the same text the migration writes (a parity test compares
#: them). Joining these clauses with AND would reject every row.
MARKET_SYMBOL_CHECK = (
    "(market IN ('kr','kr_nxt') AND symbol ~ '^[0-9A-Z]{6}$') OR "
    "(market IN ('us','us_day') AND symbol ~ '^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$') OR "
    "(market = 'upbit' AND symbol ~ '^KRW-[A-Z0-9]{1,20}$') OR "
    "(market = 'binance' AND symbol ~ '^[A-Z0-9]{5,20}$')"
)

batches = Table(
    "level_plan_batches",
    Base.metadata,
    Column("id", BigInteger, primary_key=True),
    Column("market", String(12), nullable=False),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("cutoff_at", DateTime(timezone=True), nullable=False),
    Column("session_date", Date, nullable=False),
    Column("rules_version", String(40), nullable=False),
    Column("params", JSONB, nullable=False),
    Column("watchlist_state", String(10), nullable=False),
    Column(
        "warnings", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    ),
    Column("plan_count", Integer, nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    ),
    CheckConstraint(_vocabulary("market", MARKETS), name="market"),
    CheckConstraint("watchlist_state IN ('present', 'absent')", name="watchlist"),
    CheckConstraint("plan_count >= 0", name="plan_count"),
    CheckConstraint("cutoff_at <= observed_at", name="cutoff"),
)

plans = Table(
    "level_plans",
    Base.metadata,
    Column("id", BigInteger, primary_key=True),
    Column(
        "batch_id",
        BigInteger,
        ForeignKey("level_plan_batches.id"),
        nullable=False,
    ),
    Column("market", String(12), nullable=False),
    Column("symbol", String(64), nullable=False),
    Column("plan_version", Integer, nullable=False),
    Column("state", String(8), nullable=False),
    Column("reason_code", Text),
    Column("rationale_codes", ARRAY(Text), nullable=False),
    Column("quote_currency", String(8), nullable=False),
    Column("buy_limit_price", Numeric(38, 12)),
    Column("buy_max_price", Numeric(38, 12)),
    Column("quantity", Numeric(38, 18)),
    Column("notional", Numeric(38, 12)),
    Column("sell_target_price", Numeric(38, 12)),
    Column("stop_price", Numeric(38, 12)),
    Column("invalidation_price", Numeric(38, 12)),
    Column("valid_until", DateTime(timezone=True)),
    Column("budget", Numeric(38, 12), nullable=False),
    Column("budget_source", String(10), nullable=False),
    Column("data_cutoff", DateTime(timezone=True), nullable=False),
    Column("last_bar_at", DateTime(timezone=True)),
    Column("mock_only", Boolean, nullable=False),
    Column("atr", Numeric(38, 12)),
    Column("support_price", Numeric(38, 12)),
    Column("resistance_price", Numeric(38, 12)),
    Column("reason_detail", Text),
    Column("input_sha256", String(64), nullable=False),
    Column("inputs", JSONB, nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    ),
    CheckConstraint(MARKET_SYMBOL_CHECK, name="market_symbol"),
    CheckConstraint(_vocabulary("state", PLAN_STATES), name="state"),
    CheckConstraint(
        "(state = 'active') = ("
        "buy_limit_price IS NOT NULL AND buy_max_price IS NOT NULL AND "
        "quantity IS NOT NULL AND notional IS NOT NULL AND "
        "sell_target_price IS NOT NULL AND stop_price IS NOT NULL AND "
        "invalidation_price IS NOT NULL AND valid_until IS NOT NULL AND "
        "reason_code IS NULL) AND "
        "(state = 'watch') = (reason_code IS NOT NULL)",
        name="state_fields",
    ),
    CheckConstraint(
        "cardinality(rationale_codes) > 0 AND rationale_codes <@ ARRAY["
        + ", ".join(repr(code) for code in RATIONALE_CODES)
        + "]::text[]",
        name="rationale_codes",
    ),
    CheckConstraint(
        "(buy_limit_price IS NULL OR buy_limit_price > 0) AND "
        "(buy_max_price IS NULL OR buy_max_price > 0) AND "
        "(sell_target_price IS NULL OR sell_target_price > 0) AND "
        "(stop_price IS NULL OR stop_price > 0) AND "
        "(invalidation_price IS NULL OR invalidation_price > 0) AND "
        "(quantity IS NULL OR quantity > 0) AND "
        "(notional IS NULL OR notional > 0)",
        name="positive_fields",
    ),
    CheckConstraint("plan_version > 0", name="plan_version"),
    CheckConstraint("budget >= 0", name="budget"),
    CheckConstraint(
        _vocabulary(
            "budget_source",
            ("default", "watchlist"),
        ),
        name="budget_source",
    ),
    CheckConstraint(
        "quote_currency IN ("
        + ", ".join(repr(value) for value in sorted(set(QUOTE_CURRENCY.values())))
        + ")",
        name="quote_currency",
    ),
    CheckConstraint("input_sha256 ~ '^[0-9a-f]{64}$'", name="input_sha256"),
    CheckConstraint(
        "valid_until IS NULL OR valid_until > data_cutoff", name="valid_until"
    ),
    UniqueConstraint("market", "symbol", "plan_version", name="uq_level_plans_version"),
)

Index("ix_level_plans_batch", plans.c.batch_id, plans.c.symbol)
