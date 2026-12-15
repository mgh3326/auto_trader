"""Allow the liquidity rationale codes on level plans (hk 9124).

Revision ID: 20261215_hk9124_liquidity_codes
Revises: 20261215_hk9058_barlab_snaps

A buy plan's quantity is capped at 1% of the median traded value of the last 20
completed bars. The rationale CHECK gains three closed codes: ``liquidity_capped``
(the cap bound), ``liquidity_unknown`` (the cap could not be computed, so the row
is not capped) and ``illiquid`` (the watch reason when the cap leaves less than
the venue minimum). No column, table, grant or trigger changes.

The CHECK is found by definition, not by name (see ``20261202_hk8005``). Downgrade
refuses while any stored plan uses a new code: the older CHECK would reject the row
and the row is the only record of why the symbol had no plan or a smaller size.
"""

# expand-contract: contract-step 9124

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261215_hk9124_liquidity_codes"
down_revision: str | Sequence[str] | None = "20261215_hk9058_barlab_snaps"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_CODES = ("liquidity_capped", "liquidity_unknown", "illiquid")

# The rationale vocabulary through hk 8497.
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
    "operator_accumulation",
)
NEW_RATIONALE_CODES = (*OLD_RATIONALE_CODES, *NEW_CODES)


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
    # expand-contract: contract-step 9124
    _swap_rationale(NEW_RATIONALE_CODES)


def downgrade() -> None:
    # expand-contract: contract-step 9124
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM public.level_plans "
        "WHERE rationale_codes && ARRAY["
        + _array(NEW_CODES)
        + "]::text[] OR reason_code = 'illiquid') THEN "
        "RAISE EXCEPTION 'level_plans rows use the hk 9124 liquidity codes; "
        "refusing to downgrade'; END IF; END $$;"
    )
    _swap_rationale(OLD_RATIONALE_CODES)
