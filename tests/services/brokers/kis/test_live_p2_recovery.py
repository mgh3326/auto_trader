from datetime import datetime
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
        {"symbol": "005930", "side": "buy", "price": 70000, "session": "nxt_pre"},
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
    assert await recovery.recover_leg(journal, events, lambda: now, confirm=True) == (
        "unresolved"
    )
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
    assert await recovery.recover_leg(journal, events, lambda: now, confirm=True) == (
        "cancel_sent_pending_readback"
    )
    assert (await journal.snapshot(now)).pending == ("claim",)
    events = list((await journal.snapshot(now)).events)
    assert await recovery.recover_leg(journal, events, lambda: now, confirm=True) == (
        "cancelled"
    )
    assert (await journal.snapshot(now)).pending == ()
