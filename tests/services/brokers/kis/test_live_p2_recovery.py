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
        recovery.broker, "owns_pilot_order", AsyncMock(return_value=False)
    )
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
async def test_late_accepted_order_binds_for_positive_recovery(journal, monkeypatch):
    # hk 7436 consult: a single POST can reach the broker after the nominal
    # send bound (per-phase HTTPX timeouts). A compatible row on the claim's
    # trading date after that bound still binds instead of staying
    # unrecoverable — complete readback remains positive-evidence only.
    now = _CLAIMED.replace(minute=30)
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
    assert "unresolved" not in kinds


@pytest.mark.asyncio
async def test_ambiguous_candidates_resolve_through_persisted_ledger_identity(
    journal, monkeypatch
):
    # hk 7436: a separate same-account order later in the session now joins
    # the candidate set; the persisted signal-to-order ledger row selects
    # the claim's own order instead of leaving the leg unresolved.
    now = _CLAIMED.replace(minute=30)
    impostor = _OPEN | {"odno": "0000000009", "ord_tmd": "082000"}
    monkeypatch.setattr(
        recovery.broker,
        "daily_orders",
        AsyncMock(return_value=[_OPEN, impostor]),
    )

    async def owns(**kwargs):
        return kwargs["identity"].order_no == _IDENTITY["order_no"]

    monkeypatch.setattr(recovery.broker, "owns_pilot_order", owns)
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
    assert "unresolved" not in kinds


@pytest.mark.asyncio
async def test_null_ledger_branch_with_two_branch_variants_stays_unresolved(
    journal, monkeypatch
):
    # hk 7436: a ledger row with a NULL branch matches its order number for
    # every candidate branch — two branch variants must stay ambiguous
    # rather than letting iteration order assign one.
    now = _CLAIMED.replace(minute=30)
    variant = _OPEN | {"ord_gno_brno": "00001"}
    monkeypatch.setattr(
        recovery.broker,
        "daily_orders",
        AsyncMock(return_value=[_OPEN, variant]),
    )
    monkeypatch.setattr(
        recovery.broker, "owns_pilot_order", AsyncMock(return_value=True)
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
    assert "ack" not in [event.kind for event in (await journal.snapshot(now)).events]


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
