"""hk 8463: the toss_live gateway forwarder, with no network and no database."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.schemas.execution_intent import CancelChild, SubmitChild
from app.services.brokers.kis.pre_send import PreSendFreshnessError
from app.services.brokers.toss.market_calendar import (
    TossMarketCalendar,
    TossSessionWindow,
    TossUsMarketDay,
)
from app.services.execution_intent_gateway import live_authority
from app.services.execution_intent_gateway import (
    toss_live_gateway_forwarder as module,
)
from app.services.execution_intent_gateway.decisions import ChildState
from app.services.execution_intent_gateway.live_authority import (
    TOSS_LIVE_US_ENABLED_ENV,
    TOSS_LIVE_US_SESSIONS_ENV,
    toss_live_us_extended_sessions,
)
from app.services.kis_mock_runner.control import KillMode, KillSwitchState
from tests.services.execution_intent_gateway.support import (
    MemoryGatewayStore,
    intent_snapshot,
)

KST = module.KST
# 2026-12-03 (Thu, EST): regular 14:30-21:00 UTC; Toss pre 09:00-14:30 UTC,
# Toss after 21:00-01:00 UTC (as the calendar below says).
REGULAR = datetime(2026, 12, 3, 16, 0, tzinfo=UTC)
PRE = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
POST = datetime(2026, 12, 3, 22, 0, tzinfo=UTC)
DAY_MARKET = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
REF = "ref-toss"


def _w(start: datetime, end: datetime) -> TossSessionWindow:
    return TossSessionWindow(start=start.astimezone(KST), end=end.astimezone(KST))


CALENDAR = TossMarketCalendar(
    market="us",
    days=(
        TossUsMarketDay(
            date=datetime(2026, 12, 3).date(),
            day_market=_w(
                datetime(2026, 12, 3, 1, 0, tzinfo=UTC),
                datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
            ),
            pre_market=_w(
                datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
                datetime(2026, 12, 3, 14, 30, tzinfo=UTC),
            ),
            regular_market=_w(
                datetime(2026, 12, 3, 14, 30, tzinfo=UTC),
                datetime(2026, 12, 3, 21, 0, tzinfo=UTC),
            ),
            after_market=_w(
                datetime(2026, 12, 3, 21, 0, tzinfo=UTC),
                datetime(2026, 12, 4, 1, 0, tzinfo=UTC),
            ),
        ),
    ),
)


def toss_intent(**changes):
    values = {
        "account": "toss_live",
        "venue": "us",
        "symbol": "AAPL",
        "schema_version": 3,
        "level_plan_id": 1,
        "plan_version": 7,
        "plan_venue": "US",
        "plan_account_ref": REF,
        "strategy": "level_plan.v1",
        "max_quantity": 5,
        "max_notional_krw": 100_000,
        "limit_price_krw": 20_000,
        "max_position_after": 5,
        "expires_at": datetime(2026, 12, 4, 1, 0, tzinfo=UTC),
    }
    return intent_snapshot(**{**values, **changes})


class FakeSession:
    async def execute(self, *args, **kwargs):
        return None

    async def rollback(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


@dataclass
class Authority:
    live: bool = True
    edge_live: bool | None = None
    latest_version: int | None = 7
    lock_owned: bool = True
    edge_reads: int = 0


class FakeReader:
    def __init__(self, authority: Authority, prove: bool) -> None:
        self.authority = authority
        self.prove = prove

    async def send_lock_still_owned(self, strategy, *, plan_symbol, plan_market):
        assert plan_market == "us" and plan_symbol == "AAPL"
        return self.authority.lock_owned


class FakeKill:
    def __init__(self, mode=KillMode.ACTIVE, send_mode=None) -> None:
        self.mode = mode
        self.send_mode = send_mode or mode
        self.accounts: list[str] = []

    async def read(self):
        return KillSwitchState(mode=self.mode, reason="t", updated_by="t")

    async def read_for_send(self, session, *, account):
        self.accounts.append(account)
        return KillSwitchState(mode=self.send_mode, reason="t", updated_by="t")


@dataclass
class FakeTossBroker:
    """Calls the hook like the Toss client: right before its one HTTP POST."""

    result: dict[str, Any] = field(
        default_factory=lambda: {
            "success": True,
            "mutation_sent": True,
            "order_id": "T-100",
            "client_order_id": "CID-1",
            "ledger_id": 9,
        }
    )
    preview_ok: bool = True
    retry: bool = False
    raises: BaseException | None = None
    posts: int = 0
    calls: list[dict[str, Any]] = field(default_factory=list)
    cancels: list[str] = field(default_factory=list)

    async def place(self, order, *, quantity, price, client_order_id, hook):
        self.calls.append(
            {"quantity": quantity, "price": price, "cid": client_order_id}
        )
        if not self.preview_ok:
            return {"success": False, "reason": "toss_preview_rejected"}
        await hook()
        self.posts += 1
        if self.retry:
            await hook()
            self.posts += 1
        if self.raises is not None:
            raise self.raises
        return dict(self.result)

    async def cancel(self, order_id, *, hook):
        await hook()
        self.cancels.append(order_id)
        return {"success": True}


@pytest.fixture
def authority(monkeypatch):
    state = Authority()

    async def check(reader, *, strategy, market):
        assert market == "us"
        if isinstance(reader, FakeReader) and reader.prove:
            state.edge_reads += 1
            return state.live if state.edge_live is None else state.edge_live
        return state.live

    async def arm(*args, **kwargs):
        return True

    async def latest(session, *, market, symbol):
        assert market == "us"
        return state.latest_version

    monkeypatch.setattr(module, "check_live_strategy", check)
    monkeypatch.setattr(module, "arm_transaction_timeouts", arm)
    monkeypatch.setattr(
        module,
        "SqlStrategyReader",
        lambda session, prove_send_lock=False: FakeReader(state, prove_send_lock),
    )
    from app.services.execution_intent_gateway import level_plan_source

    monkeypatch.setattr(level_plan_source, "latest_level_plan_version", latest)

    def regular(now):
        if CALENDAR.days[0].regular_market.contains(now):
            return "regular", CALENDAR.days[0].regular_market.end
        return None

    monkeypatch.setattr(module, "_regular_window", regular)
    return state


def make(
    *,
    now=REGULAR,
    env=None,
    kill=None,
    broker=None,
    calendar=CALENDAR,
    store=None,
    clock=None,
):
    environment = {TOSS_LIVE_US_ENABLED_ENV: "true", **(env or {})}

    async def read_calendar(market, day):
        return calendar

    broker = broker or FakeTossBroker()
    forwarder = module.TossLiveGatewayForwarder(
        session_factory=FakeSession,
        kill_switch=kill or FakeKill(),
        journal=store or MemoryGatewayStore(),
        environment=environment,
        clock=clock or (lambda: now),
        account_ref=lambda: REF,
        broker=broker,
        calendar=read_calendar,
        client_order_id=lambda order, quantity, price: "CID-1",
    )
    return forwarder, broker


def child(quantity=1, cents=20_000, key="toss-child-1"):
    intent = toss_intent()
    return intent, SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=key,
        quantity=quantity,
        limit_price_krw=cents,
    )


# ------------------------------------------------------------------ env


@pytest.mark.parametrize(
    ("raw", "sessions"),
    [
        (None, frozenset()),
        ("", frozenset()),
        ("pre", frozenset({"pre"})),
        ("post", frozenset({"post"})),
        ("pre,post", frozenset({"pre", "post"})),
        (" pre , post ", frozenset({"pre", "post"})),
        ("pre,day", frozenset()),
        ("day", frozenset()),
        ("regular", frozenset()),
        ("PRE", frozenset()),
        ("pre,,post", frozenset()),
    ],
)
def test_extended_session_allowlist_is_closed(raw, sessions):
    env = {} if raw is None else {TOSS_LIVE_US_SESSIONS_ENV: raw}
    assert toss_live_us_extended_sessions(env) == sessions


def test_the_switch_names_are_the_forwarders():
    assert live_authority.TOSS_LIVE_US_ENABLED_ENV == (
        "EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED"
    )
    assert TOSS_LIVE_US_SESSIONS_ENV == "EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS"


# ------------------------------------------------------------------ submit


@pytest.mark.asyncio
async def test_regular_submit_sends_once_in_usd_and_is_accepted(authority):
    forwarder, broker = make()
    kill = forwarder.kill_switch
    intent, request = child(quantity=2)
    result = await forwarder.submit(intent, request)
    assert result.accepted and result.broker_order_id == "T-100"
    assert result.result["session"] == "regular"
    assert broker.posts == 1
    assert broker.calls[0]["price"] == Decimal("200.00")
    assert broker.calls[0]["quantity"] == 2
    assert kill.accounts == ["toss_live_us"]
    assert authority.edge_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "env", "expected"),
    [
        (PRE, {}, "session_closed"),
        (POST, {}, "session_closed"),
        (PRE, {TOSS_LIVE_US_SESSIONS_ENV: "post"}, "session_closed"),
        (POST, {TOSS_LIVE_US_SESSIONS_ENV: "pre"}, "session_closed"),
        (DAY_MARKET, {TOSS_LIVE_US_SESSIONS_ENV: "pre,post"}, "session_closed"),
        (PRE, {TOSS_LIVE_US_SESSIONS_ENV: "pre,day"}, "session_closed"),
        (PRE, {TOSS_LIVE_US_SESSIONS_ENV: "pre"}, None),
        (POST, {TOSS_LIVE_US_SESSIONS_ENV: "post"}, None),
        (POST, {TOSS_LIVE_US_SESSIONS_ENV: "pre,post"}, None),
    ],
    ids=[
        "pre-default",
        "post-default",
        "pre-only-post-open",
        "post-only-pre-open",
        "day-never",
        "invalid-list",
        "pre-open",
        "post-open",
        "both-open",
    ],
)
async def test_extended_sessions_open_only_by_allowlist(authority, now, env, expected):
    forwarder, broker = make(now=now, env=env)
    intent, request = child()
    result = await forwarder.submit(intent, request)
    if expected is None:
        assert result.accepted
        assert result.result["session"] in ("pre", "post")
        assert broker.posts == 1
    else:
        assert result.not_sent_reason == expected
        assert broker.calls == [] and broker.posts == 0


@pytest.mark.asyncio
async def test_unreadable_toss_calendar_refuses_extended_session(authority):
    forwarder, broker = make(
        now=POST, env={TOSS_LIVE_US_SESSIONS_ENV: "post"}, calendar=None
    )
    intent, request = child()
    result = await forwarder.submit(intent, request)
    assert result.not_sent_reason == "session_closed" and broker.calls == []


@pytest.mark.asyncio
async def test_session_ending_between_preview_and_post_refuses_at_the_edge(authority):
    times = iter([POST, POST, datetime(2026, 12, 4, 1, 0, tzinfo=UTC)])
    last = {"now": POST}

    def clock():
        last["now"] = next(times, last["now"])
        return last["now"]

    forwarder, broker = make(env={TOSS_LIVE_US_SESSIONS_ENV: "post"}, clock=clock)
    intent, request = child()
    result = await forwarder.submit(intent, request)
    assert result.not_sent_reason == "session_closed"
    assert broker.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"env": {TOSS_LIVE_US_ENABLED_ENV: "false"}}, "toss_live_us_disabled"),
        ({"kill": FakeKill(KillMode.GLOBAL_FREEZE)}, "submissions_killed"),
    ],
)
async def test_preflight_refusals_touch_no_broker(authority, change, expected):
    forwarder, broker = make(**change)
    intent, request = child()
    result = await forwarder.submit(intent, request)
    assert result.not_sent_reason == expected
    assert broker.calls == []


@pytest.mark.asyncio
async def test_strategy_not_live_and_account_mismatch_touch_no_broker(authority):
    authority.live = False
    forwarder, broker = make()
    intent, request = child()
    assert (await forwarder.submit(intent, request)).not_sent_reason == (
        "strategy_not_live"
    )
    authority.live = True
    forwarder.account_ref = lambda: "another-account"
    assert (await forwarder.submit(intent, request)).not_sent_reason == (
        "account_mismatch"
    )
    assert broker.calls == []


@pytest.mark.asyncio
async def test_stage_one_and_venue_are_checked_first(authority):
    forwarder, broker = make()
    intent, request = child(quantity=8, cents=20_000)  # 1,600 USD
    assert (await forwarder.submit(intent, request)).not_sent_reason == (
        "stage_one_cap_exceeded"
    )
    kr = toss_intent(venue="krx", plan_venue="KRX")
    assert (await forwarder.submit(kr, request)).not_sent_reason == (
        "venue_unavailable"
    )
    assert broker.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (lambda a, k: setattr(a, "edge_live", False), "strategy_not_live"),
        (lambda a, k: setattr(a, "latest_version", 8), "plan_version_stale"),
        (lambda a, k: setattr(a, "lock_owned", False), "strategy_unavailable"),
        (
            lambda a, k: setattr(k, "send_mode", KillMode.GLOBAL_FREEZE),
            "submissions_killed",
        ),
    ],
    ids=["registry-paused", "plan-moved", "lock-lost", "killed-at-edge"],
)
async def test_edge_refusals_send_nothing(authority, setup, expected):
    kill = FakeKill()
    forwarder, broker = make(kill=kill)
    setup(authority, kill)
    intent, request = child()
    result = await forwarder.submit(intent, request)
    assert result.not_sent_reason == expected
    assert broker.posts == 0 and len(broker.calls) == 1


@pytest.mark.asyncio
async def test_a_second_http_attempt_is_refused_and_uncertain(authority):
    forwarder, broker = make(broker=FakeTossBroker(retry=True))
    intent, request = child()
    with pytest.raises(PreSendFreshnessError):
        await forwarder.broker.place(
            None,
            quantity=1,
            price=Decimal(1),
            client_order_id="x",
            hook=module._EdgeGate(
                forwarder, intent, ("regular", REGULAR + timedelta(hours=1))
            ),
        )
    broker.posts = 0
    result = await forwarder.submit(intent, request)
    assert not result.accepted and result.not_sent_reason is None
    assert broker.posts == 1


@pytest.mark.asyncio
async def test_preview_refusal_is_not_sent(authority):
    forwarder, broker = make(broker=FakeTossBroker(preview_ok=False))
    intent, request = child()
    result = await forwarder.submit(intent, request)
    assert result.not_sent_reason == "lower_guard_refused" and broker.posts == 0


@pytest.mark.asyncio
async def test_exception_after_post_is_uncertain(authority):
    forwarder, broker = make(broker=FakeTossBroker(raises=TimeoutError()))
    intent, request = child()
    result = await forwarder.submit(intent, request)
    assert not result.accepted and result.not_sent_reason is None
    assert result.broker_order_id is None


@pytest.mark.asyncio
async def test_broker_refusal_proves_not_sent(authority):
    broker = FakeTossBroker(
        result={"success": False, "mutation_sent": True, "status_code": 422}
    )
    forwarder, _ = make(broker=broker)
    intent, request = child()
    assert (await forwarder.submit(intent, request)).not_sent_reason == (
        "broker_rejected"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {
            "success": True,
            "mutation_sent": True,
            "order_id": "T-1",
            "client_order_id": "OTHER",
        },
        {
            "success": True,
            "mutation_sent": True,
            "order_id": None,
            "client_order_id": "CID-1",
        },
    ],
    ids=["cid-echo-mismatch", "no-order-id"],
)
async def test_unproven_acceptance_is_uncertain(authority, result):
    forwarder, _ = make(broker=FakeTossBroker(result=result))
    intent, request = child()
    forwarded = await forwarder.submit(intent, request)
    assert not forwarded.accepted and forwarded.not_sent_reason is None


@pytest.mark.asyncio
async def test_missing_ledger_row_keeps_the_order_id_but_not_acceptance(authority):
    result = {
        "success": False,
        "mutation_sent": True,
        "order_id": "T-9",
        "client_order_id": "CID-1",
    }
    forwarder, _ = make(broker=FakeTossBroker(result=result))
    intent, request = child()
    forwarded = await forwarder.submit(intent, request)
    assert not forwarded.accepted and forwarded.broker_order_id == "T-9"
    assert forwarded.result["ledger_missing"] is True


@pytest.mark.asyncio
async def test_amend_is_refused(authority):
    forwarder, broker = make()
    intent, _ = child()
    result = await forwarder.amend(intent, None, broker_order_id="T-1")
    assert result.not_sent_reason == "lower_guard_refused" and broker.calls == []


# ------------------------------------------------------------------ cancel


class JournalStore(MemoryGatewayStore):
    def __init__(self, intent, children):
        super().__init__(intent)
        self.children = list(children)

    async def read_intent_journal(self, intent_id):
        from types import SimpleNamespace

        return SimpleNamespace(intent=self.intents[intent_id], children=self.children)


def _accepted(key="toss-child-1", order_id="T-100", state=ChildState.ACCEPTED):
    from types import SimpleNamespace

    return SimpleNamespace(
        idempotency_key=key, action="submit", state=state, broker_order_id=order_id
    )


def _cancel(intent, target="toss-child-1"):
    return CancelChild(
        action="cancel",
        intent_id=intent.intent_id,
        idempotency_key="toss-cancel-1",
        target_idempotency_key=target,
    )


@pytest.mark.asyncio
async def test_cancel_own_accepted_order_at_any_hour(authority):
    intent = toss_intent()
    store = JournalStore(intent, [_accepted()])
    forwarder, broker = make(now=PRE, store=store)
    result = await forwarder.cancel(intent, _cancel(intent), broker_order_id="T-100")
    assert result.accepted and broker.cancels == ["T-100"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "children",
    [[], [_accepted(order_id="T-999")], [_accepted(state=ChildState.UNCERTAIN)]],
    ids=["unknown", "other-order", "not-accepted"],
)
async def test_cancel_refuses_anything_but_its_own_accepted_order(authority, children):
    intent = toss_intent()
    forwarder, broker = make(store=JournalStore(intent, children))
    result = await forwarder.cancel(intent, _cancel(intent), broker_order_id="T-100")
    assert result.not_sent_reason == "lower_guard_refused" and broker.cancels == []


@pytest.mark.asyncio
async def test_cancel_needs_the_switch(authority):
    intent = toss_intent()
    forwarder, broker = make(
        env={TOSS_LIVE_US_ENABLED_ENV: "false"},
        store=JournalStore(intent, [_accepted()]),
    )
    result = await forwarder.cancel(intent, _cancel(intent), broker_order_id="T-100")
    assert result.not_sent_reason == "toss_live_us_disabled" and broker.cancels == []


# ------------------------------------------------------------------ issuer bound


@pytest.mark.parametrize(
    ("raw", "extra"),
    [
        (None, timedelta(0)),
        ("pre", timedelta(0)),
        ("post", timedelta(hours=4)),
        ("pre,post", timedelta(hours=4)),
        ("post,day", timedelta(0)),
    ],
)
def test_issuer_bound_reaches_the_after_hours_only_when_post_is_listed(raw, extra):
    from app.services.execution_intent_gateway import level_plan_issuer as issuer

    day = datetime(2026, 12, 3).date()
    env = {} if raw is None else {TOSS_LIVE_US_SESSIONS_ENV: raw}
    status, close = issuer.toss_live_session_close(day, env)
    base_status, base_close = issuer.us_session_close(day)
    assert status == base_status == "open"
    assert close == base_close + extra


def test_issuer_bound_keeps_a_closed_day_closed():
    from app.services.execution_intent_gateway import level_plan_issuer as issuer

    saturday = datetime(2026, 12, 5).date()
    env = {TOSS_LIVE_US_SESSIONS_ENV: "post"}
    assert issuer.toss_live_session_close(saturday, env)[1] is None


def test_toss_issue_uses_the_env_bound(monkeypatch):
    from app.services.execution_intent_gateway import level_plan_issuer as issuer

    day = datetime(2026, 12, 3).date()
    monkeypatch.setenv(TOSS_LIVE_US_SESSIONS_ENV, "post")
    _, close = issuer.session_close_for(
        issuer.TOSS_LIVE_ACCOUNT, day, issuer.krx_session_close
    )
    assert close == issuer.us_session_close(day)[1] + timedelta(hours=4)
    monkeypatch.delenv(TOSS_LIVE_US_SESSIONS_ENV)
    _, close = issuer.session_close_for(
        issuer.TOSS_LIVE_ACCOUNT, day, issuer.krx_session_close
    )
    assert close == issuer.us_session_close(day)[1]
