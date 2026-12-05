"""Allow the operator accumulation rationale on level plans (hk 8497).

Revision ID: 20261205_hk8497_accumulation
Revises: 20261205_hk8494_plan_failed

The rationale CHECK gains one code. Downgrade refuses while stored plans use it.
"""

# expand-contract: contract-step 8497

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261205_hk8497_accumulation"
down_revision: str | Sequence[str] | None = "20261205_hk8494_plan_failed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_CODE = "operator_accumulation"

# The rationale vocabulary through hk 8494.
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
    "plan_computation_failed",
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
    # expand-contract: contract-step 8497
    _swap_rationale(NEW_RATIONALE_CODES)


def downgrade() -> None:
    # expand-contract: contract-step 8497
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.level_plans
                WHERE rationale_codes @> ARRAY['operator_accumulation']::text[]
            ) THEN
                RAISE EXCEPTION
                    'level_plans rows use operator_accumulation; refusing to downgrade';
            END IF;
        END $$;
        """
    )
    _swap_rationale(OLD_RATIONALE_CODES)
