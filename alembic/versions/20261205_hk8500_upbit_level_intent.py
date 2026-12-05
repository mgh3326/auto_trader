"""Admit registry-authorized Upbit level-plan intents (hk 8500).

The old account and v3 predicates remain intact; this adds a separate decimal
Upbit branch and its proven-unsent reasons. Downgrade refuses if such an intent
exists, because its journal is durable evidence of a possible live order.
"""

# expand-contract: contract-step 8500
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic import op

revision: str = "20261205_hk8500_upbit_level"
down_revision: str | None = "20261205_hk8499_watchlist_no_cap"
branch_labels: str | None = None
depends_on: str | None = None


def _load(filename: str, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(filename)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TOSS = _load("20261204_hk8354_toss_live_intent.py", "hk8354_for_hk8500")
_NXT = _load("20261205_hk8288_kis_live_nxt.py", "hk8288_for_hk8500")

INTENT_ACCOUNT_BY_VERSION_SQL = (
    _TOSS.INTENT_ACCOUNT_BY_VERSION_SQL
    + " OR (schema_version = 3 AND account = 'upbit_live' AND venue = 'upbit')"
)
UPBIT_LEVEL_PLAN_BRANCH_SQL = (
    "account = 'upbit_live' AND venue = 'upbit' AND schema_version = 3 "
    "AND execution_mode IS NOT NULL AND execution_mode = 'live' "
    "AND mandate_id IS NULL AND sleeve_id IS NULL "
    "AND strategy_code_sha IS NULL AND origin IS NULL AND operator_exit_id IS NULL "
    "AND decision_ref IS NOT NULL AND char_length(decision_ref) BETWEEN 1 AND 128 "
    "AND symbol ~ '^KRW-[A-Z0-9]{2,10}$' "
    "AND max_quantity IS NULL AND position_at_authorization IS NULL "
    "AND min_position_after IS NULL AND max_position_after IS NULL "
    "AND max_quantity_decimal IS NOT NULL "
    "AND max_quantity_decimal > 0 AND max_quantity_decimal <= 1000000 "
    "AND max_notional_krw BETWEEN 5000 AND 5000000 "
    "AND limit_price_krw BETWEEN 1 AND 10000000000 "
    "AND max_notional_krw >= max_quantity_decimal * limit_price_krw "
    "AND position_at_authorization_decimal IS NOT NULL "
    "AND min_position_after_decimal IS NOT NULL "
    "AND max_position_after_decimal IS NOT NULL "
    "AND position_at_authorization_decimal BETWEEN 0 AND 1000000000 "
    "AND min_position_after_decimal BETWEEN 0 AND 1000000000 "
    "AND max_position_after_decimal BETWEEN 0 AND 1000000000 "
    "AND max_position_after_decimal >= min_position_after_decimal "
    "AND plan_head_id IS NULL AND plan_row_key IS NULL AND plan_action IS NULL "
    "AND plan_version IS NOT NULL AND plan_version > 0 "
    "AND plan_account_ref IS NOT NULL "
    "AND plan_account_ref ~ '^upbit:upbit:[0-9a-f]{64}$' "
    "AND plan_venue IS NOT NULL AND plan_venue = 'UPBIT' "
    "AND plan_session IS NOT NULL AND plan_session = 'crypto_24h' "
    "AND level_plan_id IS NOT NULL AND level_plan_id > 0 "
    "AND level_plan_batch_id IS NOT NULL AND level_plan_batch_id > 0 "
    "AND scoring_run_id IS NOT NULL AND level_plan_side IS NOT NULL "
    "AND ((level_plan_side = 'buy' AND side = 'buy' "
    "AND level_plan_leg IS NULL AND level_plan_delivery IS NULL "
    "AND invalidation_price_krw IS NOT NULL "
    "AND invalidation_price_krw BETWEEN 1 AND limit_price_krw - 1 "
    "AND min_position_after_decimal = position_at_authorization_decimal "
    "AND max_position_after_decimal = position_at_authorization_decimal + max_quantity_decimal) "
    "OR (level_plan_side = 'reduce' AND side = 'sell' "
    "AND level_plan_leg IS NOT NULL AND level_plan_leg IN ('target', 'stop') "
    "AND level_plan_delivery IS NOT NULL "
    "AND level_plan_delivery IN ('pre_submit', 'trigger') "
    "AND invalidation_price_krw IS NULL AND max_slippage_bps = 0 "
    "AND min_position_after_decimal = position_at_authorization_decimal - max_quantity_decimal "
    "AND max_position_after_decimal = position_at_authorization_decimal))"
)
INTENT_V3_WITH_UPBIT_SQL = (
    "((account <> 'upbit_live' OR schema_version <> 3) AND ("
    + _TOSS.INTENT_V3_WITH_LIVE_SQL
    + ")) OR ("
    + UPBIT_LEVEL_PLAN_BRANCH_SQL
    + ")"
)

UPBIT_NOT_SENT_REASONS = (
    "plan_version_stale",
    "prior_intent_unsettled",
    "quantity_cap_exceeded",
    "account_mismatch",
    "authorization_expired",
    "lower_guard_refused",
    "price_normalization_mismatch",
    "strategy_not_live",
    "strategy_unavailable",
    "submissions_killed",
    "upbit_live_disabled",
)
_OLD_OTHER = (
    "(intent_account IS DISTINCT FROM 'kis_live' "
    "AND intent_account IS DISTINCT FROM 'toss_live' "
    "AND NEW.refusal_reason NOT IN ('plan_version_stale', 'prior_intent_unsettled'))"
)
_NEW_OTHER = (
    "(intent_account = 'upbit_live' AND NEW.refusal_reason NOT IN ("
    + ", ".join(f"'{reason}'" for reason in UPBIT_NOT_SENT_REASONS)
    + ")) OR (intent_account IS DISTINCT FROM 'kis_live' "
    "AND intent_account IS DISTINCT FROM 'toss_live' "
    "AND intent_account IS DISTINCT FROM 'upbit_live' "
    "AND NEW.refusal_reason NOT IN ('plan_version_stale', 'prior_intent_unsettled'))"
)


def _guard() -> str:
    previous = _NXT.GUARD_DDL[0]
    if previous.count(_OLD_OTHER) != 1:
        raise RuntimeError("previous child guard changed")
    return previous.replace(_OLD_OTHER, _NEW_OTHER)


GUARD_DDL = (_guard(),)
ALTER_DDL = (
    "ALTER TABLE review.execution_intents "
    "ADD COLUMN cap_remaining_quantity_decimal numeric(28, 8)",
    "ALTER TABLE review.execution_intents ADD CONSTRAINT "
    "ck_execution_intents_upbit_cap_remaining CHECK "
    "(cap_remaining_quantity_decimal IS NULL OR "
    "(schema_version = 3 AND account = 'upbit_live' AND side = 'sell' "
    "AND cap_remaining_quantity_decimal > 0 "
    "AND cap_remaining_quantity_decimal <= 1000000))",
    *_TOSS._swap_check(
        "ck_execution_intents_account_by_version", INTENT_ACCOUNT_BY_VERSION_SQL
    ),
    *_TOSS._swap_check("ck_execution_intents_v3_shape", INTENT_V3_WITH_UPBIT_SQL),
)
DOWNGRADE_GUARD = """
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests, review.execution_intents
            IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_intents
            WHERE schema_version = 3 AND account = 'upbit_live'
        ) THEN
            RAISE EXCEPTION 'refusing downgrade with Upbit level-plan intents'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$
"""


def upgrade() -> None:
    for statement in (*ALTER_DDL, *GUARD_DDL):
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_NXT.GUARD_DDL[0])
    for statement in (
        *_TOSS._swap_check(
            "ck_execution_intents_account_by_version",
            _TOSS.INTENT_ACCOUNT_BY_VERSION_SQL,
        ),
        *_TOSS._swap_check(
            "ck_execution_intents_v3_shape", _TOSS.INTENT_V3_WITH_LIVE_SQL
        ),
    ):
        op.execute(statement)
    op.execute(
        "ALTER TABLE review.execution_intents DROP COLUMN cap_remaining_quantity_decimal"
    )
