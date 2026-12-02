"""v3 execution intents may bind a level plan *reduce* version (hk 8063).

Revision ID: 20261202_hk8063_level_reduce_intent
Revises: 20261202_hk8027_plan_funding

hk 8004 admitted a level plan binding for buys only. A held symbol's reduce row
(hk 8003/8024) is a sell with two price legs that cannot be sent together, so each
leg is its own intent, and its plan version is delivered one way only (a resting
take-profit limit placed at the session open, or a trigger Fillwire fires). Two new
nullable columns record that on the intent:

* ``level_plan_leg``      ``target`` | ``stop``
* ``level_plan_delivery`` ``pre_submit`` | ``trigger``

``level_plan_side`` now also takes ``reduce``. The v3 shape CHECK stays an exclusive
OR of the daily_plan binding and the level plan binding; the level plan binding is
now a buy (no leg, no delivery, invalidation price below the limit) or a reduce (a
sell with a leg and a delivery, no invalidation price, no slippage, and an inventory
range of exactly ``[held - quantity, held]`` so it can never authorize more than the
position). The "v3 only" CHECK also covers the two new columns. Every existing row
satisfies both: its new columns are NULL and its binding is unchanged.

No journal guard change: ``not_sent`` is already admitted for a v3 intent with the
two v3 reasons ``plan_version_stale`` and ``prior_intent_unsettled``, and the rules
this change adds are decided at reservation, where any reason is allowed.

No new table, sequence or function, so no new grant: ``at_app`` already holds the
table-level privileges the new columns fall under (hard rule 18).

Downgrade refuses while any reduce intent exists (dropping the columns would discard
the binding of an immutable intent), then restores the hk 8004 CHECKs.
"""

# The DDL below is raw SQL kept as module constants (the test schema bootstrap
# installs the same statements), so the expand-contract lint cannot analyse this
# file and it carries the file marker. What the upgrade does to an existing table:
# adds two nullable columns and replaces two CHECKs with ones every existing row
# satisfies.
# expand-contract: contract-step 8063
from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from alembic import op

revision: str = "20261202_hk8063_level_reduce_intent"
down_revision: str | Sequence[str] | None = "20261202_hk8027_plan_funding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _hk8004() -> Any:
    path = Path(__file__).with_name("20261202_hk8004_level_intent.py")
    spec = importlib.util.spec_from_file_location("hk8004_for_hk8063", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PREVIOUS = _hk8004()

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
INTENT_PLAN_COLUMNS_V3_ONLY_SQL = (
    "schema_version = 3 OR (plan_head_id IS NULL AND plan_version IS NULL "
    "AND plan_row_key IS NULL AND plan_account_ref IS NULL "
    "AND plan_venue IS NULL AND plan_session IS NULL AND plan_action IS NULL "
    "AND invalidation_price_krw IS NULL AND level_plan_id IS NULL "
    "AND level_plan_batch_id IS NULL AND scoring_run_id IS NULL "
    "AND level_plan_side IS NULL AND level_plan_leg IS NULL "
    "AND level_plan_delivery IS NULL)"
)

_REDUCE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("level_plan_leg", "TEXT"),
    ("level_plan_delivery", "TEXT"),
)

_swap_check = _PREVIOUS._swap_check

#: One statement per entry. The test schema bootstrap installs these too.
ALTER_DDL: tuple[str, ...] = (
    *(
        f"ALTER TABLE review.execution_intents ADD COLUMN IF NOT EXISTS {name} {kind}"
        for name, kind in _REDUCE_COLUMNS
    ),
    *_swap_check(
        "execution_intents", "ck_execution_intents_v3_shape", INTENT_V3_SHAPE_SQL
    ),
    *_swap_check(
        "execution_intents",
        "ck_execution_intents_plan_columns_v3_only",
        INTENT_PLAN_COLUMNS_V3_ONLY_SQL,
    ),
)

DOWNGRADE_GUARD: str = """
    DO $$
    BEGIN
        LOCK TABLE review.execution_child_requests, review.execution_intents
            IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_intents
             WHERE level_plan_leg IS NOT NULL OR level_plan_delivery IS NOT NULL
                OR level_plan_side = 'reduce'
        ) THEN
            RAISE EXCEPTION 'level plan reduce execution intents exist; export and clear them before downgrading'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END;
    $$
"""

_DOWNGRADE_DDL: tuple[str, ...] = (
    *_swap_check(
        "execution_intents",
        "ck_execution_intents_plan_columns_v3_only",
        _PREVIOUS.INTENT_PLAN_COLUMNS_V3_ONLY_SQL,
    ),
    *_swap_check(
        "execution_intents",
        "ck_execution_intents_v3_shape",
        _PREVIOUS.INTENT_V3_SHAPE_SQL,
    ),
    *(
        f"ALTER TABLE review.execution_intents DROP COLUMN IF EXISTS {name}"
        for name, _ in _REDUCE_COLUMNS
    ),
)


def upgrade() -> None:
    for statement in ALTER_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    for statement in _DOWNGRADE_DDL:
        op.execute(statement)
