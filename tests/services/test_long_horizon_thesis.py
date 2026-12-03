"""Operator thesis storage, review decisions, and performance evidence."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.services.long_horizon_thesis import Thesis, ThesisInput, latest_theses
from app.services.long_horizon_thesis_report import Fill, monthly_report, performance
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


def test_price_and_non_price_invalidation_and_invalid_inputs():
    thesis = Thesis(**thesis_input().model_dump(), id=1, created_at=NOW)
    assert thesis.review_reason(Decimal(90), NOW.date()) == "price_invalidated"
    assert thesis.review_reason(Decimal(91), NOW.date()) == "thesis_intact"
    assert thesis.review_reason(None, NOW.date()) == "close_unavailable"
    assert thesis.review_reason(None, thesis.next_review_date) == "review_due"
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


def test_insert_only_migration_refuses_mutation_and_downgrade(monkeypatch):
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
    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in ddl
    assert "GRANT INSERT (account_ref" in ddl
    assert "recorded_by) ON review.long_horizon_theses TO at_desk_login" in ddl
    assert "DO $thesis_operator$" in ddl
    assert (
        "RAISE WARNING 'Long-horizon thesis grants skipped: at_desk_login is absent'"
        in ddl
    )
    assert "EXCEPTION WHEN insufficient_privilege" in ddl
    assert "recorded_by) ON review.long_horizon_theses TO at_app" not in ddl
    assert "length(recorded_by) <= 128" in ddl
    with pytest.raises(RuntimeError, match="append-only"):
        migration.downgrade()


def test_monthly_account_change_and_buy_hold_keep_legacy_and_strategy_separate():
    result = performance(
        Decimal(10),
        Decimal(9),
        Decimal(100),
        Decimal(120),
        [
            Fill("buy", Decimal(3), Decimal(105), Decimal(3), True),
            Fill("sell", Decimal(4), Decimal(110), Decimal(4), False),
        ],
    )
    assert result["status"] == "measured"
    assert result["buy_and_hold_change"] == 200
    assert result["realized_change"] == 36
    assert result["unrealized_change"] == 162
    assert result["change_vs_buy_and_hold"] == -2
    assert result["strategy_bought_quantity"] == 3
    assert result["attribution"]["legacy"]["ending_quantity"] == 6
    assert result["attribution"]["strategy"]["ending_quantity"] == 3


def test_unbound_account_preserves_the_benchmark_but_never_claims_zero_pnl():
    result = performance(Decimal(10), Decimal(10), Decimal(100), Decimal(120), None)
    assert result["status"] == "unmeasured"
    assert result["reason"] == "account_binding_unproven"
    assert result["buy_and_hold_change"] == 200
    assert result["realized_change"] is None
    assert result["attribution"] is None
    mismatch = performance(Decimal(10), Decimal(9), Decimal(100), Decimal(120), [])
    assert mismatch["reason"] == "fills_do_not_reconcile"


@pytest.mark.asyncio
async def test_monthly_report_uses_period_cutoff_and_retains_unmeasured_positions(
    monkeypatch,
):
    from app.services import long_horizon_thesis_report as report

    created = datetime(2026, 11, 4, tzinfo=UTC)
    thesis = Thesis(**thesis_input().model_dump(), id=1, created_at=created)
    latest = AsyncMock(return_value=[thesis])
    quantity = AsyncMock(side_effect=[Decimal(10), Decimal(13)])
    bars = AsyncMock(
        side_effect=[
            {"005930": (SimpleNamespace(close=Decimal(100), time=created),)},
            {
                "005930": (
                    SimpleNamespace(
                        close=Decimal(120), time=NOW.replace(month=11, day=30)
                    ),
                )
            },
        ]
    )
    monkeypatch.setattr(report, "latest_theses", latest)
    monkeypatch.setattr(report, "_quantity", quantity)
    monkeypatch.setattr(report.readers, "bars_for", bars)
    monkeypatch.setattr(
        report,
        "_read_fills",
        AsyncMock(return_value=(None, "account_binding_unproven")),
    )
    result = await monthly_report(None, "2026-11", NOW, account_refs={REF})
    assert result["cutoff"] == "2026-11-30T23:59:59.999999+09:00"
    assert latest.call_args.kwargs["account_refs"] == {REF}
    (row,) = result["positions"]
    assert row["legacy_quantity_at_thesis"] == 10
    assert row["ending_quantity"] == 13
    assert row["status"] == "unmeasured"


@pytest.mark.asyncio
async def test_fills_never_fall_back_from_an_unbound_ref_to_account_mode(monkeypatch):
    from app.services import kis_mock_level_plan_holdings
    from app.services.long_horizon_thesis_report import _read_fills

    monkeypatch.setattr(
        kis_mock_level_plan_holdings, "_account_ref", lambda: "acct_" + "ab" * 16
    )
    thesis = Thesis(**thesis_input().model_dump(), id=1, created_at=NOW)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    )
    assert await _read_fills(db, thesis, NOW + timedelta(days=1)) == (
        None,
        "account_binding_unproven",
    )
    query = db.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert REF in query.params.values()
    assert "kis_mock" not in query.params.values()


def test_upbit_symbol_is_preserved_on_registration_and_reload():
    data = thesis_input(market="upbit", symbol="krw-btc")
    assert data.symbol == "KRW-BTC"
    assert Thesis(**data.model_dump(), id=1, created_at=NOW).symbol == "KRW-BTC"


def test_binance_registration_refuses_unsupported_report_market():
    with pytest.raises(ValidationError, match="unsupported_thesis_market"):
        thesis_input(market="binance", symbol="BTCUSDT")


@pytest.mark.asyncio
async def test_configured_kis_mock_ref_without_exact_fill_evidence_remains_unmeasured(
    monkeypatch,
):
    from app.services import kis_mock_level_plan_holdings
    from app.services.long_horizon_thesis_report import _read_fills

    ref = "acct_" + "ab" * 16
    monkeypatch.setattr(kis_mock_level_plan_holdings, "_account_ref", lambda: ref)
    thesis = Thesis(**thesis_input(account_ref=ref).model_dump(), id=1, created_at=NOW)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
    fills, reason = await _read_fills(db, thesis, NOW + timedelta(days=1))
    assert fills is None and reason == "account_binding_unproven"
    db.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_mock_balance_chooses_latest_batch_before_filtering_symbol():
    from app.services.long_horizon_thesis_report import _quantity

    thesis = Thesis(
        **thesis_input(account_ref="acct_" + "ab" * 16).model_dump(),
        id=1,
        created_at=NOW,
    )

    async def scalar(query, params):
        # Simulate a later complete balance that has no plan row for the symbol.
        # Filtering first would instead find the prior day's ten-share row.
        sql = str(query)
        return None if sql.index("LIMIT 1") < sql.index("p.symbol =") else "10"

    assert await _quantity(SimpleNamespace(scalar=scalar), thesis, NOW) is None


@pytest.mark.asyncio
async def test_commit_requires_operator_database_configuration(monkeypatch):
    monkeypatch.delenv("HK8235_MISSING_OPERATOR_DSN", raising=False)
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
            "--commit",
            "--database-url-env",
            "HK8235_MISSING_OPERATOR_DSN",
        ]
    )
    with pytest.raises(ValueError, match="operator_database_url_required"):
        await cli.run(args)


@pytest.mark.asyncio
async def test_a_bound_fill_cannot_prove_interval_coverage():
    from app.services.long_horizon_thesis_report import _read_fills

    thesis = Thesis(**thesis_input().model_dump(), id=1, created_at=NOW)
    end = NOW + timedelta(days=1)
    trade = SimpleNamespace(id=2, side="buy", quantity=1, price=100, fee=0)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [(trade, True)]))
    )
    assert await _read_fills(db, thesis, end) == (None, "fill_coverage_unproven")
    from app.services.long_horizon_thesis_report import FillCoverage

    coverage = FillCoverage(
        account_ref=REF,
        market="kr",
        symbol=thesis.symbol,
        start_exclusive=NOW,
        end_inclusive=end,
        trade_ids={2, 3, 4},
        evidence_ref="broker-confirmed inventory",
    )
    assert await _read_fills(db, thesis, end, coverage) == (
        None,
        "fill_coverage_unproven",
    )
    fills, _ = await _read_fills(
        db, thesis, end, coverage.model_copy(update={"trade_ids": {2}})
    )
    assert fills == (Fill("buy", Decimal(1), Decimal(100), Decimal(0), True),)


def test_report_accepts_explicit_coverage_file():
    args = cli.parse_args(
        ["report", "--month", "2026-11", "--fill-coverage", "fills.json"]
    )
    assert args.fill_coverage == Path("fills.json")


@pytest.mark.parametrize("malformed", ["null", "{}"])
def test_malformed_coverage_file_returns_structured_error(
    monkeypatch, tmp_path, capsys, malformed
):
    import json
    import sys

    from app.core import db

    def never_connect():
        pytest.fail("malformed coverage reached the session boundary")

    monkeypatch.setattr(db, "AsyncSessionLocal", never_connect)
    path = tmp_path / "fills.json"
    path.write_text(malformed)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "long_horizon_thesis",
            "report",
            "--month",
            "2026-11",
            "--fill-coverage",
            str(path),
        ],
    )
    assert cli.main() == 2
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_thesis"


@pytest.mark.asyncio
async def test_stage3_rollback_removes_post_cutover_thesis_grants_before_acl_check(
    monkeypatch,
):
    from scripts.db_roles import core

    item = {
        "kind": "schema",
        "schema": "review",
        "name": "review",
        "expected_owner": "owner",
    }
    before = []
    after = [
        {
            "grantee": "at_app",
            "grantor": "owner",
            "privilege_type": "USAGE",
            "is_grantable": False,
        }
    ]
    added = {
        "grantee": "at_desk_login",
        "grantor": "owner",
        "privilege_type": "USAGE",
        "is_grantable": False,
    }
    acl = after + [added]
    commands = []

    async def catalog(conn, target):
        return {"owner": "owner"}

    async def rows(conn, target):
        return acl.copy()

    async def inverse(conn, target, current, previous):
        assert current == after
        acl[:] = previous

    async def execute(sql):
        commands.append(sql)
        if sql == "REVOKE USAGE ON SCHEMA review FROM at_desk_login":
            acl.remove(added)

    monkeypatch.setattr(core, "catalog_object", catalog)
    monkeypatch.setattr(core, "acl_rows", rows)
    monkeypatch.setattr(core, "set_acl", inverse)
    conn = SimpleNamespace(fetchval=AsyncMock(side_effect=[0, True]), execute=execute)
    await core.rollback3(
        conn, {"before": [{"item": item, "old": before, "new": after}]}
    )
    assert acl == []
    assert commands[0] == "REVOKE USAGE ON SCHEMA review FROM at_desk_login"
    assert (
        "REVOKE SELECT ON review.long_horizon_theses FROM at_desk_login" in commands[1]
    )
    assert "REVOKE INSERT (account_ref" in commands[1]
    assert "DROP" not in " ".join(commands) and "DELETE" not in " ".join(commands)
