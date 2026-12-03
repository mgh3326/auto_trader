"""Operator thesis storage, review decisions, and performance evidence."""

from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.services.long_horizon_thesis import Thesis, ThesisInput, latest_theses
from scripts import long_horizon_thesis as cli

pytestmark = pytest.mark.unit
REF = "kis:0123456789abcdef"
NOW = datetime(2026, 12, 3, tzinfo=UTC)


def thesis_input(**overrides):
    return ThesisInput.model_validate(
        {
            "account_ref": REF,
            "market": "kr",
            "symbol": "005930",
            "thesis": "durable economics",
            "invalidate_at_or_below": "90",
            "next_review_date": "2026-12-15",
            "recorded_by": "operator:tester",
            **overrides,
        }
    )


def test_invalid_non_price_condition_and_actor():
    with pytest.raises(ValidationError, match="missing_non_price_condition"):
        thesis_input(non_price_invalidated=True)
    with pytest.raises(ValidationError, match="recorded_by"):
        thesis_input(recorded_by="system:tester")


@pytest.mark.asyncio
async def test_latest_query_is_point_in_time_and_account_scoped():
    thesis = Thesis(**thesis_input().model_dump(), id=1, created_at=NOW)
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(mappings=lambda: [thesis.model_dump()])
        )
    )
    assert await latest_theses(db, NOW, market="kr", account_refs={REF}) == [thesis]
    sql = str(
        db.execute.call_args.args[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "DISTINCT ON" in sql
    assert "created_at <=" in sql
    assert "created_at DESC, review.long_horizon_theses.id DESC" in sql
    assert REF in sql


@pytest.mark.asyncio
async def test_set_preview_validates_without_any_session():
    def never():
        pytest.fail("preview attempted a DB session")

    args = cli.parse_args(
        [
            "set",
            "--account-ref",
            REF,
            "--market",
            "kr",
            "--symbol",
            "005930",
            "--thesis",
            "durable economics",
            "--invalidate-at-or-below",
            "90",
            "--next-review-date",
            "2026-12-15",
            "--recorded-by",
            "operator:tester",
        ]
    )
    result = await cli.run(args, never)
    assert not result["persisted"]
    assert result["thesis"] == thesis_input().model_dump(mode="json")


@pytest.mark.parametrize("count", [0, 1])
def test_append_only_migration_uses_standard_grants_and_row_guard(monkeypatch, count):
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/20261203_hk8235_long_theses.py"
    )
    spec = spec_from_file_location("hk8235_migration", path)
    assert spec and spec.loader
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    statements = []
    monkeypatch.setattr(migration.op, "execute", statements.append)
    migration.upgrade()
    ddl = "\n".join(statements)
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in ddl
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in ddl
    assert "GRANT SELECT, INSERT ON review.long_horizon_theses TO at_app" in ddl
    assert "at_desk_login" not in ddl
    assert "length(recorded_by) <= 128" in ddl

    queries = []

    def execute(query):
        queries.append(str(query))
        return SimpleNamespace(scalar_one=lambda: count)

    monkeypatch.setattr(
        migration.op, "get_bind", lambda: SimpleNamespace(execute=execute)
    )
    dropped = []
    monkeypatch.setattr(
        migration.op,
        "drop_table",
        lambda table, *, schema: dropped.append((schema, table)),
    )
    statements.clear()
    if count:
        with pytest.raises(RuntimeError, match="contains records"):
            migration.downgrade()
        assert not dropped and not statements
    else:
        migration.downgrade()
        assert dropped == [("review", "long_horizon_theses")]
        assert statements == [
            "DROP TRIGGER long_horizon_theses_append_only ON review.long_horizon_theses",
            "DROP FUNCTION review.refuse_long_horizon_thesis_mutation()",
        ]
    assert queries == [
        "LOCK TABLE review.long_horizon_theses IN ACCESS EXCLUSIVE MODE",
        "SELECT count(*) FROM review.long_horizon_theses",
    ]


def test_upbit_symbol_is_preserved_on_registration_and_reload():
    data = thesis_input(market="upbit", symbol="krw-btc")
    assert data.symbol == "KRW-BTC"
    assert Thesis(**data.model_dump(), id=1, created_at=NOW).symbol == "KRW-BTC"


def test_binance_registration_refuses_unsupported_report_market():
    with pytest.raises(ValidationError, match="unsupported_thesis_market"):
        thesis_input(market="binance", symbol="BTCUSDT")
