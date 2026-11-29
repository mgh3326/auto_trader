"""ROB-1470 migration shape (offline render) and dispatch wiring (no database)."""

from __future__ import annotations

import ast
import importlib.util
import inspect
import io
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.base import Base
from app.models.order_proposals import OrderProposal
from app.models.strategy_sleeves import StrategySleeve, StrategySleeveVersion
from app.services.order_proposals import dispatch
from app.services.order_proposals.auto_approve_audit import (
    _KNOWN_REASON_CODES,
    build_auto_approve_rejection_attempt,
    build_auto_approve_rejection_card_block,
)
from app.services.strategy_sleeves.vocabulary import (
    CANARY_RULES,
    SleeveGateReason,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261102_rob1470_strategy_sleeves.py"


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("rob1470_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(fn: str) -> str:
    module = _load_migration()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "output_buffer": buffer,
            "target_metadata": Base.metadata,
        },
    )
    with Operations.context(context):
        getattr(module, fn)()
    return buffer.getvalue()


def _hk5441_alters(table: str) -> str:
    path = ROOT / "alembic/versions/20261120_hk5441_upbit_intent_gateway.py"
    spec = importlib.util.spec_from_file_location("hk5441_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _table_block(sql: str, table: str) -> str:
    start = sql.index(f"CREATE TABLE review.{table} (")
    return sql[start : sql.index(";", start)]


def test_migration_follows_the_current_head() -> None:
    module = _load_migration()
    assert module.revision == "20261102_rob1470_sleeves"
    assert module.down_revision == "20261101_rob1440_intent_gw"
    assert len(module.revision) <= 32  # alembic_version.version_num


def test_migration_is_additive_only() -> None:
    sql = _render("upgrade")
    upper = sql.upper()
    assert "DROP TABLE" not in upper
    assert "DROP COLUMN" not in upper
    alters = [
        line for line in sql.splitlines() if line.upper().startswith("ALTER TABLE")
    ]
    assert alters, "the nullable sleeve_id column and its FK"
    for line in alters:
        assert "review.order_proposals" in line
        assert "ADD" in line.upper()
    assert "ADD COLUMN sleeve_id BIGINT" in sql
    grants = sql.split("DO $$ BEGIN IF EXISTS", 1)[1]
    assert "DELETE" not in grants
    assert "UPDATE" not in grants


@pytest.mark.parametrize("model", [StrategySleeve, StrategySleeveVersion])
def test_migration_columns_and_checks_match_the_model(model: type) -> None:
    table: sa.Table = model.__table__  # type: ignore[attr-defined]
    # The table as created (20261102) plus what hk 5441 added to it
    # (``strategy_sleeves.execution_path``).
    block = _table_block(_render("upgrade"), table.name) + _hk5441_alters(table.name)
    for column in table.columns:
        assert f"{column.name} " in block, column.name
    checks = [c for c in table.constraints if isinstance(c, sa.CheckConstraint)]
    assert checks
    for check in checks:
        if str(check.name).endswith("account_market"):
            # Widened by 20261120_hk5637_sleeve_kiwoom (tests below).
            continue
        assert str(check.sqltext) in block, str(check.sqltext)
        assert f"CONSTRAINT {check.name} CHECK" in block, check.name


def test_order_proposals_model_carries_the_same_nullable_fk() -> None:
    column = OrderProposal.__table__.c.sleeve_id  # type: ignore[attr-defined]
    assert column.nullable is True
    [fk] = column.foreign_keys
    assert fk.target_fullname == "review.strategy_sleeves.id"
    assert fk.ondelete == "RESTRICT"
    assert "fk_order_proposals_sleeve_id_strategy_sleeves" in _render("upgrade")


def test_guards_cover_every_write_on_both_tables_and_the_tag() -> None:
    sql = _render("upgrade")
    for statement in (
        "BEFORE UPDATE OR DELETE ON review.strategy_sleeves",
        "BEFORE TRUNCATE ON review.strategy_sleeves",
        "BEFORE INSERT OR UPDATE OR DELETE ON review.strategy_sleeve_versions",
        "BEFORE TRUNCATE ON review.strategy_sleeve_versions",
        "BEFORE INSERT ON review.order_proposals",
        "BEFORE UPDATE OF sleeve_id ON review.order_proposals",
    ):
        assert statement in sql, statement


def test_proposal_triggers_run_no_code_for_an_untagged_write() -> None:
    """The WHEN clauses call no function and skip every sleeve_id IS NULL row."""
    ddl = "\n".join(_load_migration().GUARD_DDL)
    assert "WHEN (NEW.sleeve_id IS NOT NULL)" in ddl
    assert "WHEN (OLD.sleeve_id IS DISTINCT FROM NEW.sleeve_id)" in ddl
    for line in ddl.splitlines():
        if line.strip().startswith("FOR EACH ROW WHEN"):
            assert "review." not in line and "(" not in line.split("WHEN", 1)[1][2:]


def test_version_guard_requires_the_next_version() -> None:
    ddl = "\n".join(_load_migration().GUARD_DDL)
    assert "NEW.version <> coalesce(last_version, 0) + 1" in ddl


def test_downgrade_refuses_rows_before_dropping_anything() -> None:
    sql = _render("downgrade")
    assert "LOCK TABLE review.strategy_sleeves" in sql
    assert "sleeve_id IS NOT NULL" in sql
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP INDEX")
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP TABLE")


def test_every_canary_rule_runs_in_a_sleeve_market() -> None:
    for rule in CANARY_RULES.values():
        assert rule.markets <= {"equity_kr", "equity_us", "crypto"}
        if rule.rule_id.startswith("rob1458."):
            assert rule.design_section.startswith("4.")
        else:
            # hk 3795 basket 1: its design section names the design document.
            assert rule.design_section.strip()


# ---------------------------------------------------------------- dispatch wiring


def _dispatch_tree() -> ast.AsyncFunctionDef:
    tree = ast.parse(textwrap.dedent(inspect.getsource(dispatch.dispatch_proposal)))
    [node] = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)]
    return node


def _call_line(node: ast.AST, name: str) -> int:
    lines = [
        n.lineno
        for n in ast.walk(node)
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Name) and n.func.id == name)
            or (isinstance(n.func, ast.Attribute) and n.func.attr == name)
        )
    ]
    assert lines, name
    return min(lines)


def test_sleeve_gate_runs_before_revalidation_and_daily_budget() -> None:
    node = _dispatch_tree()
    gate = _call_line(node, "evaluate_sleeve_for_dispatch")
    assert gate < _call_line(node, "revalidate_fn")
    assert gate < _call_line(node, "auto_approved_daily_notional")


def test_sleeve_gate_is_reached_only_for_a_tagged_proposal() -> None:
    node = _dispatch_tree()
    [branch] = [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.If)
        and any(
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Name)
            and c.func.id == "evaluate_sleeve_for_dispatch"
            for c in ast.walk(n)
        )
        and "sleeve_id" in ast.unparse(n.test)
    ]
    assert ast.unparse(branch.test) == (
        "limits is not None and getattr(group, 'sleeve_id', None) is not None"
    )
    # A refused verdict ends the auto lane: limits becomes None in the branch.
    assert "limits = None" in ast.unparse(branch)


def test_every_sleeve_reason_survives_the_audit_projection_onto_the_card() -> None:
    assert {r.value for r in SleeveGateReason} <= _KNOWN_REASON_CODES
    decisions = dispatch._sleeve_fallback_decisions(
        rungs=[type("R", (), {"rung_index": 0, "state": "pending_approval"})()],
        verdict=type(
            "V",
            (),
            {
                "reason": SleeveGateReason.BUDGET_EXCEEDED,
                "details": {
                    "sleeve_id": "7",
                    "sleeve_version": "3",
                    "sleeve_state": "live",
                    "sleeve_used": "500",
                    "sleeve_order_notional": "501",
                    "sleeve_used_after": "1001",
                    "sleeve_budget_cap": "1000",
                    "sleeve_net_pnl": "-12.5",
                    "sleeve_loss_limit": "100",
                },
            },
        )(),
        policy_version="2026-11-02.1",
    )
    attempt = build_auto_approve_rejection_attempt(
        decisions=decisions, now=datetime(2026, 11, 2, tzinfo=UTC)
    )
    assert attempt is not None
    [rung] = attempt["rungs"]
    assert rung["reason_code"] == "sleeve_budget_exceeded"
    for key in (
        "sleeve_id",
        "sleeve_used_after",
        "sleeve_budget_cap",
        "sleeve_net_pnl",
        "sleeve_loss_limit",
        "sleeve_state",
    ):
        assert key in rung["inputs"], key
    card = build_auto_approve_rejection_card_block(
        {"auto_approve_rejections": [attempt]}
    )
    assert card is not None and "sleeve_budget_exceeded" in card


def test_preregistration_rules_are_in_the_schema() -> None:
    sql = _render("upgrade")
    assert "CONSTRAINT ck_strategy_sleeve_versions_live_requires_prereg CHECK" in sql
    ddl = "\n".join(_load_migration().GUARD_DDL)
    assert "pre-registration is frozen once the sleeve has been live" in ddl
    for column in (
        "prereg_metric",
        "prereg_min_effect_pct",
        "prereg_horizon_sessions",
        "prereg_max_duration_days",
    ):
        assert f"v.{column} IS DISTINCT FROM NEW.{column}" in ddl, column


# --- hk 5637 (3795 T1m-b): the Kiwoom mock combination ---------------------------

KIWOOM_MIGRATION = ROOT / "alembic/versions/20261120_hk5637_sleeve_kiwoom.py"


def _load_kiwoom_migration() -> Any:
    spec = importlib.util.spec_from_file_location("hk5637_migration", KIWOOM_MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_kiwoom(fn: str) -> str:
    module = _load_kiwoom_migration()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    with Operations.context(context):
        getattr(module, fn)()
    return buffer.getvalue()


def test_kiwoom_migration_follows_the_mandate_head() -> None:
    module = _load_kiwoom_migration()
    assert module.revision == "20261120_hk5637_sleeve_kiwoom"
    assert module.down_revision == "20261120_hk5528_mandate"
    assert len(module.revision) <= 32  # alembic_version.version_num


def test_kiwoom_check_text_equals_the_model_and_only_adds_one_combination() -> None:
    from app.models.strategy_sleeves import (
        ACCOUNT_MARKET_SQL,
        SLEEVE_ACCOUNT_MARKETS,
    )

    module = _load_kiwoom_migration()
    # hk 5421 widened the CHECK once more; its previous text is this one's.
    assert _load_kiwoom_us_migration()._PREVIOUS_ACCOUNT_MARKET_SQL == (
        module.ACCOUNT_MARKET_SQL
    )
    assert ACCOUNT_MARKET_SQL.startswith(module.ACCOUNT_MARKET_SQL + " OR ")
    # The previous CHECK is the original migration's literal, untouched.
    previous = _load_migration()._ACCOUNT_MARKET_SQL
    assert module._PREVIOUS_ACCOUNT_MARKET_SQL == previous
    assert module.ACCOUNT_MARKET_SQL.startswith(previous + " OR ")
    assert SLEEVE_ACCOUNT_MARKETS[-2] == ("kiwoom_mock", "equity_kr")
    added = module.ACCOUNT_MARKET_SQL[len(previous) :]
    assert added == " OR (account_mode = 'kiwoom_mock' AND market = 'equity_kr')"


def test_kiwoom_migration_is_additive_and_grants_no_write_beyond_insert() -> None:
    sql = _render_kiwoom("upgrade")
    upper = sql.upper()
    assert "DROP TABLE" not in upper
    assert "DROP COLUMN" not in upper
    assert "CREATE TABLE" not in upper
    # Only the one CHECK of the sleeve identity table is touched.
    for line in sql.splitlines():
        if line.upper().startswith("ALTER TABLE"):
            assert line.startswith("ALTER TABLE review.strategy_sleeves ")
            assert "ck_strategy_sleeves_account_market" in line
    assert "kiwoom_mock" in sql
    grants = sql.split("DO $$ BEGIN IF EXISTS", 1)[1]
    assert "pg_roles WHERE rolname = 'at_app'" in grants
    assert "GRANT SELECT, INSERT ON review.strategy_sleeves TO at_app" in grants
    assert "DELETE" not in grants
    assert "UPDATE" not in grants


def test_kiwoom_downgrade_refuses_kiwoom_sleeves_before_changing_the_check() -> None:
    sql = _render_kiwoom("downgrade")
    assert "LOCK TABLE review.strategy_sleeves" in sql
    assert "account_mode = 'kiwoom_mock'" in sql
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP CONSTRAINT")
    assert sql.index("DROP CONSTRAINT") < sql.index("ADD CONSTRAINT")
    restored = sql.split("ADD CONSTRAINT", 1)[1]
    assert "kiwoom_mock" not in restored


def test_the_only_kiwoom_combination_is_mock_kr_and_no_live_one_changed() -> None:
    from app.models.strategy_sleeves import SLEEVE_ACCOUNT_MARKETS
    from app.services.strategy_sleeves import vocabulary

    assert [c for c in SLEEVE_ACCOUNT_MARKETS if c[0].startswith("kiwoom")] == [
        ("kiwoom_mock", "equity_kr"),
        ("kiwoom_mock_us", "equity_us"),
    ]
    assert SLEEVE_ACCOUNT_MARKETS[:5] == (
        ("kis_live", "equity_kr"),
        ("kis_live", "equity_us"),
        ("toss_live", "equity_kr"),
        ("toss_live", "equity_us"),
        ("upbit", "crypto"),
    )
    assert vocabulary.LEDGER_IDENTITY == {
        "kis_live": ("kis", "live"),
        "toss_live": ("toss", "live"),
        "upbit": ("upbit", "live"),
        "kiwoom_mock": ("kiwoom", "mock"),
        "kiwoom_mock_us": ("kiwoom", "mock"),
    }
    assert {m for m, _ in SLEEVE_ACCOUNT_MARKETS} == set(vocabulary.LEDGER_IDENTITY)


def test_kiwoom_migration_passes_the_expand_contract_lint_for_its_task() -> None:
    """The required PR lint refuses a non-trivial module without the task marker."""
    from scripts.ci import migration_expand_contract_lint as lint

    source = KIWOOM_MIGRATION.read_text(encoding="utf-8")
    assert lint.violations(source, "5637") == []
    # The marker names this task only.
    assert lint.violations(source, "5638") != []


# --- hk 5421: the Kiwoom US mock combination ---------------------------------

KIWOOM_US_MIGRATION = ROOT / "alembic/versions/20261129_hk5421_sleeve_kiwoom_us.py"


def _load_kiwoom_us_migration() -> Any:
    spec = importlib.util.spec_from_file_location(
        "hk5421_migration", KIWOOM_US_MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_kiwoom_us(fn: str) -> str:
    module = _load_kiwoom_us_migration()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    with Operations.context(context):
        getattr(module, fn)()
    return buffer.getvalue()


def test_kiwoom_us_migration_revision_fits_and_follows_its_parent() -> None:
    module = _load_kiwoom_us_migration()
    assert module.revision == "20261129_hk5421_sleeve_kiwoom_us"
    # Review r4730918294: the parent is the base's single head, so the chain
    # stays linear.
    assert module.down_revision == "20261129_hk7347_krx_short_bal"
    assert len(module.revision) <= 32  # alembic_version.version_num


def test_kiwoom_us_check_text_equals_the_model_and_only_adds_one_combination() -> None:
    from app.models.strategy_sleeves import (
        ACCOUNT_MARKET_SQL,
        SLEEVE_ACCOUNT_MARKETS,
    )

    module = _load_kiwoom_us_migration()
    assert module.ACCOUNT_MARKET_SQL == ACCOUNT_MARKET_SQL
    assert module._PREVIOUS_ACCOUNT_MARKET_SQL == (
        _load_kiwoom_migration().ACCOUNT_MARKET_SQL
    )
    assert SLEEVE_ACCOUNT_MARKETS[-1] == ("kiwoom_mock_us", "equity_us")
    added = module.ACCOUNT_MARKET_SQL[len(module._PREVIOUS_ACCOUNT_MARKET_SQL) :]
    assert added == " OR (account_mode = 'kiwoom_mock_us' AND market = 'equity_us')"


def test_kiwoom_us_migration_is_additive_and_grants_no_write_beyond_insert() -> None:
    sql = _render_kiwoom_us("upgrade")
    upper = sql.upper()
    assert "DROP TABLE" not in upper
    assert "DROP COLUMN" not in upper
    # Only the new sleeve-send table is created.
    assert upper.count("CREATE TABLE") == 1
    for line in sql.splitlines():
        if line.upper().startswith("ALTER TABLE"):
            assert line.startswith("ALTER TABLE review.strategy_sleeves ")
            assert "ck_strategy_sleeves_account_market" in line
    assert "CREATE TABLE review.kiwoom_mock_sleeve_sends" in sql
    grants = sql.split("DO $$ BEGIN IF EXISTS", 1)[1]
    assert "GRANT SELECT, INSERT ON review.strategy_sleeves TO at_app" in grants
    assert "GRANT SELECT, INSERT ON review.kiwoom_mock_sleeve_sends TO at_app" in grants
    assert "DELETE" not in grants
    assert "UPDATE" not in grants


def test_the_sleeve_send_table_is_insert_only_and_matches_the_model() -> None:
    from app.models.strategy_sleeves import KiwoomMockSleeveSend

    sql = _render_kiwoom_us("upgrade")
    assert (
        "CREATE OR REPLACE FUNCTION review.kiwoom_mock_sleeve_sends_reject_mutation"
        in sql
    )
    assert "BEFORE UPDATE OR DELETE ON review.kiwoom_mock_sleeve_sends" in sql
    assert "BEFORE TRUNCATE ON review.kiwoom_mock_sleeve_sends" in sql
    table: sa.Table = KiwoomMockSleeveSend.__table__  # type: ignore[attr-defined]
    block = sql.split("CREATE TABLE review.kiwoom_mock_sleeve_sends", 1)[1].split(
        ";", 1
    )[0]
    for column in table.columns:
        assert f"{column.name} " in block, column.name
    for check in table.constraints:
        if isinstance(check, sa.CheckConstraint):
            assert str(check.sqltext) in block, str(check.sqltext)
    assert "FOREIGN KEY" not in block.upper()


def test_kiwoom_us_downgrade_refuses_us_sleeves_before_changing_the_check() -> None:
    sql = _render_kiwoom_us("downgrade")
    assert "LOCK TABLE review.strategy_sleeves" in sql
    assert "account_mode = 'kiwoom_mock_us'" in sql
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP CONSTRAINT")
    assert "FROM review.kiwoom_mock_sleeve_sends" in sql
    restored = sql.split("ADD CONSTRAINT", 1)[1]
    assert "kiwoom_mock_us" not in restored
    assert "kiwoom_mock'" in restored


def test_kiwoom_us_migration_passes_the_expand_contract_lint_for_its_task() -> None:
    from scripts.ci import migration_expand_contract_lint as lint

    source = KIWOOM_US_MIGRATION.read_text(encoding="utf-8")
    assert lint.violations(source, "5421") == []
