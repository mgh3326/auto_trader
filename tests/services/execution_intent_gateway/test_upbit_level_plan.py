"""Approved Upbit level-plan intents keep their decimal and account bounds."""

import importlib.util
import re
import sqlite3
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.execution_intent import (
    INTENT_ACCOUNT_BY_VERSION_SQL,
    INTENT_V3_WITH_UPBIT_SQL,
)
from app.schemas.execution_intent import UpbitLevelPlanIntentV3


def upbit_plan_intent():
    return {
        "schema_version": 3,
        "intent_id": str(uuid4()),
        "strategy": "level_plan.v1",
        "account": "upbit_live",
        "venue": "upbit",
        "execution_mode": "live",
        "symbol": "KRW-BTC",
        "side": "buy",
        "max_quantity_decimal": "0.01000000",
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000_000,
        "max_slippage_bps": 0,
        "expires_at": "2026-12-06T00:00:00Z",
        "inventory": {
            "position_at_authorization": "0.01500000",
            "min_position_after": "0.01500000",
            "max_position_after": "0.02500000",
        },
        "policy_version": "v1",
        "authorization_ref": "level-plan:1",
        "decision_ref": "level-plan:1",
        "level_plan": {
            "scoring_run_id": str(uuid4()),
            "batch_id": 2,
            "plan_id": 3,
            "plan_version": 4,
            "market": "upbit",
            "side": "buy",
            "account_ref": "upbit:upbit:" + "a" * 64,
            "venue": "UPBIT",
            "session": "crypto_24h",
            "invalidation_price_krw": 95_000_000,
        },
    }


def test_upbit_plan_buy_preserves_exact_quantity_and_binding():
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    assert intent.max_quantity_decimal == "0.01000000"
    assert intent.level_plan.plan_version == 4
    assert intent.level_plan.market == "upbit"


def test_upbit_reduce_cannot_authorize_more_than_held():
    data = upbit_plan_intent()
    data["side"] = "sell"
    data["level_plan"].update(
        side="reduce", invalidation_price_krw=None, leg="target", delivery="trigger"
    )
    data["inventory"]["min_position_after"] = "0.00500000"
    data["inventory"]["max_position_after"] = "0.01500000"
    UpbitLevelPlanIntentV3.model_validate(data)
    data["max_quantity_decimal"] = "0.02000000"
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_quantity_decimal", "0.010000001"),
        ("max_notional_krw", 5_000_001),
        ("limit_price_krw", 100_000_001),
        ("execution_mode", "shadow"),
    ],
)
def test_upbit_plan_rejects_unrepresentable_or_unsafe_terms(field, value):
    data = upbit_plan_intent()
    data[field] = value
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("market", "kr"),
        ("venue", "KRX"),
        ("session", "krx_regular"),
        ("account_ref", "acct_" + "a" * 32),
        ("side", "reduce"),
    ],
)
def test_upbit_plan_rejects_mismatched_binding(field, value):
    data = deepcopy(upbit_plan_intent())
    data["level_plan"][field] = value
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


def test_migration_uses_the_same_checks_and_preserves_prior_guard():
    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261205_hk8500_upbit_level_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8500_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.INTENT_ACCOUNT_BY_VERSION_SQL == INTENT_ACCOUNT_BY_VERSION_SQL
    assert migration.INTENT_V3_WITH_UPBIT_SQL == INTENT_V3_WITH_UPBIT_SQL
    assert (
        "WHERE schema_version = 3 AND account = 'upbit_live'"
        in migration.DOWNGRADE_GUARD
    )
    assert (
        migration._NXT.GUARD_DDL[0].replace(migration._OLD_OTHER, migration._NEW_OTHER)
        == migration.GUARD_DDL[0]
    )


def _upbit_sql_row():
    return {
        "account": "upbit_live",
        "venue": "upbit",
        "schema_version": 3,
        "execution_mode": "live",
        "symbol": "KRW-BTC",
        "side": "buy",
        "decision_ref": "level-plan:1",
        "max_quantity_decimal": 0.01,
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000_000,
        "max_slippage_bps": 0,
        "position_at_authorization_decimal": 0.015,
        "min_position_after_decimal": 0.015,
        "max_position_after_decimal": 0.025,
        "plan_version": 4,
        "plan_account_ref": "upbit:upbit:" + "a" * 64,
        "plan_venue": "UPBIT",
        "plan_session": "crypto_24h",
        "level_plan_id": 3,
        "level_plan_batch_id": 2,
        "scoring_run_id": "a",
        "level_plan_side": "buy",
        "invalidation_price_krw": 95_000_000,
    }


def _check_upbit_sql(row):
    from app.models.execution_intent import UPBIT_LEVEL_PLAN_BRANCH_SQL

    columns = {
        "account",
        "venue",
        "schema_version",
        "execution_mode",
        "mandate_id",
        "sleeve_id",
        "strategy_code_sha",
        "origin",
        "operator_exit_id",
        "decision_ref",
        "symbol",
        "max_quantity",
        "position_at_authorization",
        "min_position_after",
        "max_position_after",
        "max_quantity_decimal",
        "max_notional_krw",
        "limit_price_krw",
        "max_slippage_bps",
        "position_at_authorization_decimal",
        "min_position_after_decimal",
        "max_position_after_decimal",
        "plan_head_id",
        "plan_row_key",
        "plan_action",
        "plan_version",
        "plan_account_ref",
        "plan_venue",
        "plan_session",
        "level_plan_id",
        "level_plan_batch_id",
        "scoring_run_id",
        "level_plan_side",
        "side",
        "level_plan_leg",
        "level_plan_delivery",
        "invalidation_price_krw",
    }
    connection = sqlite3.connect(":memory:")
    connection.create_function("char_length", 1, lambda value: len(value))
    connection.create_function(
        "regexp",
        2,
        lambda pattern, value: (
            value is not None and bool(re.fullmatch(pattern, str(value)))
        ),
    )
    projection = ", ".join(f":{column} AS {column}" for column in sorted(columns))
    expression = UPBIT_LEVEL_PLAN_BRANCH_SQL.replace(" ~ ", " REGEXP ")
    values = {column: row.get(column) for column in columns}
    try:
        return connection.execute(
            f"SELECT ({expression}) FROM (SELECT {projection})", values
        ).fetchone()[0]
    finally:
        connection.close()


def test_upbit_database_shape_rejects_missing_authority_and_binding():
    row = _upbit_sql_row()
    assert _check_upbit_sql(row) == 1
    for field in ("execution_mode", "plan_venue", "plan_session", "plan_account_ref"):
        invalid = {**row, field: None}
        assert _check_upbit_sql(invalid) == 0, field


def test_upbit_database_reduce_needs_a_nonnegative_bound_position():
    row = _upbit_sql_row()
    row.update(
        side="sell",
        level_plan_side="reduce",
        level_plan_leg="target",
        level_plan_delivery="trigger",
        invalidation_price_krw=None,
        max_quantity_decimal=0.015625,
        max_notional_krw=1_562_500,
        position_at_authorization_decimal=0.03125,
        min_position_after_decimal=0.015625,
        max_position_after_decimal=0.03125,
    )
    assert _check_upbit_sql(row) == 1
    row["max_quantity_decimal"] = 0.0625
    assert _check_upbit_sql(row) == 0
