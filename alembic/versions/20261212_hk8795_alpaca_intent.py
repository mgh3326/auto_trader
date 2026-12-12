"""Admit whole-share Alpaca paper level-plan intents (hk 8795)."""

# expand-contract: contract-step 8795
from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op

revision = "20261212_hk8795_alpaca_intent"
down_revision = "20261212_hk8773_coin_signals"
branch_labels = None
depends_on = None

_spec = importlib.util.spec_from_file_location(
    "hk8500_for_hk8795",
    Path(__file__).with_name("20261205_hk8500_upbit_level_intent.py"),
)
assert _spec is not None and _spec.loader is not None
_previous = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_previous)

INTENT_ACCOUNT_BY_VERSION_SQL = (
    _previous.INTENT_ACCOUNT_BY_VERSION_SQL
    + " OR (schema_version = 3 AND account = 'alpaca_paper' AND venue = 'us')"
)
ALPACA_PAPER_LEVEL_PLAN_SQL = (
    "account = 'alpaca_paper' AND schema_version = 3 AND ("
    + _previous._TOSS._V3_LIVE_BASE_SQL
    + ") AND level_plan_id IS NOT NULL AND venue = 'us' AND plan_venue = 'US' "
    "AND plan_session IN ('us_pre', 'us_regular', 'us_post') "
    "AND max_notional_krw >= max_quantity * limit_price_krw "
    "AND (level_plan_side <> 'buy' OR "
    "(min_position_after = position_at_authorization "
    "AND max_position_after = position_at_authorization + max_quantity))"
)
INTENT_V3_WITH_ALPACA_SQL = (
    "(account <> 'alpaca_paper' AND ("
    + _previous.INTENT_V3_WITH_UPBIT_SQL
    + ")) OR ("
    + ALPACA_PAPER_LEVEL_PLAN_SQL
    + ")"
)


def _checks(accounts: str, shape: str) -> None:
    swap = _previous._TOSS._swap_check
    for statement in (
        *swap("ck_execution_intents_account_by_version", accounts),
        *swap("ck_execution_intents_v3_shape", shape),
    ):
        op.execute(statement)


_OTHER_REASONS = _previous._NEW_OTHER
_PAPER_REASONS = _OTHER_REASONS.replace(
    "AND intent_account IS DISTINCT FROM 'upbit_live' ",
    "AND intent_account IS DISTINCT FROM 'upbit_live' "
    "AND intent_account IS DISTINCT FROM 'alpaca_paper' ",
) + (
    " OR (intent_account = 'alpaca_paper' AND NEW.refusal_reason NOT IN "
    "('plan_version_stale', 'prior_intent_unsettled', 'strategy_not_live', 'lower_guard_refused', 'quantity_cap_exceeded'))"
)
assert _previous.GUARD_DDL[0].count(_OTHER_REASONS) == 1
GUARD_DDL = _previous.GUARD_DDL[0].replace(_OTHER_REASONS, _PAPER_REASONS)


ALTER_DDL = (
    *_previous._TOSS._swap_check(
        "ck_execution_intents_account_by_version", INTENT_ACCOUNT_BY_VERSION_SQL
    ),
    *_previous._TOSS._swap_check(
        "ck_execution_intents_v3_shape", INTENT_V3_WITH_ALPACA_SQL
    ),
)


def upgrade() -> None:
    for statement in (*ALTER_DDL, GUARD_DDL):
        op.execute(statement)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE review.execution_intents IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (
                SELECT 1 FROM review.execution_intents WHERE account = 'alpaca_paper'
            ) THEN
                RAISE EXCEPTION 'refusing downgrade with Alpaca paper intents'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END $$
    """)
    op.execute(_previous.GUARD_DDL[0])
    _checks(_previous.INTENT_ACCOUNT_BY_VERSION_SQL, _previous.INTENT_V3_WITH_UPBIT_SQL)
