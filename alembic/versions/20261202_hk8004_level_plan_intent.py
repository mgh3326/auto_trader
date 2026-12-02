"""v3 execution intents may bind a level plan version (hk 8004).

Revision ID: 20261202_hk8004_level_plan_intent
Revises: 20261202_hk8012_attempts

``review.execution_intents`` keeps ``schema_version`` 3 (a v1-shaped kis_mock KRX
intent bound to one plan row, hk 6991) and admits a second, mutually exclusive
binding: a ``public.level_plans`` row. The new nullable columns name the plan
row, its batch, the candidate-scoring run that fed it and the row's side; the
plan version, account reference, venue, session and invalidation price reuse the
v3 lock-identity columns, so both bindings serialize on one per-row lock
(``daily_plan.row_lock``). There is no foreign key: the plan tables are
append-only and the issuer reads the row before it stores the intent.

Additive. The v3 shape CHECK is replaced by one that is an exclusive OR of the
two bindings (the daily_plan branch is the hk 6991 text, with the level columns
required NULL), and the "v3 only" CHECK also covers the new columns, so a v1 or
v2 row can carry none of them. Every existing row satisfies both: its new columns
are NULL.

No journal guard change: ``not_sent`` is already admitted for a v3 intent with
the two v3 reasons ``plan_version_stale`` and ``prior_intent_unsettled``, which
are exactly the refusals a level plan intent gets.

No new table, sequence or function, so no new grant: ``at_app`` already holds the
table-level privileges the new columns fall under (hard rule 18).

Downgrade refuses while any level plan intent exists (dropping the columns would
discard the binding of an immutable intent), then restores the hk 6991 CHECKs.
"""

# The DDL below is raw SQL kept as module constants (the test schema bootstrap
# installs the same statements), so the expand-contract lint cannot analyse this
# file and it carries the file marker. What the upgrade does to an existing
# table: adds four nullable columns and replaces two CHECKs with ones every
# existing row satisfies.
# expand-contract: contract-step 8004
from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from alembic import op

revision: str = "20261202_hk8004_level_plan_intent"
down_revision: str | Sequence[str] | None = "20261202_hk8012_attempts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _hk6991() -> Any:
    path = Path(__file__).with_name("20261127_hk6991_intent_v3.py")
    spec = importlib.util.spec_from_file_location("hk6991_for_hk8004", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PREVIOUS = _hk6991()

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
    "AND (plan_action = 'trim') = (side = 'sell') "
    "AND (plan_action = 'trim') = (invalidation_price_krw IS NULL) "
    "AND (invalidation_price_krw IS NULL "
    "OR invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1)) "
    "OR (plan_head_id IS NULL AND plan_row_key IS NULL AND plan_action IS NULL "
    "AND level_plan_id IS NOT NULL AND level_plan_id > 0 "
    "AND level_plan_batch_id IS NOT NULL AND level_plan_batch_id > 0 "
    "AND scoring_run_id IS NOT NULL "
    "AND level_plan_side IS NOT NULL AND level_plan_side = 'buy' "
    "AND side = 'buy' AND invalidation_price_krw IS NOT NULL "
    "AND invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1)))"
)
INTENT_PLAN_COLUMNS_V3_ONLY_SQL = (
    "schema_version = 3 OR (plan_head_id IS NULL AND plan_version IS NULL "
    "AND plan_row_key IS NULL AND plan_account_ref IS NULL "
    "AND plan_venue IS NULL AND plan_session IS NULL AND plan_action IS NULL "
    "AND invalidation_price_krw IS NULL AND level_plan_id IS NULL "
    "AND level_plan_batch_id IS NULL AND scoring_run_id IS NULL "
    "AND level_plan_side IS NULL)"
)

_LEVEL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("level_plan_id", "BIGINT"),
    ("level_plan_batch_id", "BIGINT"),
    ("scoring_run_id", "UUID"),
    ("level_plan_side", "TEXT"),
)

_swap_check = _PREVIOUS._swap_check

#: One statement per entry. The test schema bootstrap installs these too.
ALTER_DDL: tuple[str, ...] = (
    *(
        f"ALTER TABLE review.execution_intents ADD COLUMN IF NOT EXISTS {name} {kind}"
        for name, kind in _LEVEL_COLUMNS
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
             WHERE level_plan_id IS NOT NULL OR level_plan_batch_id IS NOT NULL
                OR scoring_run_id IS NOT NULL OR level_plan_side IS NOT NULL
        ) THEN
            RAISE EXCEPTION 'level plan execution intents exist; export and clear them before downgrading'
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
        for name, _ in _LEVEL_COLUMNS
    ),
)


def upgrade() -> None:
    for statement in ALTER_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    for statement in _DOWNGRADE_DDL:
        op.execute(statement)
