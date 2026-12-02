"""hk 8004 — the level plan binding migration and its CHECKs, offline.

The CHECK expressions are evaluated by SQLite, which shares PostgreSQL's
three-valued logic and the syntax these expressions use (``IS NULL``, ``IN``,
``BETWEEN``, ``AND``/``OR``), against rows that must be accepted and rows that
must be refused. The PostgreSQL round trip is ``test_level_plan_intent_db.py`` (CI).
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.models.execution_intent import (
    INTENT_PLAN_COLUMNS_V3_ONLY_SQL,
    INTENT_V3_SHAPE_SQL,
    ExecutionIntent,
)
from app.services.execution_intent_gateway.plan_binding import V3_NOT_SENT_REASONS

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
VERSIONS = ROOT / "alembic/versions"
MIGRATION = VERSIONS / "20261202_hk8004_level_plan_intent.py"
PREVIOUS = VERSIONS / "20261127_hk6991_intent_v3.py"


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load(MIGRATION, "hk8004_migration")
HK6991 = _load(PREVIOUS, "hk6991_for_hk8004_test")


def test_the_revision_follows_the_candidate_scoring_attempts_head() -> None:
    assert MODULE.revision == "20261202_hk8004_level_plan_intent"
    assert MODULE.down_revision == "20261202_hk8012_attempts"
    assert "# expand-contract: contract-step 8004" in MIGRATION.read_text()


def test_the_model_carries_the_migrations_constraint_text_and_columns() -> None:
    assert INTENT_V3_SHAPE_SQL == MODULE.INTENT_V3_SHAPE_SQL
    assert INTENT_PLAN_COLUMNS_V3_ONLY_SQL == MODULE.INTENT_PLAN_COLUMNS_V3_ONLY_SQL
    columns = {column.name for column in ExecutionIntent.__table__.columns}
    for name, _kind in MODULE._LEVEL_COLUMNS:
        assert name in columns
    assert [name for name, _ in MODULE._LEVEL_COLUMNS] == [
        "level_plan_id",
        "level_plan_batch_id",
        "scoring_run_id",
        "level_plan_side",
    ]


def test_the_upgrade_adds_columns_before_the_checks_that_name_them() -> None:
    statements = MODULE.ALTER_DDL
    adds = [i for i, s in enumerate(statements) if "ADD COLUMN IF NOT EXISTS" in s]
    checks = [i for i, s in enumerate(statements) if "ADD CONSTRAINT" in s]
    assert len(adds) == 4 and len(checks) == 2
    assert max(adds) < min(checks)
    joined = "\n".join(statements)
    for forbidden in ("DROP COLUMN", "DROP TABLE", "GRANT ", "DELETE", "TRUNCATE"):
        assert forbidden not in joined


def test_the_journal_guard_is_untouched_because_the_not_sent_reasons_are_the_same() -> (
    None
):
    assert not hasattr(MODULE, "GUARD_DDL")
    assert V3_NOT_SENT_REASONS == frozenset(
        {"plan_version_stale", "prior_intent_unsettled"}
    )
    assert set(HK6991.V3_NOT_SENT_REASONS) == set(V3_NOT_SENT_REASONS)


def test_the_downgrade_refuses_before_it_drops_and_restores_the_hk6991_checks() -> None:
    guard = MODULE.DOWNGRADE_GUARD
    assert "LOCK TABLE review.execution_child_requests" in guard
    for column in ("level_plan_id", "level_plan_batch_id", "scoring_run_id"):
        assert f"{column} IS NOT NULL" in guard
    assert "restrict_violation" in guard
    downgrade = "\n".join(MODULE._DOWNGRADE_DDL)
    assert HK6991.INTENT_V3_SHAPE_SQL in downgrade
    assert HK6991.INTENT_PLAN_COLUMNS_V3_ONLY_SQL in downgrade
    drops = [i for i, s in enumerate(MODULE._DOWNGRADE_DDL) if "DROP COLUMN" in s]
    constraints = [
        i for i, s in enumerate(MODULE._DOWNGRADE_DDL) if "ADD CONSTRAINT" in s
    ]
    assert len(drops) == 4 and max(constraints) < min(drops)


# --- the constraints, evaluated ------------------------------------------------------

_COLUMNS = (
    "schema_version",
    "side",
    "max_quantity",
    "max_notional_krw",
    "limit_price_krw",
    "position_at_authorization",
    "min_position_after",
    "max_position_after",
    "mandate_id",
    "sleeve_id",
    "execution_mode",
    "strategy_code_sha",
    "decision_ref",
    "origin",
    "operator_exit_id",
    "max_quantity_decimal",
    "position_at_authorization_decimal",
    "min_position_after_decimal",
    "max_position_after_decimal",
    "plan_head_id",
    "plan_version",
    "plan_row_key",
    "plan_account_ref",
    "plan_venue",
    "plan_session",
    "plan_action",
    "invalidation_price_krw",
    "level_plan_id",
    "level_plan_batch_id",
    "scoring_run_id",
    "level_plan_side",
)

_BASE: dict[str, Any] = {
    "schema_version": 3,
    "side": "buy",
    "max_quantity": 10,
    "max_notional_krw": 700_000,
    "limit_price_krw": 70_000,
    "position_at_authorization": 0,
    "min_position_after": 0,
    "max_position_after": 10,
    "plan_version": 1,
    "plan_account_ref": "acct_" + "a" * 32,
    "plan_venue": "KRX",
    "plan_session": "regular",
    "invalidation_price_krw": 65_000,
}
DAILY = {
    **_BASE,
    "plan_head_id": "head",
    "plan_row_key": '["candidate","kr","005930",null]',
    "plan_action": "new",
}
LEVEL = {
    **_BASE,
    "plan_session": "krx_regular",
    "level_plan_id": 90001,
    "level_plan_batch_id": 4101,
    "scoring_run_id": "11111111-1111-4111-8111-111111111111",
    "level_plan_side": "buy",
}


def _accepts(row: dict[str, Any], v3_shape: str, v3_only: str) -> bool:
    """Whether a row passes both CHECKs, evaluated by SQLite."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            f"CREATE TABLE intents ({', '.join(_COLUMNS)}, "
            f"CHECK ({v3_shape}), CHECK ({v3_only}))"
        )
        values = [row.get(column) for column in _COLUMNS]
        try:
            connection.execute(
                f"INSERT INTO intents VALUES ({', '.join('?' * len(_COLUMNS))})", values
            )
        except sqlite3.IntegrityError:
            return False
        return True
    finally:
        connection.close()


def _ok(row: dict[str, Any]) -> bool:
    return _accepts(
        row, MODULE.INTENT_V3_SHAPE_SQL, MODULE.INTENT_PLAN_COLUMNS_V3_ONLY_SQL
    )


def test_a_daily_plan_binding_and_a_level_plan_binding_are_both_accepted() -> None:
    assert _ok(DAILY)
    assert _ok(LEVEL)
    # A daily plan trim sells and carries no invalidation price (hk 6991).
    assert _ok(
        {**DAILY, "side": "sell", "plan_action": "trim", "invalidation_price_krw": None}
    )


@pytest.mark.parametrize(
    ("name", "override"),
    [
        ("both_bindings", {"plan_head_id": "head"}),
        ("both_row_key", {"plan_row_key": "[]"}),
        ("both_action", {"plan_action": "new"}),
        ("no_plan_id", {"level_plan_id": None}),
        ("zero_plan_id", {"level_plan_id": 0}),
        ("no_batch", {"level_plan_batch_id": None}),
        ("no_scoring_run", {"scoring_run_id": None}),
        ("no_side", {"level_plan_side": None}),
        ("reduce_side", {"level_plan_side": "reduce"}),
        ("sell_intent", {"side": "sell"}),
        ("no_invalidation", {"invalidation_price_krw": None}),
        ("invalidation_at_limit", {"invalidation_price_krw": 70_000}),
        ("invalidation_zero", {"invalidation_price_krw": 0}),
        ("no_version", {"plan_version": None}),
        ("zero_version", {"plan_version": 0}),
        ("no_account", {"plan_account_ref": None}),
        ("other_venue", {"plan_venue": "NXT"}),
        ("no_session", {"plan_session": None}),
        ("over_cap", {"max_notional_krw": 5_000_001}),
    ],
)
def test_a_malformed_level_plan_row_is_refused(
    name: str, override: dict[str, Any]
) -> None:
    assert not _ok({**LEVEL, **override}), name


@pytest.mark.parametrize(
    ("name", "override"),
    [
        ("level_column_on_daily", {"level_plan_id": 90001}),
        ("scoring_run_on_daily", {"scoring_run_id": "x"}),
        ("side_on_daily", {"level_plan_side": "buy"}),
        ("no_head", {"plan_head_id": None}),
        ("no_row_key", {"plan_row_key": None}),
        ("no_action", {"plan_action": None}),
        ("unknown_action", {"plan_action": "exit"}),
        ("trim_buys", {"plan_action": "trim"}),
        ("entry_without_invalidation", {"invalidation_price_krw": None}),
    ],
)
def test_the_daily_plan_binding_keeps_its_hk6991_rules(
    name: str, override: dict[str, Any]
) -> None:
    assert not _ok({**DAILY, **override}), name


def test_only_a_v3_row_can_carry_any_plan_column() -> None:
    v1 = {**_BASE, "schema_version": 1}
    for column in ("plan_head_id", "plan_version", "level_plan_id", "scoring_run_id"):
        stripped = {k: None for k in _BASE if k.startswith(("plan_", "invalid"))}
        row = {**v1, **stripped}
        assert _ok({**row, "schema_version": 1}), column
        assert not _ok({**row, "schema_version": 1, column: 1}), column
    # v1 and v2 rows never meet the v3 shape.
    assert _ok(
        {
            **{
                k: v for k, v in _BASE.items() if not k.startswith(("plan_", "invalid"))
            },
            "schema_version": 1,
        }
    )


def test_the_hk6991_constraints_would_have_refused_a_level_plan_row() -> None:
    """Why the CHECK is replaced: the old text demanded a daily_plan head."""
    assert not _accepts(
        LEVEL, HK6991.INTENT_V3_SHAPE_SQL, HK6991.INTENT_PLAN_COLUMNS_V3_ONLY_SQL
    )
    assert _accepts(
        DAILY, HK6991.INTENT_V3_SHAPE_SQL, HK6991.INTENT_PLAN_COLUMNS_V3_ONLY_SQL
    )
