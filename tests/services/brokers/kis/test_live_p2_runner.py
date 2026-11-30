from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_runner as runner
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from tests.services.brokers.kis.test_live_p2_journal import FakeDatabase

_NOW = datetime(2026, 12, 1, 8, 1, 1, tzinfo=KST)


@pytest.mark.asyncio
async def test_dry_run_does_not_read_the_database_or_broker():
    result = await runner.run_once(
        PilotJournal(), session="nxt_pre", symbol="005930", clock=lambda: _NOW
    )
    assert result["mode"] == "dry_run"
    assert result["quantity"] == 1
    assert result["krx_after_market"] == "unsupported_by_documented_api"


@pytest.mark.asyncio
async def test_confirmed_round_trip_journals_only_broker_evidenced_fills(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(
        runner.broker,
        "nxt_book",
        AsyncMock(
            return_value={
                "bid": "70000",
                "ask": "70100",
                "bid_size": "2",
                "ask_size": "1",
                "provider_time": "080101",
                "provider_date": "20261201",
            }
        ),
    )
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
    result = await runner.run_once(
        journal, session="nxt_pre", symbol="005930", confirm=True, clock=lambda: _NOW
    )
    assert result["status"] == "filled"
    state = await journal.snapshot(_NOW)
    assert state.orders_today == 2
    assert state.pending == ()
    filled = [event.payload for event in state.events if event.kind == "filled"]
    assert [event["side"] for event in filled] == ["buy", "sell"]
    assert all(event["fill_time"] == "[unverified]" for event in filled)
    assert all(event["cost_basis"] == "reserved_upper_bound" for event in filled)


@pytest.mark.asyncio
async def test_throttle_reject_keeps_the_claim_pending_for_recovery(monkeypatch):
    # hk 7436: a real unproven rejection (HTTP 200 EGW00201 reaching the
    # adapter as a tracker NOT_CREATED) sends exactly one POST and leaves
    # the claimed leg pending — no terminal rejected event.
    from datetime import timedelta

    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(
        runner.broker,
        "nxt_book",
        AsyncMock(
            return_value={
                "bid": "70000",
                "ask": "70100",
                "bid_size": "2",
                "ask_size": "1",
                "provider_time": "080101",
                "provider_date": "20261201",
            }
        ),
    )
    posts = 0

    async def fake_submit(**kwargs):
        nonlocal posts
        posts += 1
        await kwargs["before_send"]()
        raise RuntimeError("KIS P2 submit rejected or unresolved")

    monkeypatch.setattr(runner.broker, "submit", fake_submit)
    monkeypatch.setattr(runner.broker, "daily_orders", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        runner.broker, "notify_unresolved", AsyncMock(return_value=True)
    )
    now = _NOW

    async def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    result = await runner.run_once(
        journal,
        session="nxt_pre",
        symbol="005930",
        confirm=True,
        clock=lambda: now,
        sleep=sleep,
    )
    assert result["status"] == "unresolved"
    assert posts == 1
    state = await journal.snapshot(now)
    assert state.pending == ("p2-20261201-nxt_pre-005930-buy",)
    assert not any(event.kind == "rejected" for event in state.events)


@pytest.mark.asyncio
async def test_recovery_retries_before_cancel_cutoff_after_transient_lookup(
    monkeypatch,
):
    from datetime import timedelta

    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await journal.claim(
        "pending",
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "session": "nxt_pre",
            "account_ref": "a" * 64,
        },
    )
    now = _NOW.replace(minute=40)
    seen = []

    async def recover(*args, **kwargs):
        seen.append(now)
        return "unresolved" if len(seen) == 1 else "cancelled"

    async def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    monkeypatch.setattr(runner, "recover_leg", recover)
    await runner.run_once(
        journal,
        session="nxt_pre",
        symbol="005930",
        confirm=True,
        clock=lambda: now,
        sleep=sleep,
    )
    assert seen[1] - seen[0] == timedelta(seconds=10)


@pytest.mark.asyncio
async def test_blocked_marketable_buy_is_observation_only(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    symbol = runner.SYMBOLS[_NOW.date().toordinal() % 2]
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    book = {
        "bid": "70000",
        "ask": "70100",
        "bid_size": "2",
        "ask_size": "1",
        "provider_time": "080101",
        "provider_date": "20261201",
        "last_trade": "70000",
    }
    monkeypatch.setattr(runner.broker, "nxt_book", AsyncMock(return_value=book))
    monkeypatch.setattr(
        runner.broker,
        "submit",
        AsyncMock(
            return_value={
                "reason": "blocked_by_buy_ceiling",
                "ceiling_reference": "70050",
            }
        ),
    )
    result = await runner.run_once(
        journal, session="nxt_pre", symbol=symbol, confirm=True, clock=lambda: _NOW
    )
    assert result["status"] == "blocked_by_buy_ceiling"
    state = await journal.snapshot(_NOW)
    assert state.orders_today == 0 and not state.pending
    assert state.events[0].payload["book"] == book
    assert state.events[0].payload["last_trade"] == "70000"


@pytest.mark.asyncio
async def test_pending_claim_is_recovered_after_a_same_signal_ceiling_observation(
    monkeypatch,
):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    signal = "p2-20261201-nxt_pre-005930-buy"
    await journal.observe_buy_ceiling(
        signal, _NOW, {"reason": "blocked_by_buy_ceiling"}
    )
    await journal.claim(
        signal,
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "session": "nxt_pre",
            "account_ref": "a" * 64,
        },
    )
    await journal.append(
        signal, "ack", _NOW, {"order_no": "0000000001", "branch_no": "99999"}
    )
    history = AsyncMock(
        return_value=[
            {
                "pdno": "005930",
                "sll_buy_dvsn_cd": "02",
                "ord_dvsn_cd": "00",
                "ord_qty": "1",
                "ord_unpr": "70000",
                "excg_id_dvsn_cd": "NXT",
                "ord_dt": "20261201",
                "ord_tmd": "080101",
                "odno": "0000000001",
                "ord_gno_brno": "99999",
                "tot_ccld_qty": "0",
                "rmn_qty": "0",
                "cnc_cfrm_qty": "1",
            }
        ]
    )
    monkeypatch.setattr(runner.broker, "daily_orders", history)
    monkeypatch.setattr(
        runner.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    result = await runner.run_once(
        journal, session="nxt_pre", symbol="005930", confirm=True, clock=lambda: _NOW
    )
    assert result == {"status": "cancelled", "signal_id": signal}
    history.assert_awaited_once()
    assert not (await journal.snapshot(_NOW)).pending
