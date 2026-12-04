"""Admit KIS live KR level-plan intents without changing legacy shapes.

Revision ID: 20261203_hk8219_kis_live_intent
Revises: 20261203_hk8270_krx_completeness
"""

# The two CHECK replacements and the child guard are additive for the new
# account. Existing rows retain their old predicates. No history is deleted.
# expand-contract: contract-step 8219
# expand-contract: contract-step 8297
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic import op

revision = "20261203_hk8219_kis_live_intent"
down_revision = "20261203_hk8270_krx_completeness"
branch_labels = None
depends_on = None


def _load(filename: str, name: str) -> Any:
    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_V3 = _load("20261127_hk6991_intent_v3.py", "hk6991_for_hk8219")
_REDUCE = _load("20261202_hk8063_level_reduce_intent.py", "hk8063_for_hk8219")

INTENT_ACCOUNT_BY_VERSION_SQL = (
    "(schema_version = 1 AND account = 'kis_mock' AND venue = 'krx') "
    "OR (schema_version = 2 AND account = 'upbit_live' AND venue = 'upbit') "
    "OR (schema_version = 3 AND account = 'kis_mock' AND venue = 'krx') "
    "OR (schema_version = 3 AND account = 'kis_live' AND venue IN ('krx', 'nxt'))"
)
_LEGACY_V3_SHAPE_SQL = _REDUCE.INTENT_V3_SHAPE_SQL
_V3_LIVE_BASE_SQL = _LEGACY_V3_SHAPE_SQL.replace(
    "AND plan_venue = 'KRX' AND plan_session IS NOT NULL ",
    "AND plan_venue IN ('KRX', 'NXT') AND plan_session IS NOT NULL ",
)
INTENT_V3_WITH_LIVE_KIS_SQL = (
    "(account <> 'kis_live' AND (" + _LEGACY_V3_SHAPE_SQL + ")) OR ("
    "account = 'kis_live' AND schema_version = 3 AND (" + _V3_LIVE_BASE_SQL + ") "
    "AND level_plan_id IS NOT NULL "
    "AND ((venue = 'krx' AND plan_venue = 'KRX' AND plan_session = 'krx_regular') "
    "OR (venue = 'nxt' AND plan_venue = 'NXT' "
    "AND plan_session IN ('nxt_pre', 'nxt_after'))) "
    "AND limit_price_krw IS NOT NULL AND max_notional_krw IS NOT NULL "
    "AND limit_price_krw <= 1500000 "
    "AND max_notional_krw >= max_quantity * limit_price_krw "
    "AND (max_quantity * limit_price_krw <= 1000000 OR max_quantity = 1) "
    "AND (max_notional_krw <= 1000000 "
    "OR (max_quantity = 1 AND max_notional_krw <= 1500000)) "
    "AND (level_plan_side <> 'buy' OR "
    "(min_position_after = position_at_authorization "
    "AND max_position_after = position_at_authorization + max_quantity)))"
)

# Only KIS live v3 children can use these additional proven-unsent reasons.
LIVE_NOT_SENT_REASONS = (
    "account_mismatch",
    "authorization_expired",
    "broker_rejected",
    "kis_live_disabled",
    "lower_guard_refused",
    "session_closed",
    "stage_one_cap_exceeded",
    "strategy_not_live",
    "strategy_unavailable",
    "submissions_killed",
    "venue_unavailable",
)


def _swap_check(name: str, expression: str) -> tuple[str, str]:
    return (
        f"ALTER TABLE review.execution_intents DROP CONSTRAINT IF EXISTS {name}",
        f"ALTER TABLE review.execution_intents ADD CONSTRAINT {name} CHECK ({expression})",
    )


ALTER_DDL = (
    *_swap_check(
        "ck_execution_intents_account_by_version", INTENT_ACCOUNT_BY_VERSION_SQL
    ),
    *_swap_check("ck_execution_intents_v3_shape", INTENT_V3_WITH_LIVE_KIS_SQL),
)


def _live_child_guard(previous: str) -> str:
    declarations = "        intent_version smallint;"
    select = (
        "SELECT i.execution_mode, i.schema_version INTO intent_mode, intent_version"
    )
    old_reasons = ", ".join(f"'{reason}'" for reason in _V3.V3_NOT_SENT_REASONS)
    old_clause = (
        f"OR (intent_version = 3 AND NEW.refusal_reason NOT IN ({old_reasons})) THEN"
    )
    live_reasons = ", ".join(
        f"'{reason}'" for reason in (*_V3.V3_NOT_SENT_REASONS, *LIVE_NOT_SENT_REASONS)
    )
    for fragment in (declarations, select, old_clause):
        if previous.count(fragment) != 1:
            raise RuntimeError("previous child guard changed")
    return (
        previous.replace(declarations, declarations + "\n        intent_account text;")
        .replace(
            select,
            "SELECT i.execution_mode, i.schema_version, i.account "
            "INTO intent_mode, intent_version, intent_account",
        )
        .replace(
            old_clause,
            "OR (intent_version = 3 AND "
            "((intent_account = 'kis_live' AND NEW.refusal_reason NOT IN "
            f"({live_reasons})) OR (intent_account IS DISTINCT FROM 'kis_live' "
            f"AND NEW.refusal_reason NOT IN ({old_reasons})))) THEN",
        )
    )


GUARD_DDL = (_live_child_guard(_V3.GUARD_DDL[0]),)

DOWNGRADE_GUARD = """
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests, review.execution_intents
            IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM review.execution_intents WHERE account = 'kis_live') THEN
            RAISE EXCEPTION 'refusing downgrade with KIS live intents'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$
"""


def upgrade() -> None:
    for statement in (*ALTER_DDL, *GUARD_DDL):
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_V3.GUARD_DDL[0])
    for statement in (
        *_swap_check(
            "ck_execution_intents_account_by_version", _V3.INTENT_ACCOUNT_BY_VERSION_SQL
        ),
        *_swap_check("ck_execution_intents_v3_shape", _LEGACY_V3_SHAPE_SQL),
    ):
        op.execute(statement)
