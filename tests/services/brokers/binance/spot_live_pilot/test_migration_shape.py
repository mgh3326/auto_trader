"""Render P7 DDL offline; database round trips run only in CI."""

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
    assert "ck_binance_spot_pilot_claim_terms" in sql


def test_downgrade_refuses_to_lose_evidence_under_lock() -> None:
    sql = _render("downgrade")
    assert (
        sql.index("LOCK TABLE") < sql.index("RAISE EXCEPTION") < sql.index("DROP TABLE")
    )
