"""Render P7 DDL offline; database round trips run only in CI."""

import ast
import importlib.util
import io
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations

MIGRATION = (
    Path(__file__).resolve().parents[5]
    / "alembic/versions/20261214_hk8926_spot_pilot.py"
)


def _render(method: str) -> str:
    spec = importlib.util.spec_from_file_location("p7_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        getattr(module, method)()
    return output.getvalue()


def test_append_only_and_conditional_grants() -> None:
    sql = _render("upgrade")
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in sql
    assert "binance_spot_pilot_global_evidence_lock" in sql
    assert "pg_advisory_xact_lock(7441001)" in sql
    assert "RAISE EXCEPTION 'Binance spot pilot journal is append-only'" in sql
    assert "rolname = 'at_app'" in sql
    assert "GRANT SELECT, INSERT ON review.binance_spot_pilot_events TO at_app" in sql
    assert "review.binance_spot_pilot_events_id_seq TO at_app" in sql
    assert "rolname = 'at_factortrail_reader'" in sql
    assert "rolname = 'factortrail_board_login'" in sql
    assert (
        "GRANT SELECT ON review.binance_spot_pilot_events TO at_factortrail_reader"
        in sql
    )
    assert (
        "GRANT INSERT ON review.binance_spot_pilot_events TO at_factortrail_reader"
        not in sql
    )


def test_claim_and_dispatch_are_fenced_by_unique_indexes() -> None:
    sql = _render("upgrade")
    assert "UNIQUE INDEX uq_binance_spot_pilot_once" in sql
    assert (
        "'claim','dispatch','outcome','cancel_claim','cancel_dispatch','cancel_outcome'"
        in sql
    )
    assert "UNIQUE INDEX uq_binance_spot_pilot_request" in sql
    assert "UNIQUE INDEX uq_binance_spot_pilot_trade" in sql
    assert "limit_price * quantity <= 200" in sql
    assert "line_price IS NOT NULL AND line_price > 0" in sql
    assert (
        "line_price NOT IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric)"
        in sql
    )
    assert "ck_binance_spot_pilot_claim_terms" in sql


def test_downgrade_refuses_to_lose_evidence_under_lock() -> None:
    sql = _render("downgrade")
    assert (
        sql.index("LOCK TABLE") < sql.index("RAISE EXCEPTION") < sql.index("DROP TABLE")
    )


def test_migration_chain_remains_single_head() -> None:
    revisions = {}
    for path in MIGRATION.parent.glob("*.py"):
        values = {}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                name, value = node.target.id, node.value
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name, value = node.targets[0].id, node.value
            else:
                continue
            if name in {"revision", "down_revision"} and value is not None:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    values[name] = {value.value}
                elif isinstance(value, (ast.Tuple, ast.List)):
                    values[name] = {
                        item.value
                        for item in value.elts
                        if isinstance(item, ast.Constant)
                        and isinstance(item.value, str)
                    }
        if "revision" in values:
            revisions[next(iter(values["revision"]))] = values.get(
                "down_revision", set()
            )
    parents = set().union(*revisions.values())
    assert len(set(revisions) - parents) == 1
    assert revisions["20261214_hk8926_spot_pilot"] == {"20261214_hk8717_table_cleanup"}
