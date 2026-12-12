"""hk 8004 — the level plan binding migration and its CHECKs, offline.

The CHECK expressions are evaluated by SQLite, which shares PostgreSQL's
three-valued logic and the syntax these expressions use (``IS NULL``, ``IN``,
``BETWEEN``, ``AND``/``OR``), against rows that must be accepted and rows that
must be refused. The PostgreSQL round trip is ``test_level_plan_intent_db.py`` (CI).
"""

from __future__ import annotations

import importlib.util
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from app.models.execution_intent import (
    INTENT_PLAN_COLUMNS_V3_ONLY_SQL,
    INTENT_V3_SHAPE_SQL,
    ExecutionIntent,
)
from app.services.execution_intent_gateway.plan_binding import V3_NOT_SENT_REASONS
from tests import _schema_bootstrap as bootstrap
from tests.services.execution_intent_gateway.test_upbit_level_plan import _upbit_sql_row

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
VERSIONS = ROOT / "alembic/versions"
MIGRATION = VERSIONS / "20261202_hk8004_level_intent.py"
PREVIOUS = VERSIONS / "20261127_hk6991_intent_v3.py"
#: hk 8063 redefines the same two CHECKs once more (reduce binding); the model and the
#: bootstrap carry that newest text, the hk 8004 module keeps its own.
REDUCE_MIGRATION = VERSIONS / "20261202_hk8063_level_reduce_intent.py"
LIVE_KIS_MIGRATION = VERSIONS / "20261203_hk8219_kis_live_intent.py"
LIVE_TOSS_MIGRATION = VERSIONS / "20261204_hk8354_toss_live_intent.py"
LIVE_UPBIT_MIGRATION = VERSIONS / "20261205_hk8500_upbit_level_intent.py"


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load(MIGRATION, "hk8004_migration")
HK6991 = _load(PREVIOUS, "hk6991_for_hk8004_test")
HK8063 = _load(REDUCE_MIGRATION, "hk8063_for_hk8004_test")
HK8219 = _load(LIVE_KIS_MIGRATION, "hk8219_for_hk8004_test")
HK8354 = _load(LIVE_TOSS_MIGRATION, "hk8354_for_hk8004_test")
HK8500 = _load(LIVE_UPBIT_MIGRATION, "hk8500_for_hk8004_test")
HK8793 = _load(
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261212_hk8793_binance_demo_intent.py",
    "hk8793_for_hk8004_test",
)


def test_the_revision_follows_the_reduce_rows_head() -> None:
    assert MODULE.revision == "20261202_hk8004_level_intent"
    assert MODULE.down_revision == "20261202_hk8024_reduce_rows"
    assert "# expand-contract: contract-step 8004" in MIGRATION.read_text()


def test_the_model_carries_the_migrations_constraint_text_and_columns() -> None:
    # The newest migration (hk 8063) owns the text the model and the bootstrap carry.
    assert INTENT_V3_SHAPE_SQL == HK8063.INTENT_V3_SHAPE_SQL
    assert INTENT_PLAN_COLUMNS_V3_ONLY_SQL == HK8063.INTENT_PLAN_COLUMNS_V3_ONLY_SQL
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


# --- the test bootstrap replays the intent CHECKs (mergewake #2885) -------------------
#
# ``apply_test_schema`` replays every migration's DDL on a persistent database, and
# ``ADD CONSTRAINT ... CHECK`` validates the rows already stored. hk 5441, hk 6991 and
# hk 8004 each redefine the same intent CHECKs, so replaying all three in order puts
# an older, narrower definition in front of the final one: a stored v3 intent fails
# ``schema_version IN (1, 2)`` before hk 6991 widens it, and a stored level plan
# intent fails the daily-plan-only v3 shape before hk 8004 replaces it.

_INTENT_ADD = re.compile(
    r"ALTER TABLE review\.execution_intents ADD CONSTRAINT (ck_\w+) CHECK \((.*)\)\s*$",
    re.S,
)
_INTENT_COLUMNS = [column.name for column in ExecutionIntent.__table__.columns]
#: The CHECKs a later migration installs again, so only its last copy may run.
_REDEFINED = {
    "ck_execution_intents_schema_version",
    "ck_execution_intents_account_by_version",
    "ck_execution_intents_v3_shape",
    "ck_execution_intents_plan_columns_v3_only",
}


def _intent_checks(statements: Any) -> list[tuple[str, str]]:
    """``(name, expression)`` of every ``review.execution_intents`` CHECK added."""
    found = (_INTENT_ADD.match(statement) for statement in statements)
    return [(m.group(1), m.group(2)) for m in found if m]


def _regexp(pattern: Any, value: Any) -> Any:
    """PostgreSQL ``~``: NULL in, NULL out."""
    if pattern is None or value is None:
        return None
    return int(re.search(pattern, value) is not None)


def _first_rejection(statements: Any, row: dict[str, Any]) -> str | None:
    """Replay the CHECK adds in order against one stored row.

    Like PostgreSQL, each ``ADD CONSTRAINT`` validates the stored row when it runs;
    the name of the first CHECK that rejects it is the one that would abort the
    bootstrap. SQLite evaluates the expressions (``~`` becomes ``REGEXP``).
    """
    connection = sqlite3.connect(":memory:")
    try:
        connection.create_function("REGEXP", 2, _regexp)
        connection.create_function(
            "char_length", 1, lambda value: None if value is None else len(value)
        )
        connection.execute(f"CREATE TABLE intents ({', '.join(_INTENT_COLUMNS)})")
        values = [row.get(column) for column in _INTENT_COLUMNS]
        connection.execute(
            f"INSERT INTO intents VALUES ({', '.join('?' * len(_INTENT_COLUMNS))})",
            values,
        )
        for name, expression in _intent_checks(statements):
            expression = re.sub(
                r"(\w+) ~ ('(?:[^']|'')*')", r"\1 REGEXP \2", expression
            )
            rejected = connection.execute(
                f"SELECT count(*) FROM intents WHERE NOT ({expression})"
            ).fetchone()[0]
            if rejected:
                return name
        return None
    finally:
        connection.close()


STORED_LEVEL = {**LEVEL, "account": "kis_mock", "venue": "krx"}
STORED_DAILY = {**DAILY, "account": "kis_mock", "venue": "krx"}


def test_the_unfiltered_replay_would_reject_a_stored_v3_intent() -> None:
    """Why the bootstrap must not replay the superseded definitions."""
    for row in (STORED_LEVEL, STORED_DAILY):
        assert (
            _first_rejection(bootstrap._DDL_STATEMENTS, row)
            == "ck_execution_intents_schema_version"
        )
    # ... and the final definitions alone accept both bindings.
    final = dict(_intent_checks(bootstrap._DDL_STATEMENTS))
    only_final = [
        f"ALTER TABLE review.execution_intents ADD CONSTRAINT {name} CHECK ({sql})"
        for name, sql in final.items()
    ]
    for row in (STORED_LEVEL, STORED_DAILY):
        assert _first_rejection(only_final, row) is None


def test_the_applied_replay_accepts_a_stored_level_plan_and_daily_plan_intent() -> None:
    applied = bootstrap.installable_ddl()
    assert _first_rejection(applied, STORED_LEVEL) is None
    assert _first_rejection(applied, STORED_DAILY) is None
    assert _first_rejection(applied, _upbit_sql_row()) is None


def test_each_intent_check_is_installed_once_with_its_final_definition() -> None:
    raw = _intent_checks(bootstrap._DDL_STATEMENTS)
    applied = _intent_checks(bootstrap.installable_ddl())
    names = [name for name, _ in applied]
    assert len(names) == len(set(names)), "a CHECK is added more than once"
    assert dict(applied) == dict(raw), "the surviving definition is not the last one"
    # The final definitions include the additive live-KIS account and shape;
    # the other two retain the previous definitions.
    final = dict(applied)
    assert final["ck_execution_intents_schema_version"] == "schema_version IN (1, 2, 3)"
    assert final["ck_execution_intents_v3_shape"] == HK8793.INTENT_V3_WITH_BINANCE_SQL
    assert (
        final["ck_execution_intents_plan_columns_v3_only"]
        == HK8063.INTENT_PLAN_COLUMNS_V3_ONLY_SQL
    )
    assert (
        final["ck_execution_intents_account_by_version"]
        == HK8793.INTENT_ACCOUNT_BY_VERSION_SQL
    )


def test_only_the_superseded_replays_are_removed() -> None:
    raw = bootstrap._DDL_STATEMENTS
    applied = bootstrap.installable_ddl()
    removed = Counter(raw) - Counter(applied)
    # Each redefined CHECK loses the DROP and ADD of every definition but the last
    # (v3_shape and plan_columns_v3_only are defined three times), and nothing else goes.
    adds = Counter(name for name, _ in _intent_checks(raw))
    assert set(adds) >= _REDEFINED
    assert sum(removed.values()) == 2 * sum(adds[name] - 1 for name in _REDEFINED)
    for statement in removed.elements():
        assert "ALTER TABLE review.execution_intents" in statement
        assert any(
            f"CONSTRAINT IF EXISTS {n}" in statement
            or f"CONSTRAINT {n} CHECK" in statement
            for n in _REDEFINED
        )
    kept = iter(raw)
    assert all(statement in kept for statement in applied), "order must be preserved"
    # The CHECKs only one migration defines, and the guards, are untouched.
    for name in ("ck_execution_intents_v1_shape", "ck_execution_intents_v2_shape"):
        assert name in dict(_intent_checks(applied))
    assert [s for s in raw if "CREATE OR REPLACE FUNCTION" in s] == [
        s for s in applied if "CREATE OR REPLACE FUNCTION" in s
    ]
