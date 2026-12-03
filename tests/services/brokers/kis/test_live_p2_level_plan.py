"""P2 run-once with --level-plan-id: refusals, dry run, tagged buy claim (hk 8213)."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_runner as runner
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from app.services.pilot_safety.level_plan_pick import LevelPlanRefused
from tests.services.brokers.kis.test_live_p2_journal import FakeDatabase

_NOW = datetime(2026, 12, 1, 8, 1, 1, tzinfo=KST)
_PLAN_ID = 902
_BOOK = {
    "bid": "1499900",
    "ask": "1500000",
    "bid_size": "2",
    "ask_size": "1",
    "provider_time": "080101",
    "provider_date": "20261201",
}
_TAG = {
    "level_plan_requested_id": _PLAN_ID,
    "level_plan_id": _PLAN_ID,
    "level_plan_version": 2,
    "level_plan_batch_id": 31,
    "level_plan_scoring_run_id": "33333333-3333-4333-8333-333333333333",
}


def _row(**overrides):
    row = {
        "id": _PLAN_ID,
        "market": "kr_nxt",
        "symbol": "000270",
        "plan_version": 2,
        "state": "active",
        "side": "buy",
        "mock_only": False,
        "account_type": "live",
        "valid_until": _NOW + timedelta(hours=6),
        "batch_id": 31,
        "scoring_run_id": "33333333-3333-4333-8333-333333333333",
        "observed_at": _NOW,
    }
    row.update(overrides)
    return row


def _loader(row):
    async def load(plan_id):
        assert plan_id == _PLAN_ID
        return row

    return load


@pytest.fixture
def broker_spies(monkeypatch):
    """Every broker call the runner could make before a claim, recorded."""
    spies = {
        "active_session": AsyncMock(return_value="nxt_premarket"),
        "nxt_eligible": AsyncMock(return_value=True),
        "nxt_book": AsyncMock(return_value=_BOOK),
        "submit": AsyncMock(side_effect=AssertionError("no order may be sent")),
    }
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    for name, spy in spies.items():
        monkeypatch.setattr(runner.broker, name, spy)
    return spies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (None, "plan_not_found"),
        (_row(market="us_day"), "plan_market_mismatch"),
        (_row(symbol="999999"), "symbol_outside_pilot_set"),
        (_row(state="watch"), "plan_not_active"),
        (_row(side="sell"), "plan_not_buy"),
        (_row(valid_until=_NOW - timedelta(seconds=1)), "plan_expired"),
    ],
)
async def test_a_refused_plan_id_touches_no_broker_or_journal(
    monkeypatch, broker_spies, row, reason
):
    monkeypatch.setenv(GATE, "true")
    mark = AsyncMock()
    monkeypatch.setattr(runner.kis_p2_active, "mark_pilot_active", mark)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    with pytest.raises(LevelPlanRefused) as caught:
        await runner.run_once(
            journal,
            session="nxt_pre",
            level_plan_id=_PLAN_ID,
            confirm=True,
            clock=lambda: _NOW,
            plan_loader=_loader(row),
        )
    assert caught.value.reason == reason
    mark.assert_not_awaited()
    for spy in broker_spies.values():
        spy.assert_not_awaited()
    state = await journal.snapshot(_NOW)
    assert state.events == ()


@pytest.mark.asyncio
async def test_a_refused_plan_id_is_refused_in_dry_run_too(broker_spies):
    with pytest.raises(LevelPlanRefused) as caught:
        await runner.run_once(
            PilotJournal(),
            session="nxt_pre",
            level_plan_id=_PLAN_ID,
            clock=lambda: _NOW,
            plan_loader=_loader(_row(state="watch")),
        )
    assert caught.value.reason == "plan_not_active"


@pytest.mark.asyncio
async def test_dry_run_with_a_valid_plan_names_its_symbol_and_provenance(broker_spies):
    result = await runner.run_once(
        PilotJournal(),
        session="nxt_pre",
        level_plan_id=_PLAN_ID,
        clock=lambda: _NOW,
        plan_loader=_loader(_row()),
    )
    assert result["mode"] == "dry_run"
    assert result["symbol"] == "000270"
    assert result["level_plan"] == _TAG
    for spy in broker_spies.values():
        spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_buy_claim_carries_the_plan_tag_and_the_plan_symbol(
    monkeypatch, broker_spies
):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(runner.broker, "nxt_book", AsyncMock(return_value=_BOOK))
    monkeypatch.setattr(
        runner.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        runner.broker, "recorded_fill_details", AsyncMock(return_value={})
    )
    rows = []

    async def fake_submit(**kwargs):
        await kwargs["before_send"]()
        odno = f"{len(rows) + 1:010}"
        price = str(kwargs["price"])
        rows.append(
            {
                "ord_dt": "20261201",
                "ord_tmd": "080101",
                "odno": odno,
                "ord_gno_brno": "99999",
                "pdno": kwargs["symbol"],
                "sll_buy_dvsn_cd": "02" if kwargs["side"] == "buy" else "01",
                "ord_dvsn_cd": "00",
                "ord_qty": "1",
                "ord_unpr": price,
                "excg_id_dvsn_cd": "NXT",
                "tot_ccld_qty": "1",
                "rmn_qty": "0",
                "avg_prvs": price,
                "tot_ccld_amt": price,
            }
        )
        return {
            "order_id": odno,
            "krx_fwdg_ord_orgno": "99999",
            "broker_status": "accepted",
            "confirmed_accepted": True,
        }

    monkeypatch.setattr(runner.broker, "submit", fake_submit)
    monkeypatch.setattr(runner.broker, "daily_orders", AsyncMock(return_value=rows))
    journal = PilotJournal(session_factory=FakeDatabase().session)
    result = await runner.run_once(
        journal,
        session="nxt_pre",
        level_plan_id=_PLAN_ID,
        confirm=True,
        clock=lambda: _NOW,
        plan_loader=_loader(_row()),
    )
    assert result["status"] == "filled"
    state = await journal.snapshot(_NOW)
    claims = [e for e in state.events if e.kind == "claim"]
    buy = next(e.payload for e in claims if "-buy" in e.signal_id)
    sell = next(e.payload for e in claims if "-sell" in e.signal_id)
    assert {k: buy[k] for k in _TAG} == _TAG
    assert buy["symbol"] == "000270"
    assert buy["price"] == 1_500_000
    assert not set(_TAG) & set(sell)
    assert sell["symbol"] == "000270"


@pytest.mark.asyncio
async def test_symbol_and_plan_id_are_mutually_exclusive(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    with pytest.raises(ValueError):
        await runner.run_once(
            PilotJournal(), session="nxt_pre", symbol="000270", level_plan_id=_PLAN_ID
        )
    with pytest.raises(ValueError):
        await runner.run_once(PilotJournal(), session="nxt_pre")
