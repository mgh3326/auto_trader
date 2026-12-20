"""P2 NXT pilot routed through Toss (hk 7435)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_runner as runner
from app.services import kis_live_p2_toss_adapter as toss
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST, OrderClaim
from app.services.kis_live_p2_journal import PilotJournal, PilotJournalBlocked
from app.services.kis_live_p2_toss_recovery import (
    bind_lost_ack,
    fill_venue,
    read_toss_order,
    recover_toss_leg,
)
from tests.services.brokers.kis.test_live_p2_journal import FakeDatabase

_NOW = datetime(2026, 12, 1, 8, 1, 1, tzinfo=KST)
_TOSS_REF = "t" * 64
_KIS_REF = "a" * 64
_BOOK = {
    "bid": "70000",
    "ask": "70100",
    "bid_size": "2",
    "ask_size": "1",
    "provider_time": "080101",
    "provider_date": "20261201",
}


@dataclass
class FakeOrder:
    order_id: str
    symbol: str = "005930"
    side: str = "BUY"
    order_type: str = "LIMIT"
    time_in_force: str = "DAY"
    status: str = "FILLED"
    price: Decimal | None = Decimal(70000)
    quantity: Decimal = Decimal(14)
    order_amount: Decimal | None = None
    currency: str = "KRW"
    ordered_at: str = "2026-12-01T08:01:01+09:00"
    canceled_at: str | None = None
    execution: dict[str, Any] = field(default_factory=dict)
    client_order_id: str | None = None


def _filled(
    price: int, filled_at: str = "2026-12-01T08:01:02+09:00", quantity: int = 14
):
    return {
        "filledQuantity": Decimal(quantity),
        "averageFilledPrice": Decimal(price),
        "filledAmount": Decimal(price * quantity),
        "commission": Decimal("10"),
        "tax": Decimal("0"),
        "filledAt": filled_at,
    }


def _claim(side="buy", price=70000):
    return OrderClaim(
        signal_id="sig",
        symbol="005930",
        side=side,
        price=price,
        sent_from=_NOW,
        sent_through=_NOW + timedelta(seconds=10),
        quantity=14,
    )


def _open_gates(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setenv(toss.TOSS_GATE, "true")


def _pre_trade(monkeypatch):
    monkeypatch.setattr(toss, "configured_account_reference", lambda: _TOSS_REF)
    monkeypatch.setattr(toss, "active_session", AsyncMock(return_value="nxt_premarket"))
    monkeypatch.setattr(toss, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(toss, "nxt_book", AsyncMock(return_value=_BOOK))
    monkeypatch.setattr(toss, "ensure_order_ledger", AsyncMock(return_value=True))
    monkeypatch.setattr(toss, "notify_unresolved", AsyncMock(return_value=True))


@pytest.mark.asyncio
async def test_toss_dry_run_names_the_route_without_side_effects():
    result = await runner.run_once(
        PilotJournal(),
        session="nxt_pre",
        symbol="005930",
        clock=lambda: _NOW,
        broker_name="toss",
    )
    assert result["mode"] == "dry_run"
    assert result["broker"] == "toss"
    assert result["route"] == "toss_integrated_sor"
    assert result["venue"] == "NXT"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
async def test_toss_refuses_the_after_session_before_any_gate_or_read(confirm):
    result = await runner.run_once(
        PilotJournal(),
        session="nxt_after",
        symbol="005930",
        confirm=confirm,
        clock=lambda: _NOW,
        broker_name="toss",
    )
    assert result["status"] == "session_unsupported_for_broker"


@pytest.mark.asyncio
async def test_toss_route_needs_its_own_gate(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.delenv(toss.TOSS_GATE, raising=False)
    with pytest.raises(PermissionError, match="Toss gate"):
        await runner.run_once(
            PilotJournal(session_factory=FakeDatabase().session),
            session="nxt_pre",
            symbol="005930",
            confirm=True,
            clock=lambda: _NOW,
            broker_name="toss",
        )


@pytest.mark.asyncio
async def test_toss_round_trip_journals_broker_evidenced_fills(monkeypatch):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    orders: dict[str, FakeOrder] = {}
    sent = []

    async def fake_submit(**kwargs):
        await kwargs["before_send"]()
        order_id = f"toss-{len(orders) + 1}"
        sent.append(kwargs)
        orders[order_id] = FakeOrder(
            order_id,
            side=kwargs["side"].upper(),
            price=Decimal(kwargs["price"]),
            quantity=Decimal(kwargs["quantity"]),
            execution=_filled(kwargs["price"], quantity=kwargs["quantity"]),
            client_order_id=kwargs["client_order_id"],
        )
        return {
            "order_id": order_id,
            "confirmed_accepted": True,
            "proven_not_created": False,
            "ledger_id": 7,
        }

    async def get_order(order_id):
        return orders[order_id]

    monkeypatch.setattr(toss, "submit", fake_submit)
    monkeypatch.setattr(toss, "get_order", get_order)
    monkeypatch.setattr(toss, "recorded_fill_details", AsyncMock(return_value={}))

    result = await runner.run_once(
        journal,
        session="nxt_pre",
        symbol="005930",
        confirm=True,
        clock=lambda: _NOW,
        broker_name="toss",
    )
    assert result["status"] == "filled"
    assert [item["side"] for item in sent] == ["buy", "sell"]
    state = await journal.snapshot(_NOW)
    assert state.orders_today == 2 and state.pending == ()
    claims = [event.payload for event in state.events if event.kind == "claim"]
    assert all(claim["broker"] == "toss" for claim in claims)
    assert [claim["client_order_id"] for claim in claims] == [
        item["client_order_id"] for item in sent
    ]
    acks = [event.payload for event in state.events if event.kind == "ack"]
    assert [ack["order_no"] for ack in acks] == ["toss-1", "toss-2"]
    filled = [event.payload for event in state.events if event.kind == "filled"]
    assert all(event["venue"] == "NXT" for event in filled)
    assert all(event["cost_basis"] == "broker_reported" for event in filled)
    assert all(event["fill_time"] == "2026-12-01T08:01:02+09:00" for event in filled)


@pytest.mark.asyncio
async def test_kis_run_leaves_a_pending_toss_leg_alone(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: _KIS_REF)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await journal.claim(
        "toss-leg",
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
            "account_ref": _TOSS_REF,
            "broker": "toss",
            "client_order_id": "tossp6-0000000000000000",
        },
    )
    recover = AsyncMock()
    monkeypatch.setattr(runner, "recover_leg", recover)
    result = await runner.run_once(
        journal, session="nxt_pre", symbol="005930", confirm=True, clock=lambda: _NOW
    )
    assert result == {
        "status": "pending_on_other_broker",
        "signal_id": "toss-leg",
        "broker": "toss",
    }
    recover.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_kis_position_cannot_exit_through_toss(monkeypatch):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    buy = {
        "symbol": "005930",
        "side": "buy",
        "price": 70000,
        "quantity": 14,
        "session": "nxt_pre",
        "account_ref": _KIS_REF,
    }
    await journal.claim("kis-entry", _NOW, buy)
    await journal.append(
        "kis-entry", "ack", _NOW, {"order_no": "0000000001", "branch_no": "99999"}
    )
    await journal.append(
        "kis-entry",
        "filled",
        _NOW,
        {"side": "buy", "fill_price": 70000, "quantity": 14},
    )
    submit = AsyncMock()
    monkeypatch.setattr(toss, "submit", submit)
    result = await runner.run_once(
        journal,
        session="nxt_pre",
        symbol="005930",
        confirm=True,
        clock=lambda: _NOW,
        broker_name="toss",
    )
    assert result["status"] == "open_position_on_other_broker"
    submit.assert_not_awaited()
    with pytest.raises(PilotJournalBlocked, match="open filled pilot entry"):
        await journal.claim(
            "toss-exit",
            _NOW,
            buy
            | {
                "side": "sell",
                "entry_signal_id": "kis-entry",
                "entry_price": 70000,
                "account_ref": _TOSS_REF,
                "broker": "toss",
                "client_order_id": "tossp6-0000000000000000",
            },
        )


@pytest.mark.asyncio
async def test_account_binding_is_per_broker():
    journal = PilotJournal(session_factory=FakeDatabase().session)
    kis = {
        "symbol": "005930",
        "side": "buy",
        "price": 70000,
        "quantity": 14,
        "session": "nxt_pre",
        "account_ref": _KIS_REF,
    }
    await journal.claim("kis", _NOW, kis)
    await journal.append("kis", "rejected", _NOW, {})
    toss_claim = kis | {
        "account_ref": _TOSS_REF,
        "broker": "toss",
        "client_order_id": "tossp6-0000000000000000",
    }
    await journal.claim("toss", _NOW, toss_claim)
    await journal.append("toss", "rejected", _NOW, {})
    with pytest.raises(PilotJournalBlocked, match="account binding"):
        await journal.claim("toss2", _NOW, toss_claim | {"account_ref": "u" * 64})
    with pytest.raises(PilotJournalBlocked, match="account binding"):
        await journal.claim("kis2", _NOW, kis | {"account_ref": "u" * 64})


@pytest.mark.asyncio
async def test_journal_refuses_toss_claims_outside_the_premarket():
    journal = PilotJournal(session_factory=FakeDatabase().session)
    with pytest.raises(PilotJournalBlocked, match="NXT execution"):
        await journal.claim(
            "toss",
            _NOW,
            {
                "symbol": "005930",
                "side": "buy",
                "price": 70000,
                "session": "nxt_after",
                "account_ref": _TOSS_REF,
                "broker": "toss",
                "client_order_id": "tossp6-0000000000000000",
            },
        )


@pytest.mark.asyncio
async def test_toss_ack_must_carry_the_claimed_client_order_id():
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await journal.claim(
        "toss",
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
            "account_ref": _TOSS_REF,
            "broker": "toss",
            "client_order_id": "tossp6-aaaaaaaaaaaaaaaa",
        },
    )
    with pytest.raises(PilotJournalBlocked, match="clientOrderId"):
        await journal.append(
            "toss",
            "ack",
            _NOW,
            {"order_no": "o1", "client_order_id": "tossp6-bbbbbbbbbbbbbbbb"},
        )
    await journal.append(
        "toss",
        "ack",
        _NOW,
        {"order_no": "o1", "client_order_id": "tossp6-aaaaaaaaaaaaaaaa"},
    )


def test_client_order_id_is_deterministic_and_fits_toss_limits():
    first = toss.client_order_id(
        signal_id="p2-a", symbol="005930", side="buy", price=70000, at=_NOW
    )
    again = toss.client_order_id(
        signal_id="p2-a", symbol="005930", side="buy", price=70000, at=_NOW
    )
    other = toss.client_order_id(
        signal_id="p2-b", symbol="005930", side="buy", price=70000, at=_NOW
    )
    assert first == again != other
    assert len(first) <= 36 and toss.SAFE_ORDER_ID.fullmatch(first)


@pytest.mark.parametrize(
    ("result", "attempts", "accepted", "refused"),
    [
        (
            {"mutation_sent": True, "order_id": "o1", "client_order_id": "c"},
            1,
            True,
            False,
        ),
        (
            {"mutation_sent": True, "order_id": "o1", "client_order_id": "x"},
            1,
            False,
            False,
        ),
        ({"mutation_sent": True, "status_code": 422}, 1, False, True),
        ({"mutation_sent": True, "status_code": 500}, 1, False, False),
        ({"mutation_sent": True, "status_code": 429}, 1, False, False),
        ({"mutation_sent": True, "error": "ReadTimeout"}, 1, False, False),
        ({"mutation_sent": True, "error": "PermissionError"}, 2, False, False),
        ({"mutation_sent": False, "error": "guard"}, 0, False, False),
    ],
)
def test_classify_submit_proves_only_what_toss_answered(
    result, attempts, accepted, refused
):
    outcome = toss.classify_submit(result, hook_attempts=attempts, cid="c")
    assert outcome["confirmed_accepted"] is accepted
    assert outcome["proven_not_created"] is refused


@pytest.mark.asyncio
async def test_once_hook_claims_once_on_the_pinned_account(monkeypatch):
    from app.services.brokers.pre_send_account import PRE_SEND_ACCOUNT

    _open_gates(monkeypatch)
    before = AsyncMock()
    hook = toss._OnceHook(before, "7")
    token = PRE_SEND_ACCOUNT.set("8")
    try:
        with pytest.raises(PermissionError, match="another account"):
            await hook()
    finally:
        PRE_SEND_ACCOUNT.reset(token)
    hook = toss._OnceHook(before, "7")
    token = PRE_SEND_ACCOUNT.set("7")
    try:
        await hook()
        with pytest.raises(PermissionError, match="already attempted"):
            await hook()
    finally:
        PRE_SEND_ACCOUNT.reset(token)
    before.assert_awaited_once()
    monkeypatch.delenv(toss.TOSS_GATE)
    hook = toss._OnceHook(before, "7")
    with pytest.raises(PermissionError, match="disabled"):
        await hook()


@pytest.mark.asyncio
async def test_submit_refuses_a_preview_that_differs_from_the_claim(monkeypatch):
    from app.mcp_server.tooling import orders_toss_variants as variants

    _open_gates(monkeypatch)
    monkeypatch.setattr(toss, "configured_account_reference", lambda: _TOSS_REF)
    monkeypatch.setattr(
        variants,
        "toss_preview_order",
        AsyncMock(
            return_value={
                "success": True,
                "approval_hash": "p6a1.x",
                "payload_preview": {"clientOrderId": "tossp6-other"},
            }
        ),
    )
    place = AsyncMock()
    monkeypatch.setattr(variants, "_toss_place_order_impl", place)
    result = await toss.submit(
        signal_id="sig",
        symbol="005930",
        side="buy",
        account_ref=_TOSS_REF,
        price=70000,
        client_order_id="tossp6-mine",
        confirm=True,
        before_send=AsyncMock(),
    )
    assert result["reason"] == "toss_preview_differs_from_claim"
    place.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_places_with_the_claimed_id_and_approval_hash(monkeypatch):
    from app.mcp_server.tooling import orders_toss_variants as variants

    _open_gates(monkeypatch)
    monkeypatch.setattr(toss, "configured_account_reference", lambda: _TOSS_REF)
    monkeypatch.setattr(toss, "_pinned_account_seq", lambda: "7")
    preview = AsyncMock(
        return_value={
            "success": True,
            "approval_hash": "p6a1.x",
            "payload_preview": {"clientOrderId": "tossp6-mine"},
        }
    )
    monkeypatch.setattr(variants, "toss_preview_order", preview)

    async def place(**kwargs):
        hook = variants._toss_pre_send_hook.get()
        from app.services.brokers.pre_send_account import PRE_SEND_ACCOUNT

        token = PRE_SEND_ACCOUNT.set("7")
        try:
            await hook()
        finally:
            PRE_SEND_ACCOUNT.reset(token)
        assert kwargs["client_order_id_override"] == "tossp6-mine"
        assert kwargs["approval_hash"] == "p6a1.x"
        assert kwargs["quantity"] == "1" and kwargs["price"] == "70000"
        return {
            "success": True,
            "mutation_sent": True,
            "order_id": "o1",
            "client_order_id": "tossp6-mine",
        }

    monkeypatch.setattr(variants, "_toss_place_order_impl", place)
    before = AsyncMock()
    result = await toss.submit(
        signal_id="sig",
        symbol="005930",
        side="buy",
        account_ref=_TOSS_REF,
        price=70000,
        client_order_id="tossp6-mine",
        confirm=True,
        before_send=before,
    )
    assert result["confirmed_accepted"] is True
    before.assert_awaited_once()
    assert preview.await_args.kwargs["rung"] == "sig"


def test_bind_lost_ack_needs_one_matching_order_inside_the_claim():
    claim = _claim()
    mine = FakeOrder("o1", client_order_id="cid")
    assert bind_lost_ack(claim, "cid", [mine, FakeOrder("o2")]) == "o1"
    assert (
        bind_lost_ack(claim, "cid", [mine, FakeOrder("o3", client_order_id="cid")])
        is None
    )
    assert (
        bind_lost_ack(
            claim, "cid", [FakeOrder("o1", client_order_id="cid", price=Decimal(70100))]
        )
        is None
    )
    late = FakeOrder(
        "o1", client_order_id="cid", ordered_at="2026-12-01T08:02:00+09:00"
    )
    assert bind_lost_ack(claim, "cid", [late]) is None


@pytest.mark.parametrize(
    ("status", "execution", "expected"),
    [
        ("FILLED", _filled(70000), "filled"),
        ("FILLED", _filled(70100), None),
        ("CANCELED", {"filledQuantity": Decimal(0)}, "cancelled"),
        ("CANCELED", {}, None),
        ("CANCELED", {"filledQuantity": None}, None),
        ("REJECTED", {"filledQuantity": Decimal(0)}, "rejected"),
        ("REJECTED", {}, None),
        ("PENDING", {"filledQuantity": Decimal(0)}, "open"),
        ("PENDING", {}, "open"),
        ("PENDING_CANCEL", {"filledQuantity": Decimal(0)}, "open"),
        ("PENDING_CANCEL", {}, "open"),
        ("REPLACED", {"filledQuantity": Decimal(0)}, "replaced"),
        ("REPLACED", {}, None),
    ],
)
def test_read_toss_order_requires_positive_terminal_evidence(
    status, execution, expected
):
    order = FakeOrder("o1", status=status, execution=execution, client_order_id="cid")
    evidence = read_toss_order(_claim(), "cid", "o1", order)
    assert (evidence.status if evidence else None) == expected


def test_fill_venue_is_nxt_only_inside_the_premarket():
    closes = datetime(2026, 12, 1, 8, 50, tzinfo=KST)
    assert fill_venue("2026-12-01T08:10:00+09:00", _claim(), closes) == "NXT"
    assert fill_venue("2026-12-01T09:00:00+09:00", _claim(), closes) == (
        "integrated_unverified"
    )
    assert fill_venue(None, _claim(), closes) == "integrated_unverified"


async def _toss_claim(journal, at=_NOW):
    await journal.claim(
        "sig",
        at,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
            "account_ref": _TOSS_REF,
            "broker": "toss",
            "client_order_id": "cid",
        },
    )


@pytest.mark.asyncio
async def test_lost_ack_is_bound_through_the_client_order_id(monkeypatch):
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    order = FakeOrder("o1", execution=_filled(70000), client_order_id="cid")
    monkeypatch.setattr(toss, "day_orders", AsyncMock(return_value=[order]))
    monkeypatch.setattr(toss, "get_order", AsyncMock(return_value=order))
    events = list((await journal.snapshot(_NOW)).events)
    status = await recover_toss_leg(
        journal,
        events,
        lambda: _NOW + timedelta(seconds=11),
        confirm=True,
        account_ref=_TOSS_REF,
    )
    assert status == "filled"
    kinds = [event.kind for event in (await journal.snapshot(_NOW)).events]
    assert kinds == ["claim", "ack", "filled"]


@pytest.mark.asyncio
async def test_unbound_lost_ack_stays_unresolved_and_is_never_resent(monkeypatch):
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    monkeypatch.setattr(toss, "day_orders", AsyncMock(return_value=[]))
    events = list((await journal.snapshot(_NOW)).events)
    status = await recover_toss_leg(
        journal,
        events,
        lambda: _NOW + timedelta(seconds=11),
        confirm=True,
        account_ref=_TOSS_REF,
    )
    assert status == "unresolved"
    state = await journal.snapshot(_NOW)
    assert state.unresolved == ("sig",)


@pytest.mark.asyncio
async def test_open_order_is_cancelled_once_between_the_cutoffs(monkeypatch):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    await journal.append(
        "sig", "ack", _NOW, {"order_no": "o1", "client_order_id": "cid"}
    )
    order = FakeOrder(
        "o1",
        status="PENDING",
        execution={"filledQuantity": Decimal(0)},
        client_order_id="cid",
    )
    monkeypatch.setattr(toss, "get_order", AsyncMock(return_value=order))

    async def cancel(**kwargs):
        await kwargs["before_send"]()
        return {"success": True, "replacement_order_id": "o1-cancel"}

    monkeypatch.setattr(toss, "cancel", cancel)
    late = datetime(2026, 12, 1, 8, 40, tzinfo=KST)
    events = list((await journal.snapshot(late)).events)
    status = await recover_toss_leg(
        journal, events, lambda: late, confirm=True, account_ref=_TOSS_REF
    )
    assert status == "cancel_sent_pending_readback"
    events = list((await journal.snapshot(late)).events)
    assert [event.kind for event in events][-2:] == ["cancel_claim", "cancel_ack"]
    again = await recover_toss_leg(
        journal, events, lambda: late, confirm=True, account_ref=_TOSS_REF
    )
    assert again == "cancel_sent_pending_readback"


@pytest.mark.asyncio
async def test_replaced_original_after_cancel_fails_closed(monkeypatch):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    await journal.append(
        "sig", "ack", _NOW, {"order_no": "o1", "client_order_id": "cid"}
    )
    late = datetime(2026, 12, 1, 8, 40, tzinfo=KST)
    await journal.append("sig", "cancel_claim", late, {"order_no": "o1"})
    await journal.append(
        "sig", "cancel_ack", late, {"order_no": "o1-cancel", "original_order_no": "o1"}
    )
    order = FakeOrder(
        "o1",
        status="REPLACED",
        execution={"filledQuantity": Decimal(0)},
        client_order_id="cid",
    )
    monkeypatch.setattr(toss, "get_order", AsyncMock(return_value=order))
    cancel = AsyncMock()
    monkeypatch.setattr(toss, "cancel", cancel)
    events = list((await journal.snapshot(late)).events)
    status = await recover_toss_leg(
        journal, events, lambda: late, confirm=True, account_ref=_TOSS_REF
    )
    assert status == "unresolved"
    state = await journal.snapshot(late)
    assert state.unresolved == ("sig",)
    assert state.events[-1].payload == {"reason": "original_order_replaced"}
    cancel.assert_not_awaited()
    toss.ensure_order_ledger.assert_not_awaited()


@pytest.mark.asyncio
async def test_fill_is_not_journaled_until_the_ledger_row_is_bound(monkeypatch):
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    await journal.append(
        "sig", "ack", _NOW, {"order_no": "o1", "client_order_id": "cid"}
    )
    order = FakeOrder("o1", execution=_filled(70000), client_order_id="cid")
    monkeypatch.setattr(toss, "get_order", AsyncMock(return_value=order))
    monkeypatch.setattr(
        toss, "ensure_order_ledger", AsyncMock(side_effect=RuntimeError("db"))
    )
    later = _NOW + timedelta(seconds=11)
    events = list((await journal.snapshot(later)).events)
    status = await recover_toss_leg(
        journal, events, lambda: later, confirm=True, account_ref=_TOSS_REF
    )
    assert status == "unresolved"
    state = await journal.snapshot(later)
    assert [event.kind for event in state.events] == ["claim", "ack", "unresolved"]
    assert state.events[-1].payload == {"reason": "ledger_binding_failed"}
    toss.notify_unresolved.assert_awaited()

    monkeypatch.setattr(toss, "ensure_order_ledger", AsyncMock(return_value=True))
    events = list(state.events)
    status = await recover_toss_leg(
        journal, events, lambda: later, confirm=True, account_ref=_TOSS_REF
    )
    assert status == "filled"
    assert (await journal.snapshot(later)).pending == ()


def test_client_order_id_binds_the_share_quantity():
    base = {"signal_id": "p2-a", "symbol": "005930", "side": "buy", "price": 70000}
    assert toss.client_order_id(**base, at=_NOW, quantity=14) == toss.client_order_id(
        **base, at=_NOW, quantity=14
    )
    assert toss.client_order_id(**base, at=_NOW, quantity=14) != toss.client_order_id(
        **base, at=_NOW, quantity=1
    )


@pytest.mark.asyncio
async def test_submit_sends_the_claimed_whole_share_quantity(monkeypatch):
    from app.mcp_server.tooling import orders_toss_variants as variants

    _open_gates(monkeypatch)
    monkeypatch.setattr(toss, "configured_account_reference", lambda: _TOSS_REF)
    monkeypatch.setattr(toss, "_pinned_account_seq", lambda: "7")
    preview = AsyncMock(
        return_value={
            "success": True,
            "approval_hash": "p6a1.x",
            "payload_preview": {"clientOrderId": "tossp6-mine"},
        }
    )
    monkeypatch.setattr(variants, "toss_preview_order", preview)
    place = AsyncMock(
        return_value={"success": True, "mutation_sent": False, "error": "stop"}
    )
    monkeypatch.setattr(variants, "_toss_place_order_impl", place)
    await toss.submit(
        signal_id="sig",
        symbol="005930",
        side="buy",
        account_ref=_TOSS_REF,
        price=70000,
        client_order_id="tossp6-mine",
        confirm=True,
        before_send=AsyncMock(),
        quantity=14,
    )
    assert preview.await_args.kwargs["quantity"] == "14"
    assert place.await_args.kwargs["quantity"] == "14"


def test_toss_fill_must_match_the_claimed_quantity_and_notional():
    claim = _claim()
    one_share = FakeOrder("o1", execution=_filled(70000, quantity=1))
    evidence = read_toss_order(claim, "cid", "o1", one_share)
    assert (evidence.status, evidence.filled_qty) == ("partial_fill", 1)
    partial = FakeOrder("o1", execution=_filled(70000, quantity=13))
    evidence = read_toss_order(claim, "cid", "o1", partial)
    assert (evidence.status, evidence.filled_qty) == ("partial_fill", 13)
    wrong_amount = FakeOrder(
        "o1", execution=_filled(70000) | {"filledAmount": Decimal(70000)}
    )
    evidence = read_toss_order(claim, "cid", "o1", wrong_amount)
    assert (evidence.status, evidence.filled_qty) == ("partial_fill", 14)
    full = read_toss_order(
        claim, "cid", "o1", FakeOrder("o1", execution=_filled(70000))
    )
    assert full is not None and full.status == "filled"
    # An order for a different quantity is not the claimed order at all.
    other = FakeOrder("o1", quantity=Decimal(1), execution=_filled(70000, quantity=1))
    assert read_toss_order(claim, "cid", "o1", other) is None


def test_toss_canceled_partial_fill_is_alert_evidence_not_a_terminal_fill():
    claim = _claim()
    order = FakeOrder(
        "o1",
        status="CANCELED",
        execution={"filledQuantity": Decimal(3)},
        client_order_id="cid",
    )
    evidence = read_toss_order(claim, "cid", "o1", order)
    assert evidence is not None
    assert (evidence.status, evidence.filled_qty) == ("partial_fill", 3)


@pytest.mark.asyncio
async def test_day_orders_follows_open_pages_then_closed(monkeypatch):
    from types import SimpleNamespace

    from app.mcp_server.tooling import orders_toss_variants as variants

    calls = []

    class FakeClient:
        async def list_orders(
            self, *, status, symbol, from_date, to_date, cursor, limit
        ):
            calls.append((status, cursor, limit))
            if status == "OPEN" and cursor is None:
                return SimpleNamespace(
                    orders=[FakeOrder("o1", status="PENDING")],
                    next_cursor="page-2",
                    has_next=True,
                )
            if status == "OPEN" and cursor == "page-2":
                return SimpleNamespace(
                    orders=[FakeOrder("o2", status="PENDING")],
                    next_cursor=None,
                    has_next=False,
                )
            return SimpleNamespace(
                orders=[FakeOrder("o3", status="CANCELED")],
                next_cursor=None,
                has_next=False,
            )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def context():
        yield FakeClient()

    monkeypatch.setattr(variants, "_client_context", context)
    orders = await toss.day_orders("005930", _NOW)
    assert [order.order_id for order in orders] == ["o1", "o2", "o3"]
    assert calls == [
        ("OPEN", None, 100),
        ("OPEN", "page-2", 100),
        ("CLOSED", None, 100),
    ]


@pytest.mark.asyncio
async def test_day_orders_rejects_a_stalled_open_cursor(monkeypatch):
    from types import SimpleNamespace

    from app.mcp_server.tooling import orders_toss_variants as variants

    class FakeClient:
        async def list_orders(
            self, *, status, symbol, from_date, to_date, cursor, limit
        ):
            return SimpleNamespace(
                orders=[FakeOrder("o1", status="PENDING")],
                next_cursor="same",
                has_next=True,
            )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def context():
        yield FakeClient()

    monkeypatch.setattr(variants, "_client_context", context)
    with pytest.raises(RuntimeError, match="cursor stalled"):
        await toss.day_orders("005930", _NOW)


@pytest.mark.asyncio
async def test_day_orders_raises_when_open_pages_exceed_the_cap(monkeypatch):
    from types import SimpleNamespace

    from app.mcp_server.tooling import orders_toss_variants as variants

    counter = {"n": 0}

    class FakeClient:
        async def list_orders(
            self, *, status, symbol, from_date, to_date, cursor, limit
        ):
            counter["n"] += 1
            return SimpleNamespace(
                orders=[FakeOrder(f"o{counter['n']}", status="PENDING")],
                next_cursor=f"c{counter['n']}",
                has_next=True,
            )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def context():
        yield FakeClient()

    monkeypatch.setattr(variants, "_client_context", context)
    monkeypatch.setattr(toss, "_MAX_ORDER_PAGES", 2)
    with pytest.raises(RuntimeError, match="exceeded its page cap"):
        await toss.day_orders("005930", _NOW)


@pytest.mark.asyncio
async def test_toss_partial_fill_stays_unresolved_with_one_alert_record_and_no_order(
    monkeypatch,
):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    await journal.append(
        "sig", "ack", _NOW, {"order_no": "o1", "client_order_id": "cid"}
    )
    order = FakeOrder(
        "o1",
        status="CANCELED",
        execution={"filledQuantity": Decimal(3)},
        client_order_id="cid",
    )
    monkeypatch.setattr(toss, "get_order", AsyncMock(return_value=order))
    ledger = AsyncMock(return_value=True)
    cancel = AsyncMock()
    monkeypatch.setattr(toss, "ensure_order_ledger", ledger)
    monkeypatch.setattr(toss, "cancel", cancel)
    later = _NOW + timedelta(seconds=11)
    events = list((await journal.snapshot(later)).events)
    status = await recover_toss_leg(
        journal, events, lambda: later, confirm=True, account_ref=_TOSS_REF
    )
    assert status.startswith("unresolved")
    state = await journal.snapshot(later)
    assert state.unresolved == ("sig",)
    assert [event.kind for event in state.events] == ["claim", "ack", "unresolved"]
    assert state.events[-1].payload == {
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 14,
    }
    ledger.assert_not_awaited()
    cancel.assert_not_awaited()
    toss.notify_unresolved.assert_awaited_once()
    again = await recover_toss_leg(
        journal,
        list(state.events),
        lambda: later,
        confirm=True,
        account_ref=_TOSS_REF,
    )
    assert again.startswith("unresolved")
    assert [event.kind for event in (await journal.snapshot(later)).events] == [
        "claim",
        "ack",
        "unresolved",
    ]
    cancel.assert_not_awaited()
    toss.notify_unresolved.assert_awaited_once()


@pytest.mark.asyncio
async def test_toss_partial_fill_after_an_earlier_unresolved_reason_is_persisted(
    monkeypatch,
):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    await journal.append(
        "sig", "ack", _NOW, {"order_no": "o1", "client_order_id": "cid"}
    )
    order = FakeOrder(
        "o1",
        status="CANCELED",
        execution={"filledQuantity": Decimal(3)},
        client_order_id="cid",
    )
    get_order = AsyncMock(side_effect=[RuntimeError("detail"), order])
    monkeypatch.setattr(toss, "get_order", get_order)
    later = _NOW + timedelta(seconds=11)
    events = list((await journal.snapshot(later)).events)
    assert (
        await recover_toss_leg(
            journal, events, lambda: later, confirm=True, account_ref=_TOSS_REF
        )
        == "unresolved"
    )
    state = await journal.snapshot(later)
    assert state.events[-1].payload == {"reason": "order_detail_unavailable"}
    status = await recover_toss_leg(
        journal, list(state.events), lambda: later, confirm=True, account_ref=_TOSS_REF
    )
    assert status.startswith("unresolved")
    state = await journal.snapshot(later)
    assert state.events[-1].payload == {
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 14,
    }
    assert toss.notify_unresolved.await_count == 2


@pytest.mark.asyncio
async def test_toss_failed_partial_fill_notification_is_retried_then_suppressed(
    monkeypatch,
):
    _open_gates(monkeypatch)
    _pre_trade(monkeypatch)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await _toss_claim(journal)
    await journal.append(
        "sig", "ack", _NOW, {"order_no": "o1", "client_order_id": "cid"}
    )
    order = FakeOrder(
        "o1",
        status="CANCELED",
        execution={"filledQuantity": Decimal(3)},
        client_order_id="cid",
    )
    monkeypatch.setattr(toss, "get_order", AsyncMock(return_value=order))
    notify = AsyncMock(side_effect=[False, True, True])
    monkeypatch.setattr(toss, "notify_unresolved", notify)
    later = _NOW + timedelta(seconds=11)
    events = list((await journal.snapshot(later)).events)
    assert (
        await recover_toss_leg(
            journal, events, lambda: later, confirm=True, account_ref=_TOSS_REF
        )
        == "unresolved_notice_unconfirmed"
    )
    state = await journal.snapshot(later)
    assert state.events[-1].payload == {
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 14,
        "notice_delivered": False,
    }
    await recover_toss_leg(
        journal, list(state.events), lambda: later, confirm=True, account_ref=_TOSS_REF
    )
    state = await journal.snapshot(later)
    assert state.events[-1].payload == {
        "reason": "partial_fill_unresolved",
        "filled_quantity": 3,
        "order_quantity": 14,
    }
    await recover_toss_leg(
        journal, list(state.events), lambda: later, confirm=True, account_ref=_TOSS_REF
    )
    assert notify.await_count == 2
