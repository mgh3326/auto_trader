"""The candidate section assembled from stored rows (fake database, hk 8468)."""

import json
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy.exc import OperationalError

from app.services.candidate_outcomes import readers, report
from app.services.level_plans.outcomes import Cohort
from scripts import level_plan_outcomes
from tests.services.candidate_outcomes import _fixtures as fx

NOW = fx.DAY + timedelta(hours=3)


class _Stream:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def yield_per(self, size):
        return self

    async def __aiter__(self):
        for row in self.rows:
            yield row

    async def close(self):
        pass


class FakeDb:
    def __init__(self, answers, *, ledger=(), broken=(), bars=()):
        self.answers = answers
        self.ledger = list(ledger)
        self.broken = broken
        self.bars = list(bars)

    @asynccontextmanager
    async def begin_nested(self):
        yield

    async def execute(self, statement, params=None):
        for known, rows in self.answers.items():
            if statement is known:
                rows = rows(params) if callable(rows) else rows
                return SimpleNamespace(
                    mappings=lambda rows=rows: SimpleNamespace(all=lambda: rows)
                )
        assert "execution_ledger" in str(statement), str(statement)[:120]
        if "execution_ledger" in self.broken:
            raise OperationalError("SELECT", {}, Exception("unreadable"))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.ledger))

    async def stream(self, statement, params):
        return _Stream(self.bars)


def plan_row(**changes):
    row = {
        "plan_id": 812,
        "batch_id": 41,
        "plan_version": 1,
        "symbol": "123456",
        "state": "active",
        "side": "buy",
        "account_type": "mock",
        "account": None,
        "reason_code": None,
        "mock_only": True,
        "valid_until": fx.VALID_UNTIL,
        "buy_limit_price": Decimal(10000),
        "sell_target_price": Decimal(11000),
        "stop_price": Decimal(9500),
        "quantity": Decimal(10),
        "rule_version": "level-plan-v2-rule-1",
        "rationale_codes": [],
        "scoring_row_kind": None,
        "scoring_run_id": str(fx.RUN_ID),
        "batch_observed_at": fx.DAY - timedelta(hours=1),
        "batch_cutoff_at": fx.CUTOFF,
    }
    row.update(changes)
    return row


def answers(board, plan, children=()):
    run = {
        "id": fx.RUN_ID,
        "session": "pre_regular",
        "cutoff_at": fx.CUTOFF,
        "payload": {board: [{"symbol": "123456", "rank": 1, "factors": {}}]},
    }
    return {
        readers._BATCH_RUNS: [{"run_id": str(fx.RUN_ID)}],
        readers._RUNS: [run],
        readers._PLANS: [plan],
        readers._PLAN_RUNS: [{"run_id": str(fx.RUN_ID)}],
        readers._SIBLINGS: [{"id": 812, "symbol": "123456", "plan_version": 1}],
        readers._MOCK_LEGS: [],
        readers._INTENT_CHILDREN: list(children),
        readers._KIS_MOCK_LEDGER: [fx.mock_ledger(lifecycle_state="fill")],
        readers._LIVE_STRATEGIES: [],
        readers._KR_FILL_BARS: [],
    }


async def section(db):
    return await report.candidate_section(
        db,
        "kr",
        Cohort([], set()),
        NOW,
        start_date=None,
        end_date=None,
        run_id=None,
        batch_id=None,
        limit=50,
        offset=0,
    )


@pytest.mark.asyncio
async def test_an_intent_order_is_filled_from_its_ledger_rows():
    db = FakeDb(answers("buy", plan_row(), [fx.child()]), ledger=[fx.execution(10)])
    found = await section(db)
    (item,) = found["candidates"]
    assert (item.outcome, item.evidence.ref) == (
        "filled",
        "execution_child_requests:7",
    )
    assert item.timestamps.filled_at == fx.FILLED
    assert item.timestamps.decided_at == fx.ISSUED
    assert item.timestamps.missing == {
        "market_event_at": "no_factor_observation_time",
        "first_received_at": "no_factor_observation_time",
    }
    assert {(h.horizon, h.reason) for h in item.horizons} == {
        ("15m", "missing_bars"),
        ("1h", "missing_bars"),
        ("close", "horizon_not_closed"),
    }
    assert all(h.return_pct is None for h in item.horizons)
    assert found["candidate_counts"] == {"filled": 1}
    assert set(found["candidate_sources"].values()) == {"ok"}


@pytest.mark.asyncio
async def test_an_unreadable_fill_ledger_leaves_the_outcome_undetermined():
    db = FakeDb(answers("buy", plan_row(), [fx.child()]), broken=("execution_ledger",))
    found = await section(db)
    (item,) = found["candidates"]
    assert (item.outcome, item.reason) == (None, "order_evidence_unavailable")
    assert item.not_run is None
    assert found["candidate_sources"]["execution_ledger"] == "unavailable"
    assert found["candidate_counts"] == {"undetermined": 1}


@pytest.mark.asyncio
async def test_a_reduce_plan_whose_target_was_touched_is_unfilled():
    reduce = plan_row(side="reduce", buy_limit_price=None, mock_only=False)
    start = fx.DAY
    stored = {
        "id": 812,
        "batch_id": 41,
        "window_start": start,
        "covered_until": None,
        "state": "active",
        "cutoff_at": start,
        "unreconciled_close": False,
        "valid_until": fx.VALID_UNTIL,
        "start": start,
        "received_at": start + timedelta(minutes=1),
        "low": Decimal(10900),
        "high": Decimal(11000),
        "close": Decimal(10950),
        "volume": Decimal(1),
    }
    db = FakeDb(answers("sell", reduce), bars=[AttributeRow(stored)])
    (item,) = (await section(db))["candidates"]
    assert (item.outcome, item.reason) == ("unfilled", "touched_without_order")
    assert item.touch_label == "touch, not a fill" and item.fill is None
    assert item.horizons == []
    assert item.not_run is not None


def mock_leg(**changes):
    row = {
        "id": 71,
        "strategy_id": "level_plan.level-plan-v2-rule-1",
        "venue": "kis_mock",
        "symbol": "123456",
        "side": "buy",
        "qty": Decimal(10),
        "status": "accepted",
        "opened_at": None,
        "entry_price": None,
        "broker_order_id": "0000012345",
        "meta": {
            "executor": "level_plan_mock",
            "leg": "entry",
            "plan_id": "812",
            "recorded_at": fx.SENT.isoformat(),
        },
    }
    row.update(changes)
    return row


@pytest.mark.asyncio
async def test_a_proven_ledger_fill_outranks_an_accepted_journal_leg():
    stored = answers("buy", plan_row())
    stored[readers._MOCK_LEGS] = [mock_leg()]
    (item,) = (await section(FakeDb(stored, ledger=[fx.execution(10)])))["candidates"]
    assert (item.outcome, item.evidence.ref) == ("filled", "mock_strategy_orders:71")
    assert (item.fill.quantity, item.fill.price) == (Decimal(10), Decimal(10050))
    assert item.timestamps.filled_at == fx.FILLED
    assert [h.horizon for h in item.horizons] == ["15m", "1h", "close"]


@pytest.mark.asyncio
async def test_an_order_time_is_kept_but_no_return_is_measured_from_it():
    ordered = fx.execution(10, filled_at=fx.SENT, filled_at_basis="broker_order_time")
    db = FakeDb(answers("buy", plan_row(), [fx.child()]), ledger=[ordered])
    (item,) = (await section(db))["candidates"]
    assert item.outcome == "filled"
    assert (item.timestamps.filled_at, item.timestamps.fill_time_basis) == (
        fx.SENT,
        "broker_order_time",
    )
    assert {(h.reason, h.return_pct) for h in item.horizons} == {
        ("fill_time_unknown", None)
    }


@pytest.mark.asyncio
async def test_a_dated_candidate_page_keeps_its_runs_when_a_batch_id_is_sent():
    stored = answers("buy", plan_row())
    (planned,) = stored[readers._RUNS]
    unplanned = {**planned, "id": UUID("22222222-2222-4222-8222-222222222222")}
    stored[readers._RUNS] = lambda params: (
        [planned, unplanned] if params["dated"] else [planned]
    )
    day = fx.DAY.date()
    found = await report.candidate_section(
        FakeDb(stored),
        "kr",
        Cohort([], {41}),
        NOW,
        start_date=day,
        end_date=day,
        run_id=None,
        batch_id=41,
        limit=1,
        offset=1,
    )
    assert found["candidate_total"] == 2
    assert [c.scoring_run_id for c in found["candidates"]] == [unplanned["id"]]


class AttributeRow(dict):
    __getattr__ = dict.__getitem__


class SnapshotDb(FakeDb):
    """Adds what the report's own read-only snapshot and cohort read use."""

    def in_transaction(self):
        return False

    @asynccontextmanager
    async def begin(self):
        yield

    async def execute(self, statement, params=None):
        sql = str(statement)
        if sql.startswith(("SET TRANSACTION", "SELECT set_config")):
            return None
        return await super().execute(statement, params)

    async def scalars(self, statement, params=None):
        return SimpleNamespace(all=lambda: [])


@pytest.mark.parametrize("compare", [False, True])
def test_the_cli_prints_every_candidate(monkeypatch, capsys, compare):
    db = SnapshotDb(answers("buy", plan_row(), [fx.child()]), ledger=[fx.execution(10)])

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr("app.core.db.AsyncSessionLocal", session)
    monkeypatch.setattr(
        sys,
        "argv",
        ["level_plan_outcomes", "--market", "kr", "--evaluated-at", NOW.isoformat()]
        + (["--compare-target-first"] if compare else []),
    )
    level_plan_outcomes.main()
    printed = json.loads(capsys.readouterr().out)
    assert printed["rows"] == [] and printed["candidate_total"] == 1
    if compare:
        assert printed["target_first_comparison"] == []
    else:
        assert "target_first_comparison" not in printed
    (item,) = printed["candidates"]
    assert item["outcome"] == "filled"
    assert item["fill"]["price"] == "10050"
