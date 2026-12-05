"""hk 8494: a plan whose computation raised is recorded as ``plan_computation_failed``.

Revision ID: 20261205_hk8494_plan_failed
Revises: 20261205_hk8471_order_requests

One symbol's plan computation that raises must not abort its market batch. The
producer records that symbol as ``watch`` with the new closed code
``plan_computation_failed`` (the exception class is logged, never stored). The
rationale CHECK lists every code, so this revision replaces it with the hk 8024
list plus the new code. No column, table, grant or trigger changes.

The CHECK is found by definition, not by name (see hk 8005): a name-based drop
can match nothing without failing.

Downgrade refuses while any row carries the new code, because the older CHECK
would reject it and the row is the only record of why that symbol had no plan.
"""

# expand-contract: contract-step 8494

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261205_hk8494_plan_failed"
down_revision: str | Sequence[str] | None = "20261205_hk8471_order_requests"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_CODE = "plan_computation_failed"

# The rationale vocabulary before this revision (hk 8024 list).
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
    "long_horizon_hold",
    "held_reduce",
    "held_sell_reservation_unread",
    "held_weak_price_basis",
    "held_net_return_below_minimum",
    "held_fully_reserved",
    "held_quantity_unknown",
    "watchlist_side_buy_only",
)
NEW_RATIONALE_CODES = (*OLD_RATIONALE_CODES, NEW_CODE)


def _array(codes: Sequence[str]) -> str:
    return ", ".join(f"'{code}'" for code in codes)


def _swap_rationale(codes: Sequence[str]) -> None:
    op.execute(
        """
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
    )
    op.execute(
        "ALTER TABLE public.level_plans ADD CONSTRAINT "
        "ck_level_plans_rationale_codes CHECK ("
        "cardinality(rationale_codes) > 0 AND rationale_codes <@ ARRAY["
        + _array(codes)
        + "]::text[])"
    )


def upgrade() -> None:
    # expand-contract: contract-step 8494
    _swap_rationale(NEW_RATIONALE_CODES)


def downgrade() -> None:
    # expand-contract: contract-step 8494
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.level_plans
                WHERE rationale_codes @> ARRAY['plan_computation_failed']::text[]
                   OR reason_code = 'plan_computation_failed'
            ) THEN
                RAISE EXCEPTION
                    'level_plans rows use plan_computation_failed; refusing to downgrade';
            END IF;
        END $$;
        """
    )
    _swap_rationale(OLD_RATIONALE_CODES)
