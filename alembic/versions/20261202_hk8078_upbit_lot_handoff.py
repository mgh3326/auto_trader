"""Journal a proven unsent Upbit lot-floor refusal (hk 8078).

Revision ID: 20261202_hk8078_upbit_handoff
Revises: 20261202_hk8063_reduce_intent
"""

# The trigger SQL derives from the historical guard and is reused in test bootstrap.
# expand-contract: contract-step 8078
from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op

revision = "20261202_hk8078_upbit_handoff"
down_revision = "20261202_hk8063_reduce_intent"
branch_labels = None
depends_on = None

UPBIT_LOT_NOT_SENT_REASON = "loss_sell_requires_card"


def _previous_guard() -> str:
    path = Path(__file__).with_name("20261127_hk6991_intent_v3.py")
    spec = importlib.util.spec_from_file_location("hk6991_for_hk8078", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL[0]


def _upbit_lot_guard(previous: str) -> str:
    start = "intent_version = 2 AND NEW.refusal_reason NOT IN "
    end = "))\n               OR (intent_version = 3"
    if previous.count(start) != 1 or previous.count(end) != 1:
        raise RuntimeError("v2 child guard no longer has its original refusal clause")
    return previous.replace(
        end,
        f""")
               AND NOT (
                    NEW.action = 'submit'
                    AND NEW.refusal_reason = '{UPBIT_LOT_NOT_SENT_REASON}'
                    AND EXISTS (
                        SELECT 1 FROM review.execution_intents i
                         WHERE i.id = NEW.intent_id AND i.account = 'upbit_live'
                           AND i.execution_mode = 'live' AND i.side = 'sell'
                           AND i.origin = 'strategy'
                    )
               ))
               OR (intent_version = 3""",
    )


GUARD_DDL = (_upbit_lot_guard(_previous_guard()),)
DOWNGRADE_GUARD = f"""
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_child_requests
             WHERE state = 'not_sent' AND refusal_reason = '{UPBIT_LOT_NOT_SENT_REASON}'
        ) THEN
            RAISE EXCEPTION 'Upbit loss-sell non-sends exist; downgrade would discard their contract'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$;
"""


def upgrade() -> None:
    for statement in GUARD_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_previous_guard())
