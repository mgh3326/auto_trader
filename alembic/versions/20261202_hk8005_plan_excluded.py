"""hk 8005: level plans may record ``scoring_run_excluded`` as a watch reason.

Revision ID: 20261202_hk8005_plan_excluded
Revises: 20261202_hk7901_kr_rsi_5m

A symbol the candidate-scoring run kept off its buy board never yields a buy
plan; it is recorded as ``watch`` with the run's exclusion reason in
``reason_detail``. The one new closed code is ``scoring_run_excluded``. The
rationale CHECK lists every code, so this revision replaces it with the old
list plus the new code. No column, table, grant or trigger changes.

The CHECK is found by definition, not by name: an earlier revision (hk 7868)
showed that a constraint created with an already-prefixed name picks up the
``ck_`` naming convention twice, so a name-based ``DROP ... IF EXISTS`` can
match nothing without failing.

Downgrade refuses while any plan row carries the new code (the older CHECK
would reject it, and the row is the only record of why the symbol had no plan).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261202_hk8005_plan_excluded"
down_revision: str | Sequence[str] | None = "20261202_hk7901_kr_rsi_5m"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_CODE = "scoring_run_excluded"
CONSTRAINT = "ck_level_plans_rationale_codes"

#: The closed vocabulary before this revision (hk 7464).
PREVIOUS_VALUES = (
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
RATIONALE_VALUES = (*PREVIOUS_VALUES, NEW_CODE)


def _check(values: Sequence[str]) -> str:
    return (
        "cardinality(rationale_codes) > 0 AND rationale_codes <@ ARRAY["
        + ",".join(f"'{value}'" for value in values)
        + "]::text[]"
    )


def _replace(values: Sequence[str]) -> list[str]:
    drop = """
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
    add = (
        f"ALTER TABLE public.level_plans ADD CONSTRAINT {CONSTRAINT} "
        f"CHECK ({_check(values)})"
    )
    return [drop, add]


def upgrade() -> None:
    for statement in _replace(RATIONALE_VALUES):
        op.execute(statement)


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.level_plans
                WHERE rationale_codes @> ARRAY['{NEW_CODE}']::text[]
                   OR reason_code = '{NEW_CODE}'
            ) THEN
                RAISE EXCEPTION
                    'level_plans rows use {NEW_CODE}; refusing to downgrade';
            END IF;
        END $$;
        """
    )
    for statement in _replace(PREVIOUS_VALUES):
        op.execute(statement)
