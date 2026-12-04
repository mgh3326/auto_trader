"""hk 8288: KIS live NXT submit only through the P2 shared journal (origin e1)."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.schemas.execution_intent import AmendChild, CancelChild, SubmitChild
from app.services.execution_intent_gateway import kis_live_forwarder as live
from app.services.execution_intent_gateway import kis_live_nxt as nxt
from app.services.execution_intent_gateway.live_authority import (
    KIS_LIVE_ENABLED_ENV,
    KIS_LIVE_NXT_ENABLED_ENV,
    LIVE_NOT_SENT_REASONS,
)
from app.services.kis_live_p2_dispatch import GATE as P2_GATE
from app.services.kis_live_p2_journal import (
    PilotEvent,
    PilotJournalBlocked,
    _check_position_admission,
    _snapshot,
)
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import NOW, intent_snapshot
from tests.services.execution_intent_gateway.test_kis_live_forwarder import (
    LiveKillSwitch,
    Registry,
)

SEND_TIME = NOW - timedelta(hours=1, minutes=40)  # 08:20 KST, nxt_pre
ACCOUNT = "a" * 64


class FakeJournal:
    def __init__(self):
        self.claims = []
        self.appends = []
        self.events: tuple = ()
        self.refuse: Exception | None = None
        self.append_error: Exception | None = None

    async def snapshot(self, now):
        return SimpleNamespace(events=self.events)

    async def claim(self, signal_id, now, payload):
        if self.refuse is not None:
            raise self.refuse
        if any(signal_id == s for s, _ in self.claims):
            raise PilotJournalBlocked(
                "signal was already claimed", "pilot_signal_claimed"
            )
        self.claims.append((signal_id, payload))

    async def append(self, signal_id, kind, now, payload):
        if self.append_error is not None and kind == "ack":
            raise self.append_error
        self.appends.append((signal_id, kind, payload))


class FakeP2:
    """Stands in for the P2 transport: one call is one PilotDispatch."""

    def __init__(self, result=None):
        self.calls = []
        self.wire = 0
        self.before = None
        self.result = result or {
            "success": True,
            "confirmed_accepted": True,
            "broker_status": "accepted",
            "order_id": "0000123",
            "krx_fwdg_ord_orgno": "91252",
            "ledger_id": 7,
        }

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.before is not None:
            self.before()
        await kwargs["before_send"]()
        self.wire += 1
        return dict(self.result)


@pytest.fixture
def nx(monkeypatch):
    monkeypatch.setenv(P2_GATE, "true")
    registry = Registry()
    kill = LiveKillSwitch()
    env = {KIS_LIVE_ENABLED_ENV: "true", KIS_LIVE_NXT_ENABLED_ENV: "true"}
    intent = intent_snapshot(
        account="kis_live",
        schema_version=3,
        strategy="level_plan.v1",
        level_plan_id=1,
        plan_version=1,
        venue="nxt",
        plan_venue="NXT",
        plan_session="nxt_pre",
        plan_account_ref=ACCOUNT,
        symbol="005930",
        expires_at=NOW + timedelta(hours=1),
    )
    request = SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="nxt-key-1",
        quantity=14,
        limit_price_krw=70000,
    )
    journal = FakeJournal()
    p2 = FakeP2()
    owner = live.KisLiveForwarder(
        session_factory=registry.session,
        kill_switch=kill,
        journal=None,
        environment=env,
        clock=lambda: SEND_TIME,
        account_ref=lambda: ACCOUNT,
        p2_journal=lambda: journal,
        p2_submit=p2,
    )
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (ACCOUNT, "NXT"))
    return SimpleNamespace(
        registry=registry,
        kill=kill,
        env=env,
        intent=intent,
        request=request,
        journal=journal,
        p2=p2,
        owner=owner,
    )


@pytest.mark.asyncio
async def test_all_gates_on_one_e1_claim_one_dispatch_and_accepted(nx):
    result = await nx.owner.submit(nx.intent, nx.request)
    assert len(nx.p2.calls) == 1 and nx.p2.wire == 1
    assert len(nx.journal.claims) == 1
    signal, payload = nx.journal.claims[0]
    assert signal == nxt.signal_id_for("nxt-key-1") == nx.p2.calls[0]["signal_id"]
    assert payload["origin"] == "e1" and payload["strategy"] == "level_plan.v1"
    assert payload["session"] == "nxt_pre" and payload["quantity"] == 14
    assert result.accepted and result.broker_order_id == "0000123"
    assert result.result["p2_signal_id"] == signal
    assert result.result["krx_fwdg_ord_orgno"] == "91252"
    assert [k for _, k, _ in nx.journal.appends] == ["ack"]
    assert nx.journal.appends[0][2]["branch_no"] == "91252"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate,reason",
    [
        (KIS_LIVE_ENABLED_ENV, "kis_live_disabled"),
        (KIS_LIVE_NXT_ENABLED_ENV, "kis_live_nxt_disabled"),
        (P2_GATE, "kis_live_nxt_disabled"),
    ],
)
async def test_each_gate_off_means_zero_claims_and_zero_broker_calls(
    nx, monkeypatch, gate, reason
):
    if gate == P2_GATE:
        monkeypatch.setenv(P2_GATE, "1")
    else:
        nx.env[gate] = "TRUE"
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == reason
    assert nx.p2.calls == [] and nx.journal.claims == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda s: setattr(s.registry, "stage", "paused"), "strategy_not_live"),
        (
            lambda s: setattr(s.kill, "mode", KillMode.GLOBAL_FREEZE),
            "submissions_killed",
        ),
        (
            lambda s: setattr(s.owner, "account_ref", lambda: "b" * 64),
            "account_mismatch",
        ),
    ],
)
async def test_authority_off_at_reserve_sends_nothing(nx, mutate, reason):
    mutate(nx)
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == reason
    assert nx.p2.calls == [] and nx.journal.claims == []


@pytest.mark.asyncio
async def test_registry_paused_between_reserve_and_pre_send_is_not_sent(nx):
    nx.p2.before = lambda: setattr(nx.registry, "stage", "paused")
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == "strategy_not_live"
    assert nx.journal.claims == [] and nx.p2.wire == 0


@pytest.mark.asyncio
async def test_wire_account_mismatch_at_edge_is_not_sent(nx, monkeypatch):
    monkeypatch.setattr(live, "_wire_account_ref", lambda: ("c" * 64, "NXT"))
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == "account_mismatch"
    assert nx.journal.claims == [] and nx.p2.wire == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "pilot_killed",
        "pilot_order_pending",
        "pilot_daily_order_limit",
        "pilot_daily_loss_limit",
        "pilot_global_kill",
        "pilot_account_binding",
        "pilot_position_open",
        "pilot_envelope_refused",
        "pilot_sell_entry_mismatch",
    ],
)
async def test_each_claim_refusal_is_not_sent_with_its_code(nx, code):
    nx.journal.refuse = PilotJournalBlocked("refused", code)
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == code and code in LIVE_NOT_SENT_REASONS
    assert nx.p2.wire == 0 and nx.journal.claims == []


@pytest.mark.asyncio
async def test_claim_value_error_is_order_terms_refused(nx):
    nx.journal.refuse = ValueError("price range")
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == "pilot_order_terms_refused"
    assert nx.p2.wire == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update",
    [
        {"limit_price_krw": 1_600_000, "quantity": 1},  # price cap
        {"quantity": 13},  # p2_order_quantity
    ],
)
async def test_price_cap_and_quantity_rule_refuse_before_any_call(nx, update):
    request = nx.request.model_copy(update=update)
    result = await nx.owner.submit(nx.intent, request)
    assert result.not_sent_reason == "pilot_order_terms_refused"
    assert nx.p2.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent_update,clock,reason",
    [
        ({"symbol": "111111"}, SEND_TIME, "pilot_envelope_refused"),
        ({}, SEND_TIME + timedelta(minutes=20), "pilot_envelope_refused"),
        ({}, SEND_TIME + timedelta(days=60), "pilot_envelope_refused"),
    ],
)
async def test_envelope_refuses_before_any_call(nx, intent_update, clock, reason):
    nx.owner.clock = lambda: clock
    intent = replace(nx.intent, expires_at=clock + timedelta(hours=1), **intent_update)
    result = await nx.owner.submit(intent, nx.request)
    assert result.not_sent_reason in {reason, "session_closed"}
    assert nx.p2.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"confirmed_accepted": True, "broker_status": "accepted", "order_id": "123"},
        {
            "confirmed_accepted": True,
            "broker_status": "accepted",
            "order_id": "123",
            "krx_fwdg_ord_orgno": "",
        },
        {"success": False},
    ],
)
async def test_ack_without_branch_is_uncertain_and_never_resent(nx, result):
    nx.p2.result = result
    first = await nx.owner.submit(nx.intent, nx.request)
    assert not first.accepted and first.not_sent_reason is None
    assert first.broker_order_id is None
    assert [k for _, k, _ in nx.journal.appends] == ["unresolved"]
    # A replay of the same key cannot claim again: still one wire send.
    second = await nx.owner.submit(nx.intent, nx.request)
    assert nx.p2.wire == 1 and len(nx.journal.claims) == 1
    assert not second.accepted and second.not_sent_reason is None


@pytest.mark.asyncio
async def test_unwritten_journal_ack_stays_uncertain(nx):
    nx.journal.append_error = RuntimeError("db down")
    result = await nx.owner.submit(nx.intent, nx.request)
    assert not result.accepted and result.not_sent_reason is None


@pytest.mark.asyncio
async def test_broker_proved_no_order_is_broker_rejected(nx):
    nx.p2.result = {"success": False, "proven_not_created": True}
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == "broker_rejected"
    assert [k for _, k, _ in nx.journal.appends] == ["rejected"]


@pytest.mark.asyncio
async def test_duplicate_key_through_gateway_is_one_send(nx):
    from app.services.execution_intent_gateway.decisions import ChildState
    from app.services.execution_intent_gateway.gateway import IntentGateway
    from tests.services.execution_intent_gateway.support import (
        ENABLED,
        FakeKillSwitch,
        MemoryGatewayStore,
    )
    from tests.services.execution_intent_gateway.test_live_kis_gateway import (
        PassingPlanGuard,
    )

    intent = replace(
        nx.intent, max_quantity=14, max_notional_krw=980000, max_position_after=14
    )
    store = MemoryGatewayStore(intent)
    gateway = IntentGateway(
        store=store,
        forwarders={"kis_live": nx.owner},
        kill_switch=FakeKillSwitch(),
        live_kill_switch=nx.kill,
        environment=ENABLED | nx.env,
        clock=lambda: SEND_TIME,
        plan_guard=PassingPlanGuard(),
    )
    first = await gateway.handle(nx.request, confirm=True)
    replay = await gateway.handle(nx.request, confirm=True)
    assert first.status == "accepted" and replay.replayed
    assert replay.broker_order_id == first.broker_order_id == "0000123"
    child = store.child(nx.request.idempotency_key)
    assert child.state is ChildState.ACCEPTED
    assert child.result["p2_signal_id"] == nxt.signal_id_for("nxt-key-1")
    assert nx.p2.wire == 1 and len(nx.journal.claims) == 1


def _filled_entry(signal, *, origin, strategy, symbol="005930", qty=14):
    claim = {
        "symbol": symbol,
        "side": "buy",
        "price": 70000,
        "quantity": qty,
        "account_ref": ACCOUNT,
        "session": "nxt_pre",
        "origin": origin,
        "strategy": strategy,
    }
    return (
        PilotEvent(signal, "claim", SEND_TIME, claim),
        PilotEvent(signal, "ack", SEND_TIME, {"order_no": "1", "branch_no": "2"}),
        PilotEvent(
            signal,
            "filled",
            SEND_TIME,
            {"side": "buy", "fill_price": 70000, "quantity": qty},
        ),
    )


def _sell(nx):
    intent = replace(nx.intent, side="sell")
    return intent, nx.request.model_copy(update={"quantity": 14})


@pytest.mark.asyncio
async def test_sell_claims_against_its_own_e1_entry(nx):
    nx.journal.events = _filled_entry("e1-a", origin="e1", strategy="level_plan.v1")
    intent, request = _sell(nx)
    result = await nx.owner.submit(intent, request)
    assert result.accepted
    payload = nx.journal.claims[0][1]
    assert payload["entry_signal_id"] == "e1-a" and payload["entry_price"] == 70000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        (),  # existing holdings: no pilot entry at all
        _filled_entry("p2-a", origin="p2_runner", strategy=None),
        _filled_entry("e1-b", origin="e1", strategy="other.strategy"),
        _filled_entry("e1-c", origin="e1", strategy="level_plan.v1", qty=3),
    ],
)
async def test_sell_of_a_non_e1_or_other_strategy_entry_is_not_sent(nx, events):
    nx.journal.events = events
    intent, request = _sell(nx)
    result = await nx.owner.submit(intent, request)
    assert result.not_sent_reason == "pilot_sell_entry_mismatch"
    assert nx.p2.calls == [] and nx.journal.claims == []


def test_journal_admission_refuses_a_sell_naming_another_strategys_entry():
    events = _filled_entry("e1-b", origin="e1", strategy="other.strategy")
    snapshot = _snapshot(SEND_TIME, events)
    sell = {
        "symbol": "005930",
        "side": "sell",
        "price": 71000,
        "quantity": 14,
        "session": "nxt_pre",
        "entry_signal_id": "e1-b",
        "entry_price": 70000,
        "origin": "e1",
        "strategy": "level_plan.v1",
    }
    with pytest.raises(PilotJournalBlocked) as refused:
        _check_position_admission(snapshot, sell)
    assert refused.value.code == "pilot_sell_entry_mismatch"
    _check_position_admission(snapshot, sell | {"strategy": "other.strategy"})


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "amend"])
async def test_nxt_cancel_and_amend_stay_refused_before_broker(nx, action):
    if action == "cancel":
        request = CancelChild(
            action="cancel",
            intent_id=nx.intent.intent_id,
            idempotency_key="cancel-key-1",
            target_idempotency_key="nxt-key-1",
        )
        result = await nx.owner.cancel(nx.intent, request, broker_order_id="123")
    else:
        request = AmendChild(
            action="amend",
            intent_id=nx.intent.intent_id,
            idempotency_key="amend-key-1",
            target_idempotency_key="nxt-key-1",
            quantity=14,
            limit_price_krw=70000,
        )
        result = await nx.owner.amend(nx.intent, request, broker_order_id="123")
    assert result.not_sent_reason == "venue_unavailable"
    assert nx.p2.calls == [] and nx.journal.claims == []


@pytest.mark.asyncio
async def test_default_transport_is_the_existing_p2_adapter(nx, monkeypatch):
    from app.services import kis_live_p2_adapter

    seen = []

    async def submit(**kwargs):
        seen.append(kwargs["signal_id"])
        return {"ok": True}

    monkeypatch.setattr(kis_live_p2_adapter, "submit", submit)
    nx.owner._p2_submit = None
    assert await nx.owner.p2_submit(signal_id="x") == {"ok": True}
    assert seen == ["x"]


def test_reason_lists_agree_with_the_migration():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261205_hk8288_kis_live_nxt.py"
    )
    spec = importlib.util.spec_from_file_location("hk8288_reasons", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    from app.services.execution_intent_gateway.live_authority import (
        KIS_LIVE_NXT_NOT_SENT_REASONS,
    )

    assert tuple(module.NXT_NOT_SENT_REASONS) == KIS_LIVE_NXT_NOT_SENT_REASONS
    assert nxt.CLAIM_REFUSALS <= set(KIS_LIVE_NXT_NOT_SENT_REASONS)
    from app.services.kis_live_p2_journal import E1_ORIGIN

    assert nxt.P2_GATE == P2_GATE and nxt.E1_ORIGIN == E1_ORIGIN


@pytest.mark.asyncio
async def test_a_rejected_sell_leaves_the_entry_open_for_a_retry(nx):
    """r4804211804: only a filled sell closes its entry, as in the journal."""
    entry = _filled_entry("e1-a", origin="e1", strategy="level_plan.v1")
    sell_claim = {
        "symbol": "005930",
        "side": "sell",
        "price": 71000,
        "quantity": 14,
        "entry_signal_id": "e1-a",
        "entry_price": 70000,
        "origin": "e1",
        "strategy": "level_plan.v1",
    }
    nx.journal.events = (
        *entry,
        PilotEvent("e1-s1", "claim", SEND_TIME, sell_claim),
        PilotEvent("e1-s1", "rejected", SEND_TIME, {"reason": "x"}),
    )
    intent, request = _sell(nx)
    result = await nx.owner.submit(intent, request)
    assert result.accepted
    assert nx.journal.claims[0][1]["entry_signal_id"] == "e1-a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda s: setattr(s.registry, "plan_version", 2), "plan_version_stale"),
        (
            lambda s: setattr(s.kill, "mode", KillMode.GLOBAL_FREEZE),
            "submissions_killed",
        ),
        (lambda s: setattr(s.registry, "lock_held", False), "strategy_unavailable"),
    ],
)
async def test_edge_rereads_plan_kill_and_send_lock_before_claim(nx, mutate, reason):
    """r4804231859: the NXT edge holds the KRX edge's locks and re-reads."""
    nx.p2.before = lambda: mutate(nx)
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.not_sent_reason == reason
    assert nx.journal.claims == [] and nx.p2.wire == 0
    assert nx.registry.open == 0


@pytest.mark.asyncio
async def test_edge_holds_the_kill_row_until_the_send_returns(nx):
    held = []

    def before():
        pass

    nx.p2.before = before
    original = nx.journal.claim

    async def claim(signal_id, now, payload):
        held.append(nx.kill.row_lock.locked())
        await original(signal_id, now, payload)

    nx.journal.claim = claim
    result = await nx.owner.submit(nx.intent, nx.request)
    assert result.accepted and held == [True]
    assert not nx.kill.row_lock.locked() and nx.registry.open == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched,kind", [(False, "rejected"), (True, "unresolved")])
async def test_cancel_after_claim_settles_the_journal(nx, dispatched, kind):
    """r4804231826: a cancelled send never leaves the claim pending."""
    import asyncio

    from app.services.brokers.kis.domestic_attempt import (
        current_attempt,
        domestic_attempt,
    )

    async def p2(**kwargs):
        await kwargs["before_send"]()
        if dispatched:
            current_attempt().dispatched()
        raise asyncio.CancelledError

    nx.owner._p2_submit = p2
    with domestic_attempt() as attempt:
        with pytest.raises(asyncio.CancelledError):
            await nx.owner.submit(nx.intent, nx.request)
    assert len(nx.journal.claims) == 1
    assert [k for _, k, _ in nx.journal.appends] == [kind]
    assert attempt.revoked is (not dispatched)
