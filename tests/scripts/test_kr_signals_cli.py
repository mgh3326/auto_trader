"""CLI behaviour of ``scripts.kr_signals`` (hk 8600), with the database faked."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

import pytest

from app.services.kr_signals import rules
from app.services.kr_signals.definitions import DEFINITIONS_V1
from app.services.kr_signals.pipeline import RunPlan, SignalsRefused
from scripts import kr_signals

pytestmark = pytest.mark.unit

DAY = date(2026, 12, 7)
COMPUTED = datetime(2026, 12, 8, 7, 30, tzinfo=UTC)


class _Session:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _plan(backfilled: bool = False) -> RunPlan:
    event = rules.Event("000100", "high52", "near", {"pct": "-0.01"})
    result = rules.SessionResult(
        session_date=DAY,
        events=(event,),
        counts={"universe": 1},
        undeterminable={"high52": {}, "vol": {}, "rs": {}},
        input_basis_at=COMPUTED,
        last_good_receipt_at=COMPUTED,
    )
    return RunPlan(
        session_date=DAY,
        sessions=(DAY,),
        result=result,
        counts={"universe": 1, "inputs": {"session_coverage": "1.0000"}},
        backfilled=backfilled,
        definitions=dict(DEFINITIONS_V1),
    )


@pytest.fixture
def fakes(monkeypatch):
    session = _Session()
    calls: list[str] = []

    @asynccontextmanager
    async def _factory():
        yield session

    import app.core.db as db

    monkeypatch.setattr(db, "AsyncSessionLocal", _factory)
    monkeypatch.setattr(kr_signals, "today_kst", lambda: date(2026, 12, 9))

    async def plan_session(sess, day, *, run_day=None):
        calls.append("plan")
        return _plan(backfilled=day != date(2026, 12, 8))

    async def ensure_definitions(sess, defs, *, market="kr"):
        calls.append("definitions")

    async def insert_run(sess, **kwargs):
        calls.append("run")
        assert kwargs["backfilled"] is True
        return 7, COMPUTED

    async def insert_events(sess, **kwargs):
        calls.append("events")
        assert kwargs["first_captured_at"] == COMPUTED
        return 1

    monkeypatch.setattr(kr_signals, "plan_session", plan_session)
    monkeypatch.setattr(kr_signals, "ensure_definitions", ensure_definitions)
    monkeypatch.setattr(kr_signals, "insert_run", insert_run)
    monkeypatch.setattr(kr_signals, "insert_events", insert_events)
    return session, calls


def test_the_default_is_a_dry_run_that_writes_nothing(fakes, capsys) -> None:
    session, calls = fakes
    assert kr_signals.main(["--date", "2026-12-07"]) == 0
    assert calls == ["plan"]
    assert session.commits == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "dry_run"
    assert out["backfilled"] is True
    assert out["planned_events"] == {"high52.near": 1}
    assert out["definition_versions"] == {"high52": "v1", "rs": "v1", "vol": "v1"}


def test_commit_writes_definitions_then_the_run_then_its_events(fakes, capsys) -> None:
    session, calls = fakes
    assert kr_signals.main(["--date", "2026-12-07", "--commit"]) == 0
    assert calls == ["plan", "definitions", "run", "events"]
    assert session.commits == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "committed"
    assert out["run_id"] == 7
    assert out["events_inserted"] == 1
    assert out["events_already_captured"] == 0


def test_a_refused_session_writes_nothing_and_exits_two(
    fakes, monkeypatch, capsys
) -> None:
    session, calls = fakes

    async def refuse(sess, day, *, run_day=None):
        raise SignalsRefused("collection_incomplete")

    monkeypatch.setattr(kr_signals, "plan_session", refuse)
    assert kr_signals.main(["--date", "2026-12-07", "--commit"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "status": "refused",
        "reason": "collection_incomplete",
        "session_date": "2026-12-07",
    }
    assert session.commits == 0
    assert calls == []


def test_a_definition_drift_is_refused_and_rolled_back(
    fakes, monkeypatch, capsys
) -> None:
    session, calls = fakes
    from app.services.kr_signals.store import DefinitionDrift

    async def drift(sess, defs, *, market="kr"):
        raise DefinitionDrift("high52 v1: stored hash differs")

    monkeypatch.setattr(kr_signals, "ensure_definitions", drift)
    assert kr_signals.main(["--date", "2026-12-07", "--commit"]) == 2
    assert session.commits == 0
    assert session.rollbacks == 1
    assert "definition_drift" in capsys.readouterr().out


def test_commit_and_dry_run_cannot_be_combined() -> None:
    with pytest.raises(SystemExit):
        kr_signals.main(["--commit", "--dry-run"])


def test_coin_commit_targets_coin_store(fakes, monkeypatch, capsys) -> None:
    from dataclasses import replace

    from app.services.kr_signals import coin

    session, calls = fakes
    plan = _plan(backfilled=True)
    plan = replace(
        plan,
        definitions=coin.DEFINITIONS,
        result=replace(
            plan.result,
            events=(rules.Event("KRW-BTC", "high52", "near", {"pct": "-0.01"}),),
        ),
    )

    async def plan_coin(sess, day, *, today):
        assert (sess, day) == (session, DAY)
        calls.append("coin_plan")
        return plan

    async def ensure(sess, definitions, *, market):
        assert market == "coin"
        assert definitions == coin.DEFINITIONS
        calls.append("coin_definitions")

    async def write_run(sess, *, market, universe_basis, **kwargs):
        assert market == "coin"
        assert universe_basis == coin.UNIVERSE_BASIS
        calls.append("coin_run")
        return 7, COMPUTED

    async def write_events(sess, *, market, events, **kwargs):
        assert market == "coin"
        assert [event.symbol for event in events] == ["KRW-BTC"]
        calls.append("coin_events")
        return 1

    monkeypatch.setattr(coin, "plan_session", plan_coin)
    monkeypatch.setattr(kr_signals, "ensure_definitions", ensure)
    monkeypatch.setattr(kr_signals, "insert_run", write_run)
    monkeypatch.setattr(kr_signals, "insert_events", write_events)
    assert (
        kr_signals.main(["--market", "coin", "--date", DAY.isoformat(), "--commit"])
        == 0
    )
    assert session.commits == 1
    assert calls == ["coin_plan", "coin_definitions", "coin_run", "coin_events"]
    assert json.loads(capsys.readouterr().out)["status"] == "committed"
