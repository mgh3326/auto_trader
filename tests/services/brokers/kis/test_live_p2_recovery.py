from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.services import kis_live_p2_recovery as recovery
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from tests.services.brokers.kis.test_live_p2_journal import FakeDatabase

_CLAIMED = datetime(2026, 12, 1, 8, 1, tzinfo=KST)
_IDENTITY = {"order_no": "0000000001", "branch_no": "99999"}
_OPEN = {
    "ord_dt": "20261201",
    "ord_tmd": "080100",
    "ord_gno_brno": "99999",
    "odno": "0000000001",
    "pdno": "005930",
    "sll_buy_dvsn_cd": "02",
    "ord_dvsn_cd": "00",
    "ord_qty": "14",
    "ord_unpr": "70000",
    "excg_id_dvsn_cd": "NXT",
    "tot_ccld_qty": "0",
    "rmn_qty": "14",
    "cncl_yn": "N",
}


@pytest_asyncio.fixture
async def journal():
    result = PilotJournal(session_factory=FakeDatabase().session)
    await result.claim(
        "claim",
        _CLAIMED,
        {
            "account_ref": "a" * 64,
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
        },
    )
    return result


@pytest.mark.asyncio
async def test_ambiguous_recovery_after_close_halts_and_notifies(journal, monkeypatch):
    now = _CLAIMED.replace(hour=9)
    read = AsyncMock(return_value=[_OPEN, _OPEN | {"odno": "0000000002"}])
    notify = AsyncMock(return_value=True)
    cancel = AsyncMock()
    monkeypatch.setattr(recovery.broker, "daily_orders", read)
    monkeypatch.setattr(
        recovery.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)
    monkeypatch.setattr(recovery.broker, "cancel", cancel)

    events = list((await journal.snapshot(now)).events)
    assert await recovery.recover_leg(
        journal, events, lambda: now, confirm=True, account_ref="a" * 64
    ) == ("unresolved")
    assert (await journal.snapshot(now)).unresolved == ("claim",)
    notify.assert_awaited_once_with("claim", _CLAIMED, now)
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_cancel_stays_pending_until_terminal_readback(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    read = AsyncMock(
        side_effect=[
            [_OPEN],
            [_OPEN | {"rmn_qty": "0", "cnc_cfrm_qty": "14", "cncl_yn": "Y"}],
        ]
    )

    async def fake_cancel(**kwargs):
        await kwargs["before_send"]()
        assert kwargs["identity"].order_no == _IDENTITY["order_no"]
        return {"odno": "0000000002", "ord_tmd": "084000"}

    monkeypatch.setattr(recovery.broker, "daily_orders", read)
    monkeypatch.setattr(
        recovery.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(recovery.broker, "cancel", fake_cancel)

    events = list((await journal.snapshot(now)).events)
    assert await recovery.recover_leg(
        journal, events, lambda: now, confirm=True, account_ref="a" * 64
    ) == ("cancel_sent_pending_readback")
    assert (await journal.snapshot(now)).pending == ("claim",)
    events = list((await journal.snapshot(now)).events)
    assert await recovery.recover_leg(
        journal, events, lambda: now, confirm=True, account_ref="a" * 64
    ) == ("cancelled")
    assert (await journal.snapshot(now)).pending == ()


@pytest.mark.asyncio
async def test_unique_broker_order_without_independent_ownership_is_never_cancelled(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    monkeypatch.setattr(
        recovery.broker, "daily_orders", AsyncMock(return_value=[_OPEN])
    )
    monkeypatch.setattr(
        recovery.broker, "owns_pilot_order", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        recovery.broker, "notify_unresolved", AsyncMock(return_value=True)
    )
    cancel = AsyncMock()
    monkeypatch.setattr(recovery.broker, "cancel", cancel)

    events = list((await journal.snapshot(now)).events)
    result = await recovery.recover_leg(
        journal, events, lambda: now, confirm=True, account_ref="a" * 64
    )
    assert result == "unresolved"
    assert [
        event.kind
        for event in (await journal.snapshot(now)).events
        if event.payload.get("notice_delivered") is not True
    ] == ["claim", "unresolved"]
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_terminal_broker_evidence_survives_legacy_ledger_conflict(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    cancelled = _OPEN | {"rmn_qty": "0", "cnc_cfrm_qty": "14", "cncl_yn": "Y"}
    monkeypatch.setattr(
        recovery.broker, "daily_orders", AsyncMock(return_value=[cancelled])
    )
    monkeypatch.setattr(
        recovery.broker, "ensure_order_ledger", AsyncMock(return_value=False)
    )

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "cancelled"
    )
    state = await journal.snapshot(now)
    assert not state.pending
    assert state.events[-1].payload["legacy_ledger_bound"] is False


@pytest.mark.asyncio
async def test_multi_share_fill_is_journaled_with_its_claimed_quantity(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    filled = _OPEN | {
        "tot_ccld_qty": "14",
        "rmn_qty": "0",
        "avg_prvs": "70000",
        "tot_ccld_amt": "980000",
    }
    monkeypatch.setattr(
        recovery.broker, "daily_orders", AsyncMock(return_value=[filled])
    )
    monkeypatch.setattr(
        recovery.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    details = AsyncMock(return_value={})
    monkeypatch.setattr(recovery.broker, "recorded_fill_details", details)

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "filled"
    )
    assert details.await_args.kwargs["quantity"] == 14
    fill = (await journal.snapshot(now)).events[-1]
    assert fill.kind == "filled"
    assert fill.payload["quantity"] == 14
    assert fill.payload["fill_price"] == 70_000
    # 70,000 x 14 reserved cost: ceil(980,000 x 0.00015) + 14 ticks of 100.
    assert fill.payload["reserved_cost"] == str(147 + 14 * 100)


@pytest.mark.asyncio
async def test_one_share_fill_row_does_not_confirm_a_fourteen_share_claim(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    one_share = _OPEN | {"ord_qty": "1", "tot_ccld_qty": "1", "rmn_qty": "0"}
    monkeypatch.setattr(
        recovery.broker, "daily_orders", AsyncMock(return_value=[one_share])
    )
    monkeypatch.setattr(
        recovery.broker, "notify_unresolved", AsyncMock(return_value=True)
    )

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "unresolved"
    )
    assert (await journal.snapshot(now)).unresolved == ("claim",)


@pytest.mark.asyncio
async def test_partial_fill_stays_unresolved_with_one_alert_record_and_no_order(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    partial = _OPEN | {
        "tot_ccld_qty": "3",
        "rmn_qty": "0",
        "avg_prvs": "70000",
        "tot_ccld_amt": "210000",
    }
    monkeypatch.setattr(
        recovery.broker, "daily_orders", AsyncMock(return_value=[partial])
    )
    ledger = AsyncMock(return_value=True)
    cancel = AsyncMock()
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(recovery.broker, "ensure_order_ledger", ledger)
    monkeypatch.setattr(recovery.broker, "cancel", cancel)
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    events = list((await journal.snapshot(now)).events)
    status = await recovery.recover_leg(
        journal, events, lambda: now, confirm=True, account_ref="a" * 64
    )
    assert status.startswith("unresolved")
    state = await journal.snapshot(now)
    assert state.unresolved == ("claim",)
    observations = [
        event
        for event in state.events
        if event.payload.get("notice_delivered") is not True
    ]
    assert [event.kind for event in observations] == ["claim", "ack", "unresolved"]
    assert observations[-1].payload == {
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 14,
        "notice_delivered": False,
    }
    ledger.assert_not_awaited()
    cancel.assert_not_awaited()

    notify.assert_awaited_once()
    events = list(state.events)
    again = await recovery.recover_leg(
        journal, events, lambda: now, confirm=True, account_ref="a" * 64
    )
    assert again.startswith("unresolved")
    state = await journal.snapshot(now)
    assert state.events == tuple(events)
    cancel.assert_not_awaited()
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_fill_after_an_earlier_unresolved_reason_is_persisted(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    partial = _OPEN | {
        "tot_ccld_qty": "3",
        "rmn_qty": "0",
        "avg_prvs": "70000",
        "tot_ccld_amt": "210000",
    }
    history = AsyncMock(side_effect=[RuntimeError("history"), [partial]])
    notify = AsyncMock(return_value=True)
    cancel = AsyncMock()
    monkeypatch.setattr(recovery.broker, "daily_orders", history)
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)
    monkeypatch.setattr(recovery.broker, "cancel", cancel)
    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "unresolved"
    )
    state = await journal.snapshot(now)
    assert [
        event.payload
        for event in state.events
        if event.kind == "unresolved"
        and event.payload.get("notice_delivered") is not True
    ] == [{"reason": "complete_daily_history_unavailable", "notice_delivered": False}]
    status = await recovery.recover_leg(
        journal, list(state.events), lambda: now, confirm=True, account_ref="a" * 64
    )
    assert status.startswith("unresolved")
    state = await journal.snapshot(now)
    observations = [
        event
        for event in state.events
        if event.payload.get("notice_delivered") is not True
    ]
    assert observations[-1].payload == {
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 14,
        "notice_delivered": False,
    }
    assert notify.await_count == 2
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_returning_reason_is_journaled_without_another_alert(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    history = AsyncMock(
        side_effect=[
            RuntimeError("history"),
            [],
            [],
            RuntimeError("history"),
            RuntimeError("history"),
        ]
    )
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(recovery.broker, "daily_orders", history)
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    for _ in range(5):
        events = list((await journal.snapshot(now)).events)
        assert (
            await recovery.recover_leg(
                journal, events, lambda: now, confirm=True, account_ref="a" * 64
            )
            == "unresolved"
        )

    assert history.await_count == 5
    assert notify.await_count == 2
    assert [
        event.payload["reason"]
        for event in (await journal.snapshot(now)).events
        if event.kind == "unresolved"
        and event.payload.get("notice_delivered") is not True
    ] == [
        "complete_daily_history_unavailable",
        "inconsistent_broker_order_evidence",
        "complete_daily_history_unavailable",
    ]


@pytest.mark.asyncio
async def test_failed_notification_persists_without_retry(journal, monkeypatch):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    notify = AsyncMock(return_value=False)
    history = AsyncMock(return_value=[])
    monkeypatch.setattr(recovery.broker, "daily_orders", history)
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)
    events = list((await journal.snapshot(now)).events)

    async def readback():
        return await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )

    assert await readback() == "unresolved_notice_unconfirmed"
    assert (await journal.snapshot(now)).events[-1].payload["notice_delivered"] is False
    now += timedelta(minutes=10)
    assert await readback() == "unresolved_notice_unconfirmed"
    assert history.await_count == 2
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_notification_exception_is_durable_across_reason_changes(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    history = AsyncMock(side_effect=[[], RuntimeError("history"), [], []])
    notify = AsyncMock(side_effect=[RuntimeError("telegram"), True, True])
    monkeypatch.setattr(recovery.broker, "daily_orders", history)
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    async def readback():
        events = list((await journal.snapshot(now)).events)
        return await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )

    assert await readback() == "unresolved_notice_unconfirmed"
    assert await readback() == "unresolved"
    assert await readback() == "unresolved_notice_unconfirmed"
    assert notify.await_count == 2
    now += timedelta(minutes=1)
    assert await readback() == "unresolved_notice_unconfirmed"
    assert notify.await_count == 2
    assert [
        event.payload["reason"]
        for event in (await journal.snapshot(now)).events
        if event.kind == "unresolved"
        and event.payload.get("notice_delivered") is not True
    ] == [
        "inconsistent_broker_order_evidence",
        "complete_daily_history_unavailable",
        "inconsistent_broker_order_evidence",
    ]


@pytest.mark.asyncio
async def test_interrupted_initial_notice_stays_unconfirmed_without_retry(
    journal, monkeypatch
):
    from asyncio import CancelledError

    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    notify = AsyncMock(side_effect=CancelledError)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    async def readback():
        events = list((await journal.snapshot(now)).events)
        return await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )

    with pytest.raises(CancelledError):
        await readback()
    assert await readback() == "unresolved_notice_unconfirmed"
    notify.assert_awaited_once()
    now += timedelta(minutes=10)
    assert await readback() == "unresolved_notice_unconfirmed"
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_initial_delivery_has_durable_confirmation_without_retry(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "unresolved"
    )
    state = await journal.snapshot(now)
    assert state.events[-1].payload["notice_delivered"] is True
    now += timedelta(minutes=1)
    assert (
        await recovery.recover_leg(
            journal, list(state.events), lambda: now, confirm=True, account_ref="a" * 64
        )
        == "unresolved"
    )
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_late_initial_delivery_stays_authoritative_without_second_send(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))
    calls = 0
    overlapping_status = None

    async def readback():
        events = list((await journal.snapshot(now)).events)
        return await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )

    async def notify(*args):
        nonlocal calls, now, overlapping_status
        calls += 1
        if calls > 1:
            return False
        now += timedelta(minutes=10)
        overlapping_status = await readback()
        return True

    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)
    assert await readback() == "unresolved"
    assert overlapping_status == "unresolved_notice_unconfirmed"
    assert await readback() == "unresolved"
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_unconfirmed", [False, True])
async def test_legacy_notice_is_read_without_resending(
    journal, monkeypatch, legacy_unconfirmed
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    payload = {"reason": "inconsistent_broker_order_evidence"}
    if legacy_unconfirmed:
        payload["notice_delivered"] = False
    await journal.append("claim", "unresolved", now, payload)
    notify = AsyncMock()
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))
    before = await journal.snapshot(now)
    assert await recovery.recover_leg(
        journal, list(before.events), lambda: now, confirm=True, account_ref="a" * 64
    ) == ("unresolved_notice_unconfirmed" if legacy_unconfirmed else "unresolved")
    assert await journal.snapshot(now) == before
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_readers_send_one_notice(journal, monkeypatch):
    from asyncio import gather

    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))
    events = list((await journal.snapshot(now)).events)

    async def readback():
        return await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )

    statuses = await gather(*(readback() for _ in range(5)))
    assert all(status.startswith("unresolved") for status in statuses)
    notify.assert_awaited_once()
    assert await readback() == "unresolved"
