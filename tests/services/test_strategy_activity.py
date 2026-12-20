from contextlib import asynccontextmanager

import pytest
from alembic.script import ScriptDirectory

from app.services.strategy_activity import plan_scope, strategy_activity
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
        if "level_plan_batches" in sql and "p.state = 'active'" in sql:
            return _Result(
                [
                    {
                        "plan_id": 31,
                        "market": "kr",
                        "symbol": "005930",
                        "side": "buy",
                        "price_lower": "70000",
                        "quantity": "3",
                        "market_rank": 1,
                    }
                ]
                + [
                    {"plan_id": 100 + n, "market": "kr_nxt", "market_rank": n}
                    for n in range(1, 22)
                ]
            )
        if "review.execution_intents" in sql:
            return _Result(
                [
                    {
                        "intent_id": "i-1",
                        "account": "kis_mock",
                        "symbol": "005930",
                        "state": "accepted",
                        "created_at": "2026-12-04",
                    },
                    {
                        "intent_id": "i-2",
                        "account": "toss_live",
                        "symbol": "AAPL",
                        "state": None,
                        "created_at": "2026-12-03",
                    },
                ]
            )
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
    p2_sql = next(sql for sql in live_sql if "review.kis_live_p2_nxt_events" in sql)
    assert (
        "e.payload->>'notice_delivered' IS DISTINCT FROM 'true'"
        in p2_sql.split("LIMIT 100")[0]
    )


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


@pytest.mark.asyncio
async def test_planned_orders_read_the_strategy_rule_version_in_the_live_batch():
    db = _ReadDb()
    activity = await strategy_activity(
        db,
        strategy_id="level_plan.v2",
        stage="mock_running",
        markets=["kr"],
        history=[],
    )

    # A market cut at the per-market bound is named, and no market starves
    # another: kr keeps its row although kr_nxt has more than the bound.
    assert activity["sources"]["planned_orders"] == {
        "available": True,
        "truncated_markets": ["kr_nxt"],
    }
    assert activity["planned_orders"][0] == {
        "plan_id": 31,
        "market": "kr",
        "symbol": "005930",
        "side": "buy",
        "price_lower": "70000",
        "quantity": "3",
    }
    assert [row["plan_id"] for row in activity["planned_orders"][1:]] == list(
        range(101, 121)
    )
    planned_sql = next(sql for sql in db.statements if "p.state = 'active'" in sql)
    assert "p.rule_version = ANY(CAST(:rule_versions AS text[]))" in planned_sql
    assert "PARTITION BY p.market" in planned_sql
    assert "params ->> 'account' IS DISTINCT FROM 'kis_mock'" in planned_sql
    assert db.parameters[db.statements.index(planned_sql)] == {
        "markets": ["kr", "kr_nxt"],
        "rule_versions": ["v2"],
        "per_market_probe": 21,
    }


@pytest.mark.asyncio
async def test_planned_orders_are_not_read_for_a_strategy_without_level_plans():
    db = _ReadDb()
    activity = await strategy_activity(
        db,
        strategy_id="trend-breakout",
        stage="research",
        markets=["kr"],
        history=[],
    )

    assert activity["planned_orders"] == []
    assert activity["sources"]["planned_orders"] == {"available": True}
    assert not any("p.state = 'active'" in sql for sql in db.statements)


@pytest.mark.asyncio
async def test_execution_children_carry_price_unit_and_shadow_decisions_report_gap():
    db = _ReadDb()
    activity = await strategy_activity(
        db,
        strategy_id="level_plan.v1",
        stage="live",
        markets=["kr"],
        history=[],
    )

    assert activity["sources"]["execution_children"] == {"available": True}
    assert [row["price_unit"] for row in activity["execution_children"]] == [
        "krw",
        "usd_cents",
    ]
    e1_sql = next(sql for sql in db.statements if "review.execution_intents" in sql)
    assert "WHERE i.strategy = ANY(CAST(:strategies AS text[]))" in e1_sql
    assert db.parameters[db.statements.index(e1_sql)] == {
        "strategies": ["level_plan.v1"]
    }
    assert "LEFT JOIN review.execution_child_requests c" in e1_sql
    # Upbit v2 intents and children keep quantities in the decimal columns.
    assert "COALESCE(i.max_quantity_decimal, i.max_quantity)" in e1_sql
    assert "COALESCE(c.quantity_decimal, c.quantity)" in e1_sql
    assert "LIMIT 20" in e1_sql
    assert activity["stratrun_shadow_decisions"] == []
    assert activity["sources"]["stratrun_shadow_decisions"] == {
        "available": False,
        "reason": "not_persisted",
    }


@pytest.mark.asyncio
async def test_unreadable_execution_journal_is_reported_not_empty():
    db = _ReadDb(missing={"review.execution_intents"})
    activity = await strategy_activity(
        db,
        strategy_id="level_plan.v1",
        stage="live",
        markets=["kr"],
        history=[],
    )

    assert activity["execution_children"] == []
    assert activity["sources"]["execution_children"] == {
        "available": False,
        "reason": "RuntimeError",
    }


@pytest.mark.parametrize(
    ("strategy_id", "rule_versions", "e1_strategies"),
    [
        # The registry fixture names the level plan rules as a whole; plans and
        # intents carry level_plan.<rule_version> (runbook strategy-registry.md).
        (
            "level-plan-v1",
            ["level-plan-v1", "level-plan-v2-rule-1"],
            ["level_plan.level-plan-v1", "level_plan.level-plan-v2-rule-1"],
        ),
        (
            "level_plan.level-plan-v2-rule-1",
            ["level-plan-v2-rule-1"],
            ["level_plan.level-plan-v2-rule-1"],
        ),
        # Paired mock arms trade the same plans under their own id (hk 8225).
        (
            "level_plan.v1.full_score",
            ["level-plan-v1", "level-plan-v2-rule-1"],
            ["level_plan.v1.full_score"],
        ),
        (
            "level_plan.v1.price_only",
            ["level-plan-v1", "level-plan-v2-rule-1"],
            ["level_plan.v1.price_only"],
        ),
        ("trend-breakout", [], ["trend-breakout"]),
    ],
)
def test_plan_scope_maps_registry_ids_to_plan_rule_versions(
    strategy_id, rule_versions, e1_strategies
):
    assert plan_scope(strategy_id) == (rule_versions, e1_strategies)


@pytest.mark.asyncio
async def test_registry_fixture_reads_the_v2_rule_plans_and_intents():
    db = _ReadDb()
    await strategy_activity(
        db,
        strategy_id="level-plan-v1",
        stage="backtest_passed",
        markets=["kr"],
        history=[],
    )
    planned_sql = next(sql for sql in db.statements if "p.state = 'active'" in sql)
    assert (
        "level-plan-v2-rule-1"
        in db.parameters[db.statements.index(planned_sql)]["rule_versions"]
    )
    e1_sql = next(sql for sql in db.statements if "review.execution_intents" in sql)
    assert (
        "level_plan.level-plan-v2-rule-1"
        in db.parameters[db.statements.index(e1_sql)]["strategies"]
    )
