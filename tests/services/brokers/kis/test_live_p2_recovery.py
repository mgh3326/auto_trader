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
    "ord_qty": "1",
    "ord_unpr": "70000",
    "excg_id_dvsn_cd": "NXT",
    "tot_ccld_qty": "0",
    "rmn_qty": "1",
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
            [_OPEN | {"rmn_qty": "0", "cnc_cfrm_qty": "1", "cncl_yn": "Y"}],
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
    assert [event.kind for event in (await journal.snapshot(now)).events] == [
        "claim",
        "unresolved",
    ]
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_terminal_broker_evidence_survives_legacy_ledger_conflict(
    journal, monkeypatch
):
    now = _CLAIMED.replace(minute=40)
    await journal.append("claim", "ack", _CLAIMED, _IDENTITY)
    cancelled = _OPEN | {"rmn_qty": "0", "cnc_cfrm_qty": "1", "cncl_yn": "Y"}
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
async def test_complete_absence_read_closes_the_claim_leg(journal, monkeypatch):
    # hk 7436 live case: the claim's send window closed and a complete daily
    # inquiry holds zero rows — no order exists, so the leg must terminate
    # instead of blocking every later run.
    now = _CLAIMED + timedelta(seconds=90)
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "rejected"
    )
    snapshot = await journal.snapshot(now)
    assert snapshot.pending == ()
    assert snapshot.events[-1].payload["reason"] == "daily_orders_complete_absence"
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_absence_read_inside_visibility_margin_stays_open(journal, monkeypatch):
    # Past the send window but inside the broker-visibility margin: too early
    # to prove absence.
    now = _CLAIMED + timedelta(seconds=30)
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[]))

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "open"
    )
    assert (await journal.snapshot(now)).pending == ("claim",)


@pytest.mark.asyncio
async def test_unrelated_orders_do_not_disprove_absence(journal, monkeypatch):
    # A row for another symbol, or a matching row outside the send window, is
    # not this claim's order — absence still closes the leg.
    now = _CLAIMED + timedelta(seconds=90)
    rows = [
        _OPEN | {"pdno": "000270"},
        _OPEN | {"ord_tmd": "090000", "odno": "0000000003"},
    ]
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=rows))

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "rejected"
    )


@pytest.mark.asyncio
async def test_candidate_with_unreadable_time_never_proves_absence(
    journal, monkeypatch
):
    now = _CLAIMED + timedelta(seconds=90)
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(
        recovery.broker,
        "daily_orders",
        AsyncMock(return_value=[_OPEN | {"ord_tmd": "------"}]),
    )
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "unresolved"
    )
    assert (await journal.snapshot(now)).pending == ("claim",)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["excg_id_dvsn_cd", "ord_dvsn_cd"])
async def test_candidate_with_missing_match_field_never_proves_absence(
    journal, monkeypatch, missing
):
    # A row matching on every returned field but missing one match field
    # cannot be ruled out — absence is not proven and the leg stays open.
    now = _CLAIMED + timedelta(seconds=90)
    notify = AsyncMock(return_value=True)
    row = {key: value for key, value in _OPEN.items() if key != missing}
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[row]))
    monkeypatch.setattr(recovery.broker, "notify_unresolved", notify)

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "unresolved"
    )
    assert (await journal.snapshot(now)).pending == ("claim",)


@pytest.mark.asyncio
async def test_contradicting_row_does_not_disprove_absence(journal, monkeypatch):
    # A present, differing match field is a validated contradiction: the row
    # provably belongs to another order and absence still closes the leg.
    now = _CLAIMED + timedelta(seconds=90)
    rows = [_OPEN | {"excg_id_dvsn_cd": "KRX"}]
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=rows))

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "rejected"
    )


@pytest.mark.asyncio
async def test_send_attempt_widens_recovery_window_to_bind_late_order(
    journal, monkeypatch
):
    # A throttle resubmit stamps send_attempt; an order accepted inside the
    # widened window binds instead of being read as absence.
    resend_at = _CLAIMED + timedelta(seconds=12)
    now = resend_at + timedelta(seconds=90)
    await journal.append("claim", "send_attempt", resend_at, {"resubmit": True})
    late = _OPEN | {"ord_tmd": "080115", "odno": "0000000007"}
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[late]))
    monkeypatch.setattr(
        recovery.broker, "owns_pilot_order", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        recovery.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "open"
    )
    kinds = [event.kind for event in (await journal.snapshot(now)).events]
    assert "ack" in kinds
    assert "rejected" not in kinds


@pytest.mark.asyncio
async def test_late_order_without_send_attempt_still_proves_absence(
    journal, monkeypatch
):
    # With no recorded resubmit, every send is bounded by the claim: a
    # matching row accepted after the window cannot be this leg's order.
    now = _CLAIMED + timedelta(seconds=90)
    late = _OPEN | {"ord_tmd": "080115", "odno": "0000000007"}
    monkeypatch.setattr(recovery.broker, "daily_orders", AsyncMock(return_value=[late]))

    events = list((await journal.snapshot(now)).events)
    assert (
        await recovery.recover_leg(
            journal, events, lambda: now, confirm=True, account_ref="a" * 64
        )
        == "rejected"
    )
