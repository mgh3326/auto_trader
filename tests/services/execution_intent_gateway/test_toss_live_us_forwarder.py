"""hk 8243: E1 toss_live US regular-session forwarder (fakes only)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.execution_intent_gateway import toss_live_us_forwarder as mod
from app.services.execution_intent_gateway.toss_live_us_forwarder import (
    ClaimRecord,
    TossLiveUsForwarder,
    TossUsOrder,
)

GATE_ON = {mod.TOSS_LIVE_US_GATE_ENV: "true"}
NOW = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)  # 11:00 ET, XNYS regular
REF = "acct-ref"


class MemoryJournal:
    def __init__(self) -> None:
        self.rows: dict[str, ClaimRecord] = {}
        self.fail_finish = False

    async def claim(self, record: ClaimRecord) -> tuple[ClaimRecord, bool]:
        if record.idempotency_key in self.rows:
            return self.rows[record.idempotency_key], False
        self.rows[record.idempotency_key] = record
        return record, True

    async def finish(self, record: ClaimRecord) -> None:
        if self.fail_finish:
            raise RuntimeError("db down")
        self.rows[record.idempotency_key] = record

    async def get(self, key: str) -> ClaimRecord | None:
        return self.rows.get(key)


class FakeBroker:
    def __init__(self, result: dict[str, Any] | None = None, *, call_hook=True):
        self.result = result
        self.call_hook = call_hook
        self.places: list[str] = []
        self.cancels: list[str] = []
        self.lookup: list[Any] = []
        self.ledger: list[str] = []
        self.journal: MemoryJournal | None = None
        self.claimed_before_send: list[bool] = []

    async def place(self, order, *, quantity, price, client_order_id, hook):
        if self.journal is not None:
            self.claimed_before_send.append(order.idempotency_key in self.journal.rows)
        if self.call_hook:
            await hook()
        self.places.append(client_order_id)
        if self.result is None:
            return {
                "success": True,
                "mutation_sent": True,
                "order_id": "ORD-1",
                "client_order_id": client_order_id,
                "ledger_id": 7,
            }
        return self.result

    async def cancel(self, order_id, *, hook):
        await hook()
        self.cancels.append(order_id)
        return {"success": True}

    async def orders_by_client_id(self, *, symbol, client_order_id, around):
        return self.lookup

    async def ensure_ledger(self, record, order_id):
        self.ledger.append(order_id)
        return True


def _order(**changes: Any) -> TossUsOrder:
    base = TossUsOrder(
        intent_id="intent-1",
        idempotency_key="key-1",
        strategy="strat",
        account="toss_live",
        account_ref=REF,
        symbol="AAPL",
        side="buy",
        order_type="limit",
        quantity=2,
        limit_price="190.25",
        expires_at=NOW + timedelta(hours=1),
    )
    return replace(base, **changes)


def _fwd(broker: FakeBroker, env=GATE_ON, *, session=True, clock=NOW):
    journal = MemoryJournal()
    broker.journal = journal
    fwd = TossLiveUsForwarder(
        journal=journal,
        broker=broker,
        environment=env,
        clock=lambda: clock,
        account_ref=lambda: REF,
        session_open=lambda _now: session,
        client_order_id=lambda o, q, p: f"cid-{o.idempotency_key}",
    )
    return fwd, journal


@pytest.mark.asyncio
@pytest.mark.parametrize("env", [{}, {mod.TOSS_LIVE_US_GATE_ENV: "1"}])
async def test_gate_off_no_broker_call(env):
    broker = FakeBroker()
    fwd, journal = _fwd(broker, env)
    answer = await fwd.submit(_order(), confirm=True)
    assert (answer.status, answer.reason) == ("refused", mod.GATE_DISABLED)
    assert broker.places == [] and journal.rows == {}
    cancel = await fwd.cancel(idempotency_key="c", target_key="key-1", confirm=True)
    assert cancel.reason == mod.GATE_DISABLED and broker.cancels == []


@pytest.mark.asyncio
async def test_confirm_required():
    broker = FakeBroker()
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(), confirm=False)
    assert answer.reason == mod.CONFIRM_REQUIRED and broker.places == []


@pytest.mark.asyncio
async def test_non_regular_session_refused_before_broker():
    broker = FakeBroker()
    fwd, journal = _fwd(broker, session=False)
    answer = await fwd.submit(_order(), confirm=True)
    assert (answer.status, answer.reason) == ("refused", mod.SESSION_UNSUPPORTED)
    assert broker.places == [] and journal.rows == {}


@pytest.mark.parametrize(
    ("when", "regular"),
    [
        (datetime(2026, 12, 3, 12, 0, tzinfo=UTC), False),  # 07:00 ET pre
        (datetime(2026, 12, 3, 16, 0, tzinfo=UTC), True),  # 11:00 ET regular
        (datetime(2026, 12, 3, 22, 0, tzinfo=UTC), False),  # 17:00 ET post
        (datetime(2026, 12, 4, 3, 0, tzinfo=UTC), False),  # 22:00 ET day market
        (datetime(2026, 12, 5, 16, 0, tzinfo=UTC), False),  # Saturday
    ],
)
def test_regular_session_classifier(when, regular):
    assert mod.regular_session_open(when) is regular


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"order_type": "market"}, mod.MARKET_ORDER_UNSUPPORTED),
        ({"order_amount": "500"}, mod.NOTIONAL_UNSUPPORTED),
        ({"quantity": "1.5"}, mod.FRACTIONAL_UNSUPPORTED),
        ({"quantity": 0}, mod.FRACTIONAL_UNSUPPORTED),
        ({"quantity": True}, mod.FRACTIONAL_UNSUPPORTED),
        ({"limit_price": "NaN"}, mod.PRICE_INVALID),
        ({"limit_price": None}, mod.PRICE_INVALID),
        ({"account": "kis_live"}, mod.ACCOUNT_UNSUPPORTED),
    ],
)
async def test_shape_refusals(changes, reason):
    broker = FakeBroker()
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(**changes), confirm=True)
    assert (answer.status, answer.reason) == ("refused", reason)
    assert broker.places == [] and journal.rows == {}


@pytest.mark.asyncio
async def test_account_mismatch_refused():
    broker = FakeBroker()
    fwd, _ = _fwd(broker)
    answer = await fwd.submit(_order(account_ref="other"), confirm=True)
    assert answer.reason == mod.ACCOUNT_MISMATCH and broker.places == []


@pytest.mark.asyncio
async def test_one_send_per_claim_and_replay_returns_first_answer():
    broker = FakeBroker()
    fwd, journal = _fwd(broker)
    first = await fwd.submit(_order(), confirm=True)
    assert (first.status, first.broker_order_id) == ("accepted", "ORD-1")
    assert broker.claimed_before_send == [True]
    second = await fwd.submit(_order(), confirm=True)
    assert second.replayed and second.status == "accepted"
    assert second.broker_order_id == "ORD-1"
    assert len(broker.places) == 1
    conflict = await fwd.submit(_order(quantity=3), confirm=True)
    assert conflict.status == "conflict" and len(broker.places) == 1


@pytest.mark.asyncio
async def test_hook_refuses_a_second_http_attempt():
    class Retrying(FakeBroker):
        async def place(self, order, *, quantity, price, client_order_id, hook):
            await hook()
            try:
                await hook()
            except PermissionError:
                return {"success": False, "mutation_sent": True, "order_id": None}
            raise AssertionError("second attempt allowed")

    broker = Retrying()
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(), confirm=True)
    assert answer.status == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"success": True, "mutation_sent": True, "order_id": "ORD-1"},  # no echo
        {
            "success": True,
            "mutation_sent": True,
            "order_id": "ORD-1",
            "client_order_id": "other",
        },
        {"success": True, "mutation_sent": True, "order_id": "bad id!"},
        {"success": False, "status_code": 503},
        {"unreadable": True},
    ],
)
async def test_ambiguous_response_is_uncertain_and_not_resent(result):
    broker = FakeBroker(result)
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(), confirm=True)
    assert answer.status == "uncertain"
    again = await fwd.submit(_order(), confirm=True)
    assert again.status == "uncertain" and again.replayed
    assert len(broker.places) == 1


@pytest.mark.asyncio
async def test_raised_send_after_edge_is_uncertain():
    class Raising(FakeBroker):
        async def place(self, order, *, quantity, price, client_order_id, hook):
            await hook()
            raise TimeoutError

    broker = Raising()
    fwd, journal = _fwd(broker)
    assert (await fwd.submit(_order(), confirm=True)).status == "uncertain"


@pytest.mark.asyncio
async def test_uncertain_resolved_only_by_client_order_id_lookup():
    broker = FakeBroker({"success": False, "status_code": 500})
    fwd, journal = _fwd(broker)
    await fwd.submit(_order(), confirm=True)
    broker.lookup = []
    assert (await fwd.resolve("key-1")).status == "uncertain"
    match = SimpleNamespace(
        order_id="ORD-9",
        client_order_id="cid-key-1",
        symbol="AAPL",
        side="BUY",
        order_type="LIMIT",
        price=Decimal("190.25"),
        quantity=Decimal("2"),
    )
    broker.lookup = [match, replace_ns(match, order_id="ORD-10")]
    assert (await fwd.resolve("key-1")).status == "uncertain"
    broker.lookup = [replace_ns(match, price=Decimal("191"))]
    assert (await fwd.resolve("key-1")).status == "uncertain"
    broker.lookup = [match]
    resolved = await fwd.resolve("key-1")
    assert (resolved.status, resolved.broker_order_id) == ("accepted", "ORD-9")
    assert broker.ledger == ["ORD-9"]
    assert len(broker.places) == 1


def replace_ns(ns: SimpleNamespace, **changes: Any) -> SimpleNamespace:
    return SimpleNamespace(**(vars(ns) | changes))


@pytest.mark.asyncio
async def test_refused_status_is_proven_not_sent():
    broker = FakeBroker({"success": False, "status_code": 422, "order_id": None})
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(), confirm=True)
    assert (answer.status, answer.reason) == ("not_sent", mod.BROKER_REJECTED)


@pytest.mark.asyncio
async def test_loss_guard_blocks_before_the_send_edge():
    """The Toss tool returns its guard refusal without calling the hook."""
    broker = FakeBroker(
        {"success": False, "error": "loss sell blocked"}, call_hook=False
    )
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(side="sell"), confirm=True)
    assert (answer.status, answer.reason) == ("not_sent", mod.LOWER_GUARD_REFUSED)
    assert journal.rows["key-1"].broker_order_id is None


@pytest.mark.asyncio
async def test_real_path_keeps_the_toss_guards(monkeypatch):
    """ToolTossBroker sends through _toss_place_order_impl with no guard bypass."""
    from app.mcp_server.tooling import orders_toss_variants as tv

    calls: dict[str, Any] = {}

    async def preview(**kwargs):
        calls["preview"] = kwargs
        return {
            "success": True,
            "approval_hash": "h",
            "payload_preview": {"clientOrderId": "cid"},
        }

    async def place(**kwargs):
        calls["place"] = kwargs
        return {"success": False, "error": "loss guard"}

    monkeypatch.setattr(tv, "toss_preview_order", preview)
    monkeypatch.setattr(tv, "_toss_place_order_impl", place)

    async def hook():
        raise AssertionError

    result = await mod.ToolTossBroker().place(
        _order(side="sell"),
        quantity=2,
        price=Decimal("190.25"),
        client_order_id="cid",
        hook=hook,
    )
    assert result == {"success": False, "error": "loss guard"}
    sent = calls["place"]
    assert sent["market"] == "us" and sent["order_type"] == "limit"
    assert sent["client_order_id_override"] == "cid"
    assert "exit_intent" not in sent and "order_amount" not in sent
    assert calls["preview"]["rung"] == "key-1"


@pytest.mark.asyncio
async def test_stopping_flag_blocks_unsent_submits():
    broker = FakeBroker()
    fwd, journal = _fwd(broker)
    fwd.begin_shutdown()
    answer = await fwd.submit(_order(), confirm=True)
    assert (answer.status, answer.reason) == ("refused", mod.STOPPING)
    assert broker.places == [] and journal.rows == {}


@pytest.mark.asyncio
async def test_stopping_between_claim_and_edge_is_not_sent():
    class Stopping(FakeBroker):
        async def place(self, order, *, quantity, price, client_order_id, hook):
            fwd.begin_shutdown()
            try:
                await hook()
            except PermissionError:
                return {"success": False, "mutation_sent": False}
            raise AssertionError("sent while stopping")

    broker = Stopping()
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(), confirm=True)
    assert (answer.status, answer.reason) == ("not_sent", mod.LOWER_GUARD_REFUSED)


@pytest.mark.asyncio
async def test_cancel_own_accepted_order_only():
    broker = FakeBroker()
    fwd, journal = _fwd(broker)
    missing = await fwd.cancel(idempotency_key="c0", target_key="nope", confirm=True)
    assert missing.reason == mod.TARGET_NOT_OWN
    await fwd.submit(_order(), confirm=True)
    ok = await fwd.cancel(idempotency_key="c1", target_key="key-1", confirm=True)
    assert (ok.status, ok.broker_order_id) == ("accepted", "ORD-1")
    again = await fwd.cancel(idempotency_key="c1", target_key="key-1", confirm=True)
    assert again.replayed and broker.cancels == ["ORD-1"]
    # a cancel row is not a submit target
    other = await fwd.cancel(idempotency_key="c2", target_key="c1", confirm=True)
    assert other.reason == mod.TARGET_NOT_OWN and broker.cancels == ["ORD-1"]


@pytest.mark.asyncio
async def test_cancel_of_uncertain_submit_refused():
    broker = FakeBroker({"success": False, "status_code": 500})
    fwd, journal = _fwd(broker)
    await fwd.submit(_order(), confirm=True)
    answer = await fwd.cancel(idempotency_key="c", target_key="key-1", confirm=True)
    assert answer.reason == mod.TARGET_NOT_OWN and broker.cancels == []


@pytest.mark.asyncio
async def test_amend_unsupported():
    fwd, _ = _fwd(FakeBroker())
    assert (await fwd.amend()).reason == mod.AMEND_UNSUPPORTED


@pytest.mark.asyncio
async def test_outcome_not_recorded_stays_sending():
    broker = FakeBroker()
    fwd, journal = _fwd(broker)
    journal.fail_finish = True
    answer = await fwd.submit(_order(), confirm=True)
    assert answer.status == "sending"
    again = await fwd.submit(_order(), confirm=True)
    assert again.status == "sending" and len(broker.places) == 1


def test_classify_accepts_only_with_matching_echo():
    ok = {"mutation_sent": True, "order_id": "A1", "client_order_id": "c"}
    assert mod.classify_submit(ok, hook_attempts=1, hook_passed=True, cid="c")[0] == (
        "accepted"
    )
    assert (
        mod.classify_submit(ok, hook_attempts=2, hook_passed=True, cid="c")[0]
        == "uncertain"
    )


@pytest.mark.asyncio
async def test_accepted_without_ledger_row_is_repaired_or_uncertain():
    result = {
        "success": False,
        "mutation_sent": True,
        "order_id": "ORD-1",
        "client_order_id": "cid-key-1",
    }
    broker = FakeBroker(result)
    fwd, journal = _fwd(broker)
    answer = await fwd.submit(_order(), confirm=True)
    assert (answer.status, broker.ledger) == ("accepted", ["ORD-1"])

    class NoLedger(FakeBroker):
        async def ensure_ledger(self, record, order_id):
            raise RuntimeError("db down")

    broker2 = NoLedger(result)
    fwd2, _ = _fwd(broker2)
    assert (await fwd2.submit(_order(), confirm=True)).status == "uncertain"
    assert len(broker2.places) == 1


@pytest.mark.parametrize("price", ["150.50", "150.00", "150.5", "150"])
def test_client_order_id_matches_the_toss_preview_derivation(price):
    from app.mcp_server.tooling.orders_toss_variants import _stringify_decimal
    from app.mcp_server.tooling.toss_approval import (
        build_canonical_payload,
        derive_client_order_id,
    )

    order = _order(limit_price=price)
    at = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
    tool = derive_client_order_id(
        build_canonical_payload(
            market="us",
            symbol="AAPL",
            side="buy",
            order_type="limit",
            time_in_force="DAY",
            quantity=_stringify_decimal(Decimal("2")),
            price=_stringify_decimal(Decimal(price)),
            order_amount=None,
        ),
        market="us",
        now=at,
        rung="key-1",
    )
    import unittest.mock as um

    with um.patch.object(mod, "datetime") as dt:
        dt.now.return_value = at
        ours = mod._client_order_id(order, 2, Decimal(price))
    assert ours == tool
    assert mod._digest(order) == mod._digest(
        _order(limit_price=Decimal(price).normalize())
    )
