"""Record acquisition intent references on strategy exits (hk 8078).

Revision ID: 20261202_hk8078_attributed_exit
Revises: 20261202_hk8063_reduce_intent
"""

# The test bootstrap reuses the additive SQL below.
# expand-contract: contract-step 8078
from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op

revision = "20261202_hk8078_attributed_exit"
down_revision = "20261202_hk8063_reduce_intent"
branch_labels = None
depends_on = None
_SCOPE = (
    "acquisition_intent_ids IS NULL OR (schema_version = 3 AND side = 'sell' "
    "AND level_plan_side IS NOT DISTINCT FROM 'reduce' "
    "AND CASE WHEN jsonb_typeof(acquisition_intent_ids) = 'array' "
    "THEN jsonb_array_length(acquisition_intent_ids) BETWEEN 1 AND 32 "
    "ELSE FALSE END)"
)

ALTER_DDL = (
    "ALTER TABLE review.execution_intents "
    "ADD COLUMN IF NOT EXISTS acquisition_intent_ids JSONB",
    f"""
    DO $$ BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
             WHERE conrelid = 'review.execution_intents'::regclass
               AND conname = 'ck_execution_intents_acquisition_scope'
        ) THEN
            ALTER TABLE review.execution_intents
              ADD CONSTRAINT ck_execution_intents_acquisition_scope CHECK ({_SCOPE}) NOT VALID;
        END IF;
    END $$;
    """,
    "ALTER TABLE review.execution_intents "
    "VALIDATE CONSTRAINT ck_execution_intents_acquisition_scope",
)
GRANT_DDL = """
    DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
            GRANT SELECT (acquisition_intent_ids), INSERT (acquisition_intent_ids)
                ON review.execution_intents TO at_app;
        END IF;
    END $$;
"""


def _previous_guard() -> str:
    path = Path(__file__).with_name("20261127_hk6991_intent_v3.py")
    spec = importlib.util.spec_from_file_location("hk6991_for_hk8078", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL[0]


def _attributed_guard(previous: str) -> str:
    old = (
        "OR (intent_version = 3 AND NEW.refusal_reason NOT IN "
        "('plan_version_stale', 'prior_intent_unsettled')) THEN"
    )
    if previous.count(old) != 1:
        raise RuntimeError("v3 child guard no longer has its original refusal clause")
    return previous.replace(
        old,
        """OR (intent_version = 3 AND NEW.refusal_reason NOT IN
                    ('plan_version_stale', 'prior_intent_unsettled')
                    AND NOT (
                        NEW.action = 'submit'
                        AND NEW.refusal_reason IN
                            ('attributed_exit_unproven', 'attributed_exit_below_cost',
                             'lower_guard_refused')
                        AND EXISTS (
                            SELECT 1 FROM review.execution_intents i
                             WHERE i.id = NEW.intent_id
                               AND i.acquisition_intent_ids IS NOT NULL
                        )
                    )) THEN""",
    )


GUARD_DDL = (_attributed_guard(_previous_guard()),)
DOWNGRADE_GUARD = """
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests, review.execution_intents
            IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_intents
             WHERE acquisition_intent_ids IS NOT NULL
        ) THEN
            RAISE EXCEPTION 'attributed exit intents exist; downgrade would discard their acquisition references'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$;
"""


def upgrade() -> None:
    for statement in (*ALTER_DDL, GRANT_DDL, *GUARD_DDL):
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_previous_guard())
    op.drop_constraint(
        "ck_execution_intents_acquisition_scope", "execution_intents", schema="review"
    )
    op.drop_column("execution_intents", "acquisition_intent_ids", schema="review")
