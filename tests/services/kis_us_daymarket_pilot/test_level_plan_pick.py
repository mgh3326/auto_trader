"""P6 run-once with --level-plan-id: refusals, dry run, tagged buy claim (hk 8213)."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.services.kis_us_daymarket_pilot import runner
from app.services.kis_us_daymarket_pilot.limits import GATE
from app.services.kis_us_daymarket_pilot.session import KST
from app.services.pilot_safety.level_plan_pick import LevelPlanRefused

from .fakes import (
    WINDOW,
    Clock,
    FakeBroker,
    filled_state,
    memory_journal,
    open_state,
)

START = datetime(2026, 11, 30, 11, 0, tzinfo=KST)
PLAN_ID = 901
TAG_KEYS = {
    "level_plan_requested_id",
    "level_plan_id",
    "level_plan_version",
    "level_plan_batch_id",
    "level_plan_scoring_run_id",
}


def _row(**overrides):
    row = {
        "id": PLAN_ID,
        "market": "us_day",
        "symbol": "NVDA",
        "plan_version": 4,
        "state": "active",
        "side": "buy",
        "mock_only": False,
        "account_type": "live",
        "valid_until": START + timedelta(hours=5),
        "batch_id": 17,
        "scoring_run_id": "22222222-2222-4222-8222-222222222222",
        "observed_at": START,
    }
    row.update(overrides)
    return row


def _loader(row):
    async def load(plan_id):
        assert plan_id == PLAN_ID
        return row

    return load


async def _must_not_load_window(now):
    raise AssertionError("a refused plan id must not reach the window (network)")


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.setenv(GATE, "true")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (None, "plan_not_found"),
        (_row(market="kr_nxt"), "plan_market_mismatch"),
        (_row(symbol="ZZZZ"), "symbol_outside_pilot_set"),
        (_row(state="watch"), "plan_not_active"),
        (_row(side="reduce"), "plan_not_buy"),
        (_row(mock_only=True, account_type="mock"), "plan_not_live"),
        (_row(valid_until=START - timedelta(minutes=1)), "plan_expired"),
    ],
)
async def test_a_refused_plan_id_sends_nothing_and_reads_no_window(
    gate_on, row, reason
):
    journal, storage = memory_journal()
    broker = FakeBroker()
    clock = Clock(START)
    broker.clock = clock
    with pytest.raises(LevelPlanRefused) as caught:
        await runner.run_once(
            journal,
            level_plan_id=PLAN_ID,
            confirm=True,
            broker=broker,
            clock=clock,
            sleep=clock.sleep,
            window_loader=_must_not_load_window,
            plan_loader=_loader(row),
        )
    assert caught.value.reason == reason
    assert broker.sent == [] and broker.cancels == []
    assert storage.rows == [] and storage.entry_blocks == []


@pytest.mark.asyncio
async def test_a_refused_plan_id_is_refused_even_in_dry_run(monkeypatch):
    monkeypatch.delenv(GATE, raising=False)
    journal, storage = memory_journal()
    with pytest.raises(LevelPlanRefused) as caught:
        await runner.run_once(
            journal,
            level_plan_id=PLAN_ID,
            broker=FakeBroker(),
            clock=Clock(START),
            window_loader=_must_not_load_window,
            plan_loader=_loader(_row(state="watch")),
        )
    assert caught.value.reason == "plan_not_active"
    assert storage.rows == []


@pytest.mark.asyncio
async def test_dry_run_with_a_valid_plan_names_the_symbol_and_its_provenance(
    monkeypatch,
):
    monkeypatch.delenv(GATE, raising=False)
    journal, storage = memory_journal()
    broker = FakeBroker()
    result = await runner.run_once(
        journal,
        level_plan_id=PLAN_ID,
        broker=broker,
        clock=Clock(START),
        window_loader=lambda now: _window(now),
        plan_loader=_loader(_row()),
    )
    assert result["mode"] == "dry_run"
    assert result["symbol"] == "NVDA"
    assert result["level_plan"] == {
        "level_plan_requested_id": PLAN_ID,
        "level_plan_id": PLAN_ID,
        "level_plan_version": 4,
        "level_plan_batch_id": 17,
        "level_plan_scoring_run_id": "22222222-2222-4222-8222-222222222222",
    }
    assert broker.sent == [] and storage.rows == []


async def _window(now):
    return WINDOW


@pytest.mark.asyncio
async def test_confirmed_round_tags_only_the_buy_claim(gate_on):
    journal, storage = memory_journal()
    clock = Clock(START)
    broker = FakeBroker(
        states={
            "0000000001": [open_state(), filled_state("181.15")],
            "0000000002": [filled_state("181.25", side="sell")],
        },
    )
    broker.clock = clock
    result = await runner.run_once(
        journal,
        level_plan_id=PLAN_ID,
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=clock.sleep,
        window_loader=lambda now: _window(now),
        plan_loader=_loader(_row()),
    )
    assert result["status"] == "round_complete"
    claims = {e.signal_id: e.payload for e in storage.rows if e.kind == "claim"}
    buy = next(p for sid, p in claims.items() if "-buy-" in sid)
    sell = next(p for sid, p in claims.items() if "-sell-" in sid)
    assert {k: buy[k] for k in TAG_KEYS} == {
        "level_plan_requested_id": PLAN_ID,
        "level_plan_id": PLAN_ID,
        "level_plan_version": 4,
        "level_plan_batch_id": 17,
        "level_plan_scoring_run_id": "22222222-2222-4222-8222-222222222222",
    }
    assert buy["symbol"] == "NVDA"
    assert Decimal(buy["price"]) == Decimal("181.15")
    assert not TAG_KEYS & set(sell)


@pytest.mark.asyncio
async def test_symbol_and_plan_id_are_mutually_exclusive(gate_on):
    journal, _ = memory_journal()
    with pytest.raises(ValueError):
        await runner.run_once(journal, symbol="NVDA", level_plan_id=PLAN_ID)
    with pytest.raises(ValueError):
        await runner.run_once(journal)
