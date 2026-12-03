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
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from app.models.base import Base
from app.services.level_plans.vocabulary import (
    ACCOUNT_TYPES,
    HORIZONS,
    JUDGEMENTS,
    MARKET_VENUE_SESSIONS,
    MARKETS,
    PLAN_SESSIONS,
    PLAN_SIDES,
    PLAN_STATES,
    PLAN_VENUES,
    PRICE_METHODS,
    QUOTE_CURRENCY,
    RATIONALE_CODES,
    THESIS_STATES,
    TRIGGER_KINDS,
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

#: hk 8002 v2 CHECK expressions. A row stored before v2 has every v2 column NULL
#: (``side IS NULL``); a v2 row has the whole group. The migration writes the same
#: text and a parity test compares them.
V2_GROUP_COLUMNS = (
    "session",
    "venue",
    "account_type",
    "side",
    "rule_version",
    "horizon",
)
V2_ORDER_COLUMNS = (
    "trigger_kind",
    "trigger_params",
    "price_method",
    "price_lower",
    "price_upper",
)


def _all_null(columns: tuple[str, ...]) -> str:
    return " AND ".join(f"{column} IS NULL" for column in columns)


def _all_not_null(columns: tuple[str, ...]) -> str:
    return " AND ".join(f"{column} IS NOT NULL" for column in columns)


def _nullable_vocabulary(column: str, words: tuple[str, ...]) -> str:
    return f"{column} IS NULL OR {_vocabulary(column, words)}"


#: An active row carries its levels and a quantity; a buy-side (or pre-v2) row
#: also its buy zone, a reduce row (hk 8024) none. ``IS NOT DISTINCT FROM`` keeps a
#: NULL side from turning the whole CHECK into NULL, which would pass.
STATE_FIELDS_CHECK = (
    "(state = 'active') = ("
    "quantity IS NOT NULL AND notional IS NOT NULL AND "
    "sell_target_price IS NOT NULL AND stop_price IS NOT NULL AND "
    "invalidation_price IS NOT NULL AND valid_until IS NOT NULL AND "
    "reason_code IS NULL AND "
    "(side IS NOT DISTINCT FROM 'reduce' OR "
    "(buy_limit_price IS NOT NULL AND buy_max_price IS NOT NULL))) AND "
    "(state = 'watch') = (reason_code IS NOT NULL)"
)

V2_CHECKS: dict[str, str] = {
    "v2_session": _nullable_vocabulary("session", PLAN_SESSIONS),
    "v2_venue": _nullable_vocabulary("venue", PLAN_VENUES),
    "v2_account_type": _nullable_vocabulary("account_type", ACCOUNT_TYPES),
    "v2_side": _nullable_vocabulary("side", PLAN_SIDES),
    "v2_horizon": _nullable_vocabulary("horizon", HORIZONS),
    "v2_judgement": _nullable_vocabulary("judgement", JUDGEMENTS),
    "v2_thesis_state": _nullable_vocabulary("thesis_state", THESIS_STATES),
    "v2_trigger_kind": _nullable_vocabulary("trigger_kind", TRIGGER_KINDS),
    "v2_price_method": _nullable_vocabulary("price_method", PRICE_METHODS),
    "v2_market_venue_session": (
        "session IS NULL OR (market, venue, session) IN ("
        + ", ".join(
            f"({market!r}, {venue!r}, {session!r})"
            for market, venue, session in MARKET_VENUE_SESSIONS
        )
        + ")"
    ),
    "v2_group": (
        "("
        + _all_null(V2_GROUP_COLUMNS)
        + ") OR ("
        + _all_not_null(V2_GROUP_COLUMNS)
        + ")"
    ),
    "v2_account_mock": (
        "account_type IS NULL OR ((account_type = 'live') = (NOT mock_only))"
    ),
    "v2_order_fields": (
        "side IS NULL OR (state = 'active' AND "
        + _all_not_null(V2_ORDER_COLUMNS)
        + ") OR (state = 'watch' AND "
        + _all_null(V2_ORDER_COLUMNS)
        + ")"
    ),
    "v2_price_bounds": (
        "(price_lower IS NULL OR price_lower > 0) AND "
        "(price_upper IS NULL OR price_upper >= price_lower)"
    ),
    "v2_trigger_params": (
        "trigger_params IS NULL OR jsonb_typeof(trigger_params) = 'object'"
    ),
    # hk 8003: parameters of the order price method. The reduce method must carry
    # the stop and the slippage bound its lower bound was built from.
    "v2_price_params": (
        "(price_params IS NULL OR (jsonb_typeof(price_params) = 'object' AND "
        "state = 'active')) AND (price_method IS DISTINCT FROM 'limit_at_bid' OR "
        "(price_params ->> 'max_slippage_bps' IS NOT NULL AND "
        "price_params ->> 'stop_price' IS NOT NULL))"
    ),
    # hk 8024: a reduce row never carries a buy zone.
    "v2_reduce_buy_zone": (
        "side IS DISTINCT FROM 'reduce' OR "
        "(buy_limit_price IS NULL AND buy_max_price IS NULL)"
    ),
    "v2_long_horizon": (
        "horizon IS NULL OR (horizon = 'long' AND thesis_state IS NOT NULL AND "
        "next_review_date IS NOT NULL) OR (horizon = 'short' AND "
        "judgement IS NULL AND thesis_state IS NULL AND next_review_date IS NULL)"
    ),
}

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
    # hk 8002: v2 plumbing. All NULL on a row stored before v2.
    Column("scoring_run_id", UUID(as_uuid=False)),
    Column("session", String(12)),
    Column("venue", String(8)),
    Column("account_type", String(8)),
    Column("side", String(8)),
    Column("rule_version", String(40)),
    Column("horizon", String(8)),
    Column("trigger_kind", String(24)),
    Column("trigger_params", JSONB),
    Column("price_method", String(16)),
    Column("price_lower", Numeric(38, 12)),
    Column("price_upper", Numeric(38, 12)),
    Column("price_params", JSONB),
    Column("judgement", String(8)),
    Column("thesis_state", String(12)),
    Column("next_review_date", Date),
    CheckConstraint(MARKET_SYMBOL_CHECK, name="market_symbol"),
    CheckConstraint(_vocabulary("state", PLAN_STATES), name="state"),
    CheckConstraint(STATE_FIELDS_CHECK, name="state_fields"),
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
    *(CheckConstraint(expression, name=name) for name, expression in V2_CHECKS.items()),
    # hk 8003: a batch that restates a plan keeps its version, so a version is no
    # longer unique per symbol; a batch holds one row per symbol.
    UniqueConstraint("batch_id", "symbol", name="uq_level_plans_batch_symbol"),
)

Index("ix_level_plans_batch", plans.c.batch_id, plans.c.symbol)
Index(
    "ix_level_plans_market_symbol_version",
    plans.c.market,
    plans.c.symbol,
    plans.c.plan_version,
)
Index(
    "ix_level_plans_scoring_run",
    plans.c.scoring_run_id,
    postgresql_where=plans.c.scoring_run_id.isnot(None),
)
