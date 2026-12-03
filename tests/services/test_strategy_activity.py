from contextlib import asynccontextmanager

import pytest
from alembic.script import ScriptDirectory

from app.services.strategy_activity import strategy_activity
from scripts.export_market_data_schema import ROOT, offline_sql

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _ReadDb:
    def __init__(self, *, missing=(), omit_mock_orders=False):
        self.missing = set(missing)
        self.omit_mock_orders = omit_mock_orders
        self.statements = []
        self.parameters = []
        self.savepoints = 0

    @asynccontextmanager
    async def begin_nested(self):
        self.savepoints += 1
        yield

    async def execute(self, query, params):
        sql = str(query)
        self.statements.append(sql)
        self.parameters.append(params)
        for name in self.missing:
            if name in sql:
                raise RuntimeError("missing source")
        if "review.mock_strategy_orders" in sql:
            if self.omit_mock_orders:
                return _Result([])
            return _Result(
                [
                    {
                        "id": n,
                        "strategy_id": "level_plan.v1",
                        "venue": "binance_spot_demo",
                        "symbol": "BTCUSDT",
                        "side": "buy",
                        "status": "rejected" if n == 25 else "filled",
                        "activity_at": f"2026-12-{n:02d}",
                        "meta": {"executor": "level_plan_mock", "reason": "guard"},
                    }
                    for n in range(1, 26)
                ]
            )
        if "review.kis_mock_signal_ledger" in sql:
            return _Result(
                [{"id": 1, "strategy": "level_plan.v1", "created_at": "2026-12-03"}]
            )
        if "review.kiwoom_mock_signal_ledger" in sql:
            return _Result([])
        if "review.kis_mock_order_ledger" in sql:
            return _Result([])
        if "review.kiwoom_mock_order_ledger" in sql:
            return _Result([])
        if "level_plan_batches" in sql and "p.state = 'watch'" in sql:
            return _Result([{"plan_id": 12, "reason_code": "price_not_reached"}])
        if "SELECT MIN(latest.next_review_date)" in sql:
            return _Result([{"next_review_date": "2026-12-10"}])
        if "kis_live_p2_nxt_events" in sql or "kis_us_daymarket_pilot_events" in sql:
            if "tracked_signals" in sql and "entry_signal_id" in sql:
                return _Result(
                    [
                        {
                            "signal_id": "buy-1",
                            "kind": "claim",
                            "at": "2026-12-01",
                            "payload": {"side": "buy", "level_plan_id": "12"},
                        },
                        {
                            "signal_id": "buy-1",
                            "kind": "filled",
                            "at": "2026-12-02",
                            "payload": {},
                        },
                        {
                            "signal_id": "sell-1",
                            "kind": "claim",
                            "at": "2026-12-03",
                            "payload": {"side": "sell", "entry_signal_id": "buy-1"},
                        },
                        {
                            "signal_id": "sell-1",
                            "kind": "filled",
                            "at": "2026-12-04",
                            "payload": {},
                        },
                    ]
                )
            return _Result([])
        raise AssertionError(f"unhandled read: {sql}")


@pytest.mark.asyncio
async def test_activity_is_bounded_read_only_and_keeps_watch_and_fill_sources_separate():
    db = _ReadDb()
    activity = await strategy_activity(
        db,
        strategy_id="level_plan.v1",
        stage="mock_running",
        markets=["us"],
        history=[{"stage": "mock_running"}],
    )

    assert activity["status"] == "mock_running"
    assert activity["stage"] == "mock_running"
    assert activity["history"] == [{"stage": "mock_running"}]
    assert len(activity["signals"]) == 20
    assert len(activity["fills"]) == 20
    assert activity["why_not_bought"]["level_plan_watch_reasons"] == [
        {"plan_id": 12, "reason_code": "price_not_reached"}
    ]
    assert activity["why_not_bought"]["executor_refusals"] == []
    assert activity["sources"]["level_plan_executor_refusals"] == {
        "available": False,
        "reason": "not_persisted",
    }
    assert activity["next_review_date"] == "2026-12-10"
    assert activity["signals"][0]["source"] == "mock_strategy_orders"
    assert activity["signals"][0]["activity_at"] == "2026-12-25"
    mock_sql = next(
        sql for sql in db.statements if "review.mock_strategy_orders" in sql
    )
    assert "AS activity_at" in mock_sql
    assert "ORDER BY COALESCE(" in mock_sql
    assert "NULLIF(meta->>'recorded_at', '')::timestamptz" in mock_sql
    watch_sql = next(sql for sql in db.statements if "p.state = 'watch'" in sql)
    thesis_sql = next(
        sql for sql in db.statements if "SELECT MIN(latest.next_review_date)" in sql
    )
    assert "FROM review.long_horizon_theses t" in thesis_sql
    assert "DISTINCT ON (t.account_ref, t.market, t.symbol)" in thesis_sql
    assert "t.created_at DESC, t.id DESC" in thesis_sql
    assert "public.level_plan_batches" not in thesis_sql
    assert "params ->> 'account' IS DISTINCT FROM 'kis_mock'" in watch_sql
    assert db.parameters[db.statements.index(thesis_sql)] == {"markets": ["us"]}
    assert all(
        statement.lstrip().upper().startswith(("SELECT", "WITH"))
        for statement in db.statements
    )
    assert db.savepoints == len(db.statements)


@pytest.mark.asyncio
async def test_unreadable_optional_source_is_reported_and_other_sources_survive():
    db = _ReadDb(missing={"review.kiwoom_mock_signal_ledger"})
    activity = await strategy_activity(
        db,
        strategy_id="level_plan.v1",
        stage="backtest_passed",
        markets=["us"],
        history=[],
    )

    assert activity["sources"]["kiwoom_mock_signal_ledger"] == {
        "available": False,
        "reason": "RuntimeError",
    }
    assert activity["sources"]["kis_mock_signal_ledger"] == {"available": True}
    assert activity["signals"]


def test_market_vocabulary_migration_adds_us_and_guards_downgrade():
    revision = "20261203_hk8236_activity"
    migration = ScriptDirectory(str(ROOT / "alembic")).get_revision(revision).module
    assert len(migration.revision) <= 32
    upgrade = offline_sql(migration)
    for constraint in (
        "operator_watchlist_history_market_check",
        "strategy_stage_events_markets_check",
        "strategy_approvals_market_check",
    ):
        assert constraint in upgrade
    assert "'us'" in upgrade
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(migration, "upgrade", migration.downgrade)
        downgrade = offline_sql(migration)
    assert "WHERE market = 'us'" in downgrade
    assert "'us' = ANY(markets)" in downgrade
    assert "restrict_violation" in downgrade


@pytest.mark.asyncio
async def test_us_day_activity_queries_only_its_market_and_pilot_fills_follow_claims():
    db = _ReadDb(omit_mock_orders=True)
    activity = await strategy_activity(
        db,
        strategy_id="level_plan.v1",
        stage="live",
        markets=["us_day"],
        history=[],
    )

    market_params = [
        params["markets"] for params in db.parameters if "markets" in params
    ]
    assert market_params and all(value == ["us_day"] for value in market_params)
    assert activity["signals"]
    assert activity["fills"]
    live_fills = [
        row
        for row in activity["fills"]
        if row["source"]
        in {
            "kis_live_p2_nxt_events",
            "kis_us_daymarket_pilot_events",
        }
    ]
    assert {row["signal_id"] for row in live_fills} == {"buy-1", "sell-1"}
    assert {row["kind"] for row in live_fills} == {"filled"}
    live_sql = [
        sql
        for sql in db.statements
        if "kis_live_p2_nxt_events" in sql or "kis_us_daymarket_pilot_events" in sql
    ]
    assert len(live_sql) == 2
    assert all("plan_entries" in sql and "tracked_signals" in sql for sql in live_sql)
    assert all("entry_signal_id" in sql for sql in live_sql)


@pytest.mark.asyncio
async def test_regular_us_activity_does_not_include_us_day_plans():
    db = _ReadDb()
    await strategy_activity(
        db,
        strategy_id="level_plan.v1",
        stage="research",
        markets=["us"],
        history=[],
    )

    market_params = [
        params["markets"] for params in db.parameters if "markets" in params
    ]
    assert market_params and all(value == ["us"] for value in market_params)
