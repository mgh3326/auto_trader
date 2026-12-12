"""Admit Binance Spot Demo level-plan intents (hk 8793).

A mock-only account on the E1 journal: ``binance_spot_demo`` / ``binance``, v3,
decimal quantities and prices in whole units of 1e-8 USDT in the ``*_krw`` columns
(the Toss account's cents are the precedent). The old account and v3 predicates stay
byte for byte; this adds one branch and one account row to the two CHECKs, and the
closed proven-unsent reasons of the new account to the child guard. Downgrade
refuses if such an intent exists, because its journal is durable evidence of a
possible demo order.
"""

# expand-contract: contract-step 8793
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic import op

revision: str = "20261212_hk8793_binance_demo"
down_revision: str | None = "20261212_hk8773_coin_signals"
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


_UPBIT = _load("20261205_hk8500_upbit_level_intent.py", "hk8500_for_hk8793")

INTENT_ACCOUNT_BY_VERSION_SQL = (
    _UPBIT.INTENT_ACCOUNT_BY_VERSION_SQL
    + " OR (schema_version = 3 AND account = 'binance_spot_demo' "
    "AND venue = 'binance')"
)
BINANCE_DEMO_LEVEL_PLAN_BRANCH_SQL = (
    "account = 'binance_spot_demo' AND venue = 'binance' AND schema_version = 3 "
    "AND execution_mode IS NULL AND mandate_id IS NULL AND sleeve_id IS NULL "
    "AND strategy_code_sha IS NULL AND origin IS NULL AND operator_exit_id IS NULL "
    "AND decision_ref IS NOT NULL AND char_length(decision_ref) BETWEEN 1 AND 128 "
    "AND symbol ~ '^[A-Z0-9]{2,16}USDT$' "
    "AND max_quantity IS NULL AND position_at_authorization IS NULL "
    "AND min_position_after IS NULL AND max_position_after IS NULL "
    "AND max_quantity_decimal IS NOT NULL "
    "AND max_quantity_decimal > 0 AND max_quantity_decimal <= 1000000000 "
    "AND max_notional_krw BETWEEN 1 AND 100000000000 "
    "AND limit_price_krw BETWEEN 1 AND 1000000000000000 "
    "AND max_notional_krw >= max_quantity_decimal * limit_price_krw "
    "AND position_at_authorization_decimal IS NOT NULL "
    "AND min_position_after_decimal IS NOT NULL "
    "AND max_position_after_decimal IS NOT NULL "
    "AND position_at_authorization_decimal >= 0 "
    "AND min_position_after_decimal >= 0 "
    "AND max_position_after_decimal >= min_position_after_decimal "
    "AND plan_head_id IS NULL AND plan_row_key IS NULL AND plan_action IS NULL "
    "AND plan_version IS NOT NULL AND plan_version > 0 "
    "AND plan_account_ref IS NOT NULL "
    "AND plan_account_ref ~ '^binance_spot_demo:sha256:[0-9a-f]{64}$' "
    "AND plan_venue IS NOT NULL AND plan_venue = 'BINANCE' "
    "AND plan_session IS NOT NULL AND plan_session = 'crypto_24h' "
    "AND level_plan_id IS NOT NULL AND level_plan_id > 0 "
    "AND level_plan_batch_id IS NOT NULL AND level_plan_batch_id > 0 "
    "AND level_plan_side IS NOT NULL "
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
INTENT_V3_WITH_BINANCE_SQL = (
    "((account <> 'binance_spot_demo' OR schema_version <> 3) AND ("
    + _UPBIT.INTENT_V3_WITH_UPBIT_SQL
    + ")) OR ("
    + BINANCE_DEMO_LEVEL_PLAN_BRANCH_SQL
    + ")"
)

#: The reasons a ``binance_spot_demo`` child is proven never to have reached the
#: broker (literal copy of ``binance_demo_decisions.NOT_SENT_REASONS``; a test keeps
#: the two equal).
BINANCE_NOT_SENT_REASONS = (
    "plan_version_stale",
    "prior_intent_unsettled",
    "quantity_cap_exceeded",
    "authorization_expired",
    "account_mismatch",
    "lower_guard_refused",
    "price_normalization_mismatch",
    "strategy_not_live",
    "strategy_unavailable",
    "balance_not_sufficient",
    "demo_unavailable",
)
_OLD_OTHER = (
    "(intent_account IS DISTINCT FROM 'kis_live' "
    "AND intent_account IS DISTINCT FROM 'toss_live' "
    "AND intent_account IS DISTINCT FROM 'upbit_live' "
    "AND NEW.refusal_reason NOT IN ('plan_version_stale', 'prior_intent_unsettled'))"
)
_NEW_OTHER = (
    "(intent_account = 'binance_spot_demo' AND NEW.refusal_reason NOT IN ("
    + ", ".join(f"'{reason}'" for reason in BINANCE_NOT_SENT_REASONS)
    + ")) OR (intent_account IS DISTINCT FROM 'kis_live' "
    "AND intent_account IS DISTINCT FROM 'toss_live' "
    "AND intent_account IS DISTINCT FROM 'upbit_live' "
    "AND intent_account IS DISTINCT FROM 'binance_spot_demo' "
    "AND NEW.refusal_reason NOT IN ('plan_version_stale', 'prior_intent_unsettled'))"
)


def _swap_check(name: str, expression: str) -> tuple[str, str]:
    return (
        f"ALTER TABLE review.execution_intents DROP CONSTRAINT IF EXISTS {name}",
        f"ALTER TABLE review.execution_intents ADD CONSTRAINT {name} "
        f"CHECK ({expression})",
    )


def _guard() -> str:
    previous = _UPBIT.GUARD_DDL[0]
    if previous.count(_OLD_OTHER) != 1:
        raise RuntimeError("previous child guard changed")
    return previous.replace(_OLD_OTHER, _NEW_OTHER)


GUARD_DDL = (_guard(),)
ALTER_DDL = (
    *_swap_check(
        "ck_execution_intents_account_by_version", INTENT_ACCOUNT_BY_VERSION_SQL
    ),
    *_swap_check("ck_execution_intents_v3_shape", INTENT_V3_WITH_BINANCE_SQL),
)
DOWNGRADE_GUARD = """
    DO $$ BEGIN
        LOCK TABLE review.execution_child_requests, review.execution_intents
            IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.execution_intents
            WHERE account = 'binance_spot_demo'
        ) THEN
            RAISE EXCEPTION 'refusing downgrade with Binance demo level-plan intents'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END $$
"""


def upgrade() -> None:
    for statement in (*ALTER_DDL, *GUARD_DDL):
        op.execute(statement)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_UPBIT.GUARD_DDL[0])
    for statement in (
        *_swap_check(
            "ck_execution_intents_account_by_version",
            _UPBIT.INTENT_ACCOUNT_BY_VERSION_SQL,
        ),
        *_swap_check("ck_execution_intents_v3_shape", _UPBIT.INTENT_V3_WITH_UPBIT_SQL),
    ):
        op.execute(statement)
