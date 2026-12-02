"""hk 8003: level plan v2 rule — new trigger kinds, price methods and one reason.

Revision ID: 20261202_hk8003_plan_v2_rule
Revises: 20261202_hk8012_attempts

The v2 buy and reduce rules (``app/services/level_plans/trigger_rules.py``) name
the book quote a trigger reads and how the order is priced, so three closed
vocabularies grow, and the order price method gets a parameter column. No table,
grant or trigger changes.

* ``plan_version`` advances only when a row's execution fields change (direction:
  hk 8003 follow-up from Fillwire), so a new batch restating a plan reuses the
  version. The unique constraint on ``(market, symbol, plan_version)`` therefore
  becomes a plain index and ``(batch_id, symbol)`` — one row per symbol per batch,
  which the writer already guarantees — takes over uniqueness.
* ``price_params`` (new, nullable jsonb): parameters of the order price method.
  The reduce method (``limit_at_bid``) stores the stop and the maximum slippage
  (``max_slippage_bps``) its lower bound was built from; a CHECK requires both
  for that method and allows the column only on an ``active`` row.

* ``trigger_kind`` adds ``ask_at_or_below`` (buy) and ``bid_target_or_stop``
  (reduce); ``price_at_or_below`` / ``price_at_or_above`` stay, rows stored by
  hk 8002 use them.
* ``price_method`` adds ``limit_at_plan`` (buy) and ``limit_at_bid`` (reduce);
  ``limit_zone`` stays.
* the rationale vocabulary adds ``long_horizon_hold``: a long-horizon hold starts
  no order, so it is a ``watch`` row and a watch row needs a reason code.

The CHECKs are added ``NOT VALID`` and validated by the next statement; each only
widens a list, so every existing row satisfies it and the table (append-only,
small) is scanned once.

The rationale CHECK is found by definition, not by name (see hk 8005): a
constraint created with an already-prefixed name picks up the ``ck_`` naming
convention twice, so a name-based drop can match nothing without failing. The two
vocabulary CHECKs were created by hk 8002 with their final names in raw SQL, so
they are dropped by that exact name.

Downgrade refuses while any row uses a word the older CHECKs reject.
"""

# expand-contract: contract-step 8003
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261202_hk8003_plan_v2_rule"
down_revision: str | Sequence[str] | None = "20261202_hk8012_attempts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "level_plans"

OLD_TRIGGER_KINDS = ("price_at_or_below", "price_at_or_above")
NEW_TRIGGER_KINDS = (*OLD_TRIGGER_KINDS, "ask_at_or_below", "bid_target_or_stop")
OLD_PRICE_METHODS = ("limit_zone",)
NEW_PRICE_METHODS = (*OLD_PRICE_METHODS, "limit_at_plan", "limit_at_bid")

OLD_RATIONALE_CODES = (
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
    "scoring_run_excluded",
)
NEW_RATIONALE_CODES = (*OLD_RATIONALE_CODES, "long_horizon_hold")

#: Constraint short name -> (old words, new words).
VOCABULARY_CHECKS = {
    "v2_trigger_kind": ("trigger_kind", OLD_TRIGGER_KINDS, NEW_TRIGGER_KINDS),
    "v2_price_method": ("price_method", OLD_PRICE_METHODS, NEW_PRICE_METHODS),
}

_DROP_RATIONALE = """
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'public.level_plans'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%rationale_codes <@%'
    LOOP
        EXECUTE format(
            'ALTER TABLE public.level_plans DROP CONSTRAINT %I', c.conname
        );
    END LOOP;
END $$;
"""


def _vocabulary_check(column: str, words: tuple[str, ...]) -> str:
    return f"{column} IS NULL OR {column} IN ({', '.join(repr(w) for w in words)})"


def _rationale_check(codes: tuple[str, ...]) -> str:
    return (
        "cardinality(rationale_codes) > 0 AND rationale_codes <@ ARRAY["
        + ",".join(repr(code) for code in codes)
        + "]::text[]"
    )


def _swap_vocabulary(which: int) -> None:
    for name, (column, old, new) in VOCABULARY_CHECKS.items():
        words = new if which else old
        # expand-contract: contract-step 8003
        op.execute(
            f"ALTER TABLE public.{TABLE} DROP CONSTRAINT IF EXISTS ck_{TABLE}_{name}"
        )
        # expand-contract: contract-step 8003
        op.execute(
            f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_{name} "
            f"CHECK ({_vocabulary_check(column, words)}) NOT VALID"
        )
        # expand-contract: contract-step 8003
        op.execute(f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_{name}")


def _swap_rationale(codes: tuple[str, ...]) -> None:
    # expand-contract: contract-step 8003
    op.execute(_DROP_RATIONALE)
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_rationale_codes "
        f"CHECK ({_rationale_check(codes)}) NOT VALID"
    )
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_rationale_codes"
    )


#: The ``price_params`` CHECK; the model carries the same text.
PRICE_PARAMS_CHECK = (
    "(price_params IS NULL OR (jsonb_typeof(price_params) = 'object' AND "
    "state = 'active')) AND (price_method IS DISTINCT FROM 'limit_at_bid' OR "
    "(price_params ->> 'max_slippage_bps' IS NOT NULL AND "
    "price_params ->> 'stop_price' IS NOT NULL))"
)


_DROP_VERSION_UNIQUE = """
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'public.level_plans'::regclass
          AND contype = 'u'
          AND pg_get_constraintdef(oid) = 'UNIQUE (market, symbol, plan_version)'
    LOOP
        EXECUTE format(
            'ALTER TABLE public.level_plans DROP CONSTRAINT %I', c.conname
        );
    END LOOP;
END $$;
"""


def upgrade() -> None:
    # Add the new uniqueness before dropping the old one.
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT uq_level_plans_batch_symbol "
        "UNIQUE (batch_id, symbol)"
    )
    op.create_index(
        "ix_level_plans_market_symbol_version",
        TABLE,
        ["market", "symbol", "plan_version"],
    )
    # expand-contract: contract-step 8003
    op.execute(_DROP_VERSION_UNIQUE)
    op.add_column(
        TABLE,
        sa.Column(
            "price_params", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
    )
    _swap_vocabulary(1)
    _swap_rationale(NEW_RATIONALE_CODES)
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_v2_price_params "
        f"CHECK ({PRICE_PARAMS_CHECK}) NOT VALID"
    )
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_v2_price_params"
    )


def downgrade() -> None:
    new_kinds = ", ".join(repr(w) for w in NEW_TRIGGER_KINDS[len(OLD_TRIGGER_KINDS) :])
    new_methods = ", ".join(
        repr(w) for w in NEW_PRICE_METHODS[len(OLD_PRICE_METHODS) :]
    )
    # expand-contract: contract-step 8003
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.{TABLE}
                GROUP BY market, symbol, plan_version HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION
                    'level_plans rows share a plan_version; refusing to downgrade';
            END IF;
            IF EXISTS (
                SELECT 1 FROM public.{TABLE}
                WHERE trigger_kind IN ({new_kinds})
                   OR price_method IN ({new_methods})
                   OR rationale_codes @> ARRAY['long_horizon_hold']::text[]
                   OR reason_code = 'long_horizon_hold'
                   OR price_params IS NOT NULL
            ) THEN
                RAISE EXCEPTION
                    'level_plans rows use the hk 8003 rule vocabulary; refusing to downgrade';
            END IF;
        END $$;
        """
    )
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} DROP CONSTRAINT IF EXISTS ck_{TABLE}_v2_price_params"
    )
    _swap_vocabulary(0)
    _swap_rationale(OLD_RATIONALE_CODES)
    op.drop_column(TABLE, "price_params")
    op.drop_index("ix_level_plans_market_symbol_version", table_name=TABLE)
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT uq_level_plans_version "
        "UNIQUE (market, symbol, plan_version)"
    )
    # expand-contract: contract-step 8003
    op.execute(
        f"ALTER TABLE public.{TABLE} DROP CONSTRAINT uq_level_plans_batch_symbol"
    )
