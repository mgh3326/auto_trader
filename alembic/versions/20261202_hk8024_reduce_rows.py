"""hk 8024: reduce rows for held positions — no buy zone, held reason codes.

Revision ID: 20261202_hk8024_reduce_rows
Revises: 20261202_hk8003_plan_v2_rule

The producer now writes, for each held symbol of a scoring run's sell board, one
reduce row (state ``active``, side ``reduce``) or a hold/watch row instead of a
buy-zone plan. Two changes to the table follow; no column, grant or trigger moves.

* ``state_fields``: an ``active`` row had to carry ``buy_limit_price`` and
  ``buy_max_price``. A reduce row has no buy zone, so those two are required of an
  active row only when it is not a reduce row. ``side IS NOT DISTINCT FROM
  'reduce'`` is used (not ``side = 'reduce'``) so a row stored before v2, whose
  side is NULL, still has to carry its buy zone: a NULL comparison would make the
  whole CHECK evaluate to NULL, which passes.
* ``v2_reduce_buy_zone`` (new): a reduce row never carries a buy zone, so a reader
  of the v1 shape cannot mistake a held position for a buy.
* the rationale vocabulary grows by seven codes (``held_*`` and
  ``watchlist_side_buy_only``).

The ``state_fields`` and rationale CHECKs are found by definition, not by name (see
hk 8005 and hk 8003: a name-based drop can match nothing without failing). The new
CHECKs are added ``NOT VALID`` and validated by the next statement; each only
relaxes or adds a clause no stored row can violate (no stored row is a reduce row),
so the append-only table is scanned once.

Downgrade refuses while any row is an ``active`` reduce row or uses a new code.
"""

# expand-contract: contract-step 8024
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261202_hk8024_reduce_rows"
down_revision: str | Sequence[str] | None = "20261202_hk8003_plan_v2_rule"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "level_plans"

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
)
NEW_CODES = (
    "held_reduce",
    "held_sell_reservation_unread",
    "held_weak_price_basis",
    "held_net_return_below_minimum",
    "held_fully_reserved",
    "held_quantity_unknown",
    "watchlist_side_buy_only",
)
NEW_RATIONALE_CODES = (*OLD_RATIONALE_CODES, *NEW_CODES)

#: The hk 7464 ``state_fields`` text, restored by the downgrade.
OLD_STATE_FIELDS = (
    "(state = 'active') = ("
    "buy_limit_price IS NOT NULL AND buy_max_price IS NOT NULL AND "
    "quantity IS NOT NULL AND notional IS NOT NULL AND "
    "sell_target_price IS NOT NULL AND stop_price IS NOT NULL AND "
    "invalidation_price IS NOT NULL AND valid_until IS NOT NULL AND "
    "reason_code IS NULL) AND "
    "(state = 'watch') = (reason_code IS NOT NULL)"
)
#: The model carries the same text; a parity test compares them.
NEW_STATE_FIELDS = (
    "(state = 'active') = ("
    "quantity IS NOT NULL AND notional IS NOT NULL AND "
    "sell_target_price IS NOT NULL AND stop_price IS NOT NULL AND "
    "invalidation_price IS NOT NULL AND valid_until IS NOT NULL AND "
    "reason_code IS NULL AND "
    "(side IS NOT DISTINCT FROM 'reduce' OR "
    "(buy_limit_price IS NOT NULL AND buy_max_price IS NOT NULL))) AND "
    "(state = 'watch') = (reason_code IS NOT NULL)"
)
REDUCE_BUY_ZONE = (
    "side IS DISTINCT FROM 'reduce' OR "
    "(buy_limit_price IS NULL AND buy_max_price IS NULL)"
)

_DROP_STATE_FIELDS = """
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'public.level_plans'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%buy_limit_price IS NOT NULL%'
    LOOP
        EXECUTE format(
            'ALTER TABLE public.level_plans DROP CONSTRAINT %I', c.conname
        );
    END LOOP;
END $$;
"""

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


def _rationale_check(codes: tuple[str, ...]) -> str:
    return (
        "cardinality(rationale_codes) > 0 AND rationale_codes <@ ARRAY["
        + ",".join(repr(code) for code in codes)
        + "]::text[]"
    )


def _swap_state_fields(expression: str) -> None:
    # expand-contract: contract-step 8024
    op.execute(_DROP_STATE_FIELDS)
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_state_fields "
        f"CHECK ({expression}) NOT VALID"
    )
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_state_fields"
    )


def _swap_rationale(codes: tuple[str, ...]) -> None:
    # expand-contract: contract-step 8024
    op.execute(_DROP_RATIONALE)
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_rationale_codes "
        f"CHECK ({_rationale_check(codes)}) NOT VALID"
    )
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_rationale_codes"
    )


def upgrade() -> None:
    _swap_state_fields(NEW_STATE_FIELDS)
    _swap_rationale(NEW_RATIONALE_CODES)
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} ADD CONSTRAINT ck_{TABLE}_v2_reduce_buy_zone "
        f"CHECK ({REDUCE_BUY_ZONE}) NOT VALID"
    )
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} VALIDATE CONSTRAINT ck_{TABLE}_v2_reduce_buy_zone"
    )


def downgrade() -> None:
    new_codes = ", ".join(repr(code) for code in NEW_CODES)
    # expand-contract: contract-step 8024
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.{TABLE}
                WHERE (state = 'active' AND side = 'reduce')
                   OR rationale_codes && ARRAY[{new_codes}]::text[]
                   OR reason_code IN ({new_codes})
            ) THEN
                RAISE EXCEPTION
                    'level_plans rows use the hk 8024 reduce rows; refusing to downgrade';
            END IF;
        END $$;
        """
    )
    # expand-contract: contract-step 8024
    op.execute(
        f"ALTER TABLE public.{TABLE} DROP CONSTRAINT IF EXISTS "
        f"ck_{TABLE}_v2_reduce_buy_zone"
    )
    _swap_rationale(OLD_RATIONALE_CODES)
    _swap_state_fields(OLD_STATE_FIELDS)
