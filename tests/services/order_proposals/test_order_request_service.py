"""hk 8471: preview and create order requests from stored level plan rows.

No database and no broker: the real plan reader, row mapping, order shaping and
live publication run over a fake session and a fake proposal service; every
broker surface is trapped.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from app.services.order_proposals import dispatch as dispatch_module
from app.services.order_proposals import revalidation as revalidation_module
from app.services.order_proposals.approval_message import ApprovalDispatchMessages
from app.services.order_proposals.approval_window import (
    ApprovalWindowCode,
    ApprovalWindowDecision,
)
from app.services.order_proposals.errors import OrderProposalError
from app.services.order_requests import service
from app.services.order_requests.vocabulary import (
    REMEDY_US_REGISTRY,
    REMEDY_WATCHLIST,
    OrderRequestRefused,
)
from app.services.trading_policy_service import load_trading_policy
from tests.services.order_proposals.order_request_support import (
    EMAIL,
    EXPIRY,
    KR_BUY_ID,
    KR_MOCK_ID,
    KR_REDUCE_ID,
    NOW,
    PROPOSAL_ID,
    STRATEGY,
    UPBIT_ID,
    US_MOCK_ID,
    US_REDUCE_ID,
    FakeDb,
    FakeStore,
    MockSendSpy,
    Spy,
    command,
    make_deps,
    plan_row,
    quote_bar,
    us_row,
)
from tests.services.order_proposals.test_board_approval_channel import (
    _factory,
    _FakeService,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _cost(notional: str, market: str) -> str:
    bps = load_trading_policy().order_proposals.auto_approve.round_trip_cost_bps
    amount = Decimal(notional) * Decimal(str(bps[market])) / Decimal(10_000)
    return format(amount.normalize(), "f")


async def test_preview_of_a_kr_live_plan() -> None:
    db = FakeDb(quote=quote_bar())
    store = FakeStore()
    deps = make_deps(db, store=store)

    body = await service.preview(db, plan_id=KR_BUY_ID, account="kis_live", deps=deps)

    assert body["plan"]["market"] == "kr"
    assert body["plan"]["plan_version"] == 3
    assert body["account"] == "kis_live"
    assert body["account_type"] == "live"
    assert body["refusal"] is None
    order = body["order"]
    assert order["market"] == "kr"
    assert order["session"] == "krx_regular"
    assert order["venue"] == "KRX"
    assert order["side"] == "buy"
    assert order["order_type"] == "limit"
    assert order["limit_price"] == "70000"
    assert order["quantity"] == "10"
    assert order["notional"] == "700000"
    assert order["expiry"] == EXPIRY.isoformat()
    assert order["invalidation_price"] == "66000"
    assert order["strategy"] == STRATEGY
    cost = order["estimated_cost"]
    assert cost["basis"] == "estimated"
    assert cost["amount"] == _cost("700000", "kr")
    assert cost["currency"] == "KRW"
    assert cost["policy_content_hash"]
    quote = body["quote"]
    assert quote["price"] == "70200"
    assert quote["first_received_at"] == (NOW - timedelta(seconds=55)).isoformat()
    assert quote["venue"] == "KRX"
    assert body["quote_reason"] is None
    allowed = {item["account"]: item["refusal"] for item in body["accounts"]}
    assert allowed == {
        "kis_live": None,
        "toss_live": None,
        "kis_mock": None,
        "kiwoom_mock": None,
    }


async def test_preview_of_an_upbit_accumulation_plan() -> None:
    db = FakeDb()
    row = db.rows[UPBIT_ID]
    row.rationale_codes = ["swing_support", "budget_watchlist", "operator_accumulation"]
    row.buy_limit_price = row.price_lower
    row.buy_max_price = row.price_upper
    row.trigger_params = {"price": "100000000"}
    row.scoring_board = "sell"
    row.scoring_rank = None
    row.scoring_score = None

    body = await service.preview(
        db, plan_id=UPBIT_ID, account="upbit", deps=make_deps(db)
    )

    assert body["refusal"] is None
    order = body["order"]
    assert (order["side"], order["leg"]) == ("buy", "entry")
    assert (order["limit_price"], order["quantity"]) == ("100000000", "0.001")


async def test_preview_of_a_us_mock_plan() -> None:
    db = FakeDb(quote=None)
    body = await service.preview(
        db, plan_id=US_MOCK_ID, account="alpaca_paper", deps=make_deps(db)
    )

    assert body["plan"]["mock_only"] is True
    assert body["account_type"] == "mock"
    assert body["refusal"] is None
    order = body["order"]
    assert (order["market"], order["session"], order["venue"]) == (
        "us",
        "us_regular",
        "US",
    )
    assert (order["limit_price"], order["quantity"]) == ("190", "3")
    assert order["quote_currency"] == "USD"
    assert order["estimated_cost"]["amount"] == _cost("570", "us")
    assert body["quote"] is None
    assert body["quote_reason"] == "no_recent_stored_quote"
    refusals = {item["account"]: item["refusal"] for item in body["accounts"]}
    assert refusals["alpaca_paper"] is None
    assert refusals["kiwoom_mock_us"] is None
    for live in ("kis_live", "toss_live"):
        assert refusals[live] == {
            "error": "plan_mock_only",
            "remedies": [REMEDY_WATCHLIST, REMEDY_US_REGISTRY],
        }


async def test_preview_of_a_reduce_plan_is_the_take_profit_sell() -> None:
    db = FakeDb()
    body = await service.preview(
        db, plan_id=KR_REDUCE_ID, account=None, deps=make_deps(db)
    )

    order = body["order"]
    assert (order["side"], order["leg"]) == ("sell", "take_profit")
    assert order["limit_price"] == "76000"
    assert order["quantity"] == "5"
    assert order["stop_price"] == "67000"


async def test_preview_writes_nothing() -> None:
    db = FakeDb(quote=quote_bar())
    store, create_proposal, publish, mock_send = (
        FakeStore(),
        Spy(PROPOSAL_ID),
        Spy(("pending_operator_approval", {})),
        MockSendSpy(),
    )
    deps = make_deps(
        db,
        store=store,
        create_proposal=create_proposal,
        publish=publish,
        mock_send=mock_send,
    )

    for plan_id in (KR_BUY_ID, US_MOCK_ID, KR_REDUCE_ID, UPBIT_ID):
        await service.preview(db, plan_id=plan_id, account=None, deps=deps)

    assert db.commits == 0
    assert all(sql.startswith("SELECT") for sql in db.statements)
    assert store.writes == [] and store.locked == []
    assert create_proposal.calls == [] and publish.calls == []
    assert mock_send.entered == []


async def test_preview_of_a_missing_plan_is_refused() -> None:
    db = FakeDb()
    with pytest.raises(OrderRequestRefused) as caught:
        await service.preview(db, plan_id=999, account=None, deps=make_deps(db))
    assert caught.value.code == "plan_not_found"


# ------------------------------------------------------------------ create ---


@pytest.fixture
def broker_traps(monkeypatch):
    calls: list[str] = []

    def trap(name):
        async def spy(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"broker surface reached: {name}")

        return spy

    from app.mcp_server.tooling import order_execution

    monkeypatch.setattr(order_execution, "_place_order_impl", trap("place_order"))
    monkeypatch.setattr(
        revalidation_module, "revalidate_and_submit", trap("revalidate_and_submit")
    )
    monkeypatch.setattr(dispatch_module, "dispatch_proposal", trap("auto_dispatch"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", trap("http"))
    return calls


@pytest.fixture
def fake_publication(monkeypatch):
    """The real ``send_proposal_for_approval`` over a fake proposal service."""
    _FakeService.instances = []
    _FakeService.channel = "board"

    async def window(*args, **kwargs):
        return ApprovalWindowDecision(
            code=ApprovalWindowCode.ALLOW,
            observed_at=NOW,
            valid_until=NOW + timedelta(hours=5),
            policy_stamp="stamp-1",
            market="equity_kr",
            account_mode="kis_live",
            action="place",
            order_type="limit",
            evidence=None,
            detail=None,
        )

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(dispatch_module, "OrderProposalsService", _FakeService)
    monkeypatch.setattr(dispatch_module, "evaluate_approval_window_boundary", window)
    monkeypatch.setattr(dispatch_module, "_exit_handoff_card_refusal", nothing)
    monkeypatch.setattr(dispatch_module, "_resolve_card_display_name", nothing)
    monkeypatch.setattr(dispatch_module, "_register_and_publish_batch_summary", nothing)
    monkeypatch.setattr(
        dispatch_module,
        "build_approval_dispatch_messages",
        lambda **kwargs: ApprovalDispatchMessages(
            context_messages=(),
            approval_text="card",
            inline_keyboard={"inline_keyboard": []},
            payload_chars=4,
        ),
    )
    real = dispatch_module.send_proposal_for_approval

    async def with_fake_sessions(proposal_id, **kwargs):
        return await real(proposal_id, service_factory=_factory, **kwargs)

    monkeypatch.setattr(
        dispatch_module, "send_proposal_for_approval", with_fake_sessions
    )


async def test_live_create_makes_one_board_proposal_and_calls_no_broker(
    broker_traps, fake_publication
) -> None:
    db, store, create_proposal = FakeDb(), FakeStore(), Spy(PROPOSAL_ID)
    deps = make_deps(
        db, store=store, create_proposal=create_proposal, publish=service._publish
    )

    body = await service.create(command(KR_BUY_ID, "kis_live"), deps=deps)

    assert broker_traps == []
    ((_, kwargs),) = create_proposal.calls
    assert kwargs["approval_channel"] == "board"
    assert (kwargs["account_mode"], kwargs["market"]) == ("kis_live", "equity_kr")
    assert (kwargs["side"], kwargs["order_type"]) == ("buy", "limit")
    assert kwargs["strategy"] == STRATEGY
    assert kwargs["proposer"] == f"board:{EMAIL}"
    assert kwargs["thesis"]
    (rung,) = kwargs["rungs"]
    assert (rung.quantity, rung.limit_price, rung.notional) == (
        Decimal("10"),
        Decimal("70000"),
        None,
    )
    # Never past the proposal default (next KST midnight), before the plan expiry.
    assert kwargs["valid_until"] == NOW.replace(day=8, hour=0)
    assert kwargs["source_asof"]["order_request"]["plan_id"] == KR_BUY_ID
    # The board channel published the binding on the web dispatch channel.
    dispatched = [name for s in _FakeService.instances for name, _ in s.calls]
    assert dispatched == ["set_nonce", "start", "finish_web"]
    assert body["outcome"] == "pending_operator_approval"
    assert body["success"] is True and body["replayed"] is False
    assert body["proposal_id"] == str(PROPOSAL_ID)
    assert body["approval_channel"] == "board"
    assert store.writes == [
        ("request", "req-00000001"),
        ("result", "req-00000001"),
    ]
    stored = store.requests["req-00000001"]
    assert stored.requested_by == f"board:{EMAIL}"
    assert (stored.account_type, stored.mock_ref) == ("live", None)


@pytest.mark.parametrize(
    ("plan_id", "account", "market"),
    [(KR_BUY_ID, "toss_live", "equity_kr"), (UPBIT_ID, "upbit", "crypto")],
)
async def test_live_create_maps_the_proposal_market(plan_id, account, market) -> None:
    db, create_proposal = FakeDb(), Spy(PROPOSAL_ID)
    deps = make_deps(db, create_proposal=create_proposal)

    await service.create(command(plan_id, account), deps=deps)

    ((_, kwargs),) = create_proposal.calls
    assert (kwargs["account_mode"], kwargs["market"]) == (account, market)


async def test_mock_create_sends_once_with_attribution_after_the_claim() -> None:
    db, store, create_proposal = FakeDb(), FakeStore(), Spy(PROPOSAL_ID)
    seen_at_send: list[list] = []

    class Send(MockSendSpy):
        @contextlib.asynccontextmanager
        async def __call__(self, account, order, *, mock_ref, request_id):
            async with super().__call__(
                account, order, mock_ref=mock_ref, request_id=request_id
            ) as inner:

                async def send():
                    seen_at_send.append(list(store.writes))
                    return await inner()

                yield send

    mock_send = Send(("accepted", {"client_order_id": "x"}))
    deps = make_deps(
        db, store=store, create_proposal=create_proposal, mock_send=mock_send
    )

    body = await service.create(command(US_MOCK_ID, "alpaca_paper"), deps=deps)

    assert mock_send.sends == 1
    (entry,) = mock_send.entered
    assert entry["order"].strategy == STRATEGY
    assert entry["mock_ref"].startswith("orq-") and len(entry["mock_ref"]) == 36
    assert seen_at_send == [[("request", "req-00000001")]]
    assert db.commits >= 1
    assert create_proposal.calls == []
    assert body["outcome"] == "accepted"
    assert body["proposal_id"] is None and body["approval_channel"] is None
    assert body["mock_ref"] == entry["mock_ref"]
    assert store.results["req-00000001"][0:2] == ("mock_send", "accepted")


async def test_mock_only_plan_is_allowed_on_a_mock_account() -> None:
    db, mock_send = FakeDb(), MockSendSpy()
    body = await service.create(
        command(KR_MOCK_ID, "kis_mock"), deps=make_deps(db, mock_send=mock_send)
    )
    assert body["outcome"] == "accepted" and mock_send.sends == 1


@pytest.mark.parametrize(
    ("plan_id", "account"), [(KR_BUY_ID, "kis_live"), (US_MOCK_ID, "alpaca_paper")]
)
async def test_a_replayed_request_returns_the_same_result_without_writing(
    plan_id, account
) -> None:
    db, store, create_proposal, mock_send = (
        FakeDb(),
        FakeStore(),
        Spy(PROPOSAL_ID),
        MockSendSpy(),
    )
    publish = Spy(("pending_operator_approval", {}))
    deps = make_deps(
        db,
        store=store,
        create_proposal=create_proposal,
        publish=publish,
        mock_send=mock_send,
    )
    first = await service.create(command(plan_id, account), deps=deps)
    writes, commits = list(store.writes), db.commits
    # The plan changing later must not change the replayed answer.
    db.latest = {plan_id: 99}

    second = await service.create(command(plan_id, account), deps=deps)

    assert second == {**first, "replayed": True}
    assert store.writes == writes and db.commits == commits
    assert len(create_proposal.calls) == (1 if account == "kis_live" else 0)
    assert len(publish.calls) == (1 if account == "kis_live" else 0)
    assert mock_send.sends == (0 if account == "kis_live" else 1)


@pytest.mark.parametrize(
    ("plan_id", "account"), [(KR_BUY_ID, "toss_live"), (KR_MOCK_ID, "kis_live")]
)
async def test_a_reused_request_id_for_another_order_is_refused(
    plan_id, account
) -> None:
    db, store, create_proposal = FakeDb(), FakeStore(), Spy(PROPOSAL_ID)
    deps = make_deps(db, store=store, create_proposal=create_proposal)
    await service.create(command(KR_BUY_ID, "kis_live"), deps=deps)
    writes = list(store.writes)

    with pytest.raises(OrderRequestRefused) as caught:
        await service.create(command(plan_id, account), deps=deps)

    assert caught.value.code == "request_id_conflict"
    assert store.writes == writes and len(create_proposal.calls) == 1


async def test_a_claim_without_a_result_replays_unresolved_and_never_resends() -> None:
    db, store, mock_send = FakeDb(), FakeStore(), MockSendSpy()
    deps = make_deps(db, store=store, mock_send=mock_send)
    await service.create(command(US_MOCK_ID, "alpaca_paper"), deps=deps)
    del store.results["req-00000001"]

    body = await service.create(command(US_MOCK_ID, "alpaca_paper"), deps=deps)

    assert body["outcome"] == "unresolved" and body["success"] is False
    assert body["replayed"] is True
    assert mock_send.sends == 1


def _watch_rows():
    return {KR_BUY_ID: plan_row(KR_BUY_ID, state="watch", reason_code="no_support")}


def _pre_v2_rows():
    return {KR_BUY_ID: plan_row(KR_BUY_ID, side=None)}


def _incomplete_rows():
    return {KR_BUY_ID: plan_row(KR_BUY_ID, quantity=None)}


REFUSALS = [
    ("plan_not_found", {}, 999, "kis_live", {}),
    ("plan_not_active", {"rows": _watch_rows()}, KR_BUY_ID, "kis_live", {}),
    ("plan_expired", {}, KR_BUY_ID, "kis_live", {"now": EXPIRY}),
    ("plan_superseded", {"latest": {KR_BUY_ID: 4}}, KR_BUY_ID, "kis_live", {}),
    ("plan_not_executable", {"rows": _pre_v2_rows()}, KR_BUY_ID, "kis_live", {}),
    ("plan_order_incomplete", {"rows": _incomplete_rows()}, KR_BUY_ID, "kis_live", {}),
    ("account_not_allowed_for_market", {}, US_MOCK_ID, "kis_mock", {}),
    ("account_not_allowed_for_market", {}, KR_BUY_ID, "binance_demo", {}),
    (
        "account_not_allowed_for_market",
        {"batch_params": {"account": "kis_mock"}},
        KR_MOCK_ID,
        "kiwoom_mock",
        {},
    ),
    ("plan_side_not_supported", {}, US_REDUCE_ID, "alpaca_paper", {}),
    ("plan_mock_only", {}, KR_MOCK_ID, "kis_live", {}),
    ("board_channel_disabled", {}, KR_BUY_ID, "kis_live", {"board": False}),
    ("order_proposals_disabled", {}, KR_BUY_ID, "toss_live", {"proposals": False}),
]


@pytest.mark.parametrize(
    ("code", "db_kwargs", "plan_id", "account", "deps_kwargs"), REFUSALS
)
async def test_every_refusal_happens_before_any_write(
    code, db_kwargs, plan_id, account, deps_kwargs
) -> None:
    db, store, create_proposal, mock_send = (
        FakeDb(**db_kwargs),
        FakeStore(),
        Spy(PROPOSAL_ID),
        MockSendSpy(),
    )
    publish = Spy(("pending_operator_approval", {}))
    deps = make_deps(
        db,
        store=store,
        create_proposal=create_proposal,
        publish=publish,
        mock_send=mock_send,
        **deps_kwargs,
    )

    with pytest.raises(OrderRequestRefused) as caught:
        await service.create(command(plan_id, account), deps=deps)

    assert caught.value.code == code
    assert store.writes == [] and db.commits == 0
    assert create_proposal.calls == [] and publish.calls == []
    assert mock_send.entered == []


async def test_plan_mock_only_names_the_watchlist_remedy() -> None:
    db = FakeDb()
    with pytest.raises(OrderRequestRefused) as caught:
        await service.create(command(KR_MOCK_ID, "kis_live"), deps=make_deps(db))
    assert caught.value.to_detail() == {
        "error": "plan_mock_only",
        "remedies": [REMEDY_WATCHLIST],
    }


async def test_a_proposal_service_guard_refuses_before_any_write() -> None:
    db, store = FakeDb(), FakeStore()
    publish = Spy(("pending_operator_approval", {}))
    create_proposal = Spy(error=OrderProposalError("proposal_cap_exceeded"))
    deps = make_deps(db, store=store, create_proposal=create_proposal, publish=publish)

    with pytest.raises(OrderRequestRefused) as caught:
        await service.create(command(KR_BUY_ID, "kis_live"), deps=deps)

    assert caught.value.code == "proposal_refused"
    assert caught.value.reason == "proposal_cap_exceeded"
    assert store.writes == [] and db.commits == 0 and db.rollbacks == 1
    assert publish.calls == []


@pytest.mark.parametrize(
    "code", ["mock_account_disabled", "mock_preflight_refused", "mock_account_busy"]
)
async def test_a_mock_path_refusal_happens_before_any_write(code) -> None:
    db, store = FakeDb(), FakeStore()
    mock_send = MockSendSpy(refusal=OrderRequestRefused(code))
    deps = make_deps(db, store=store, mock_send=mock_send)

    with pytest.raises(OrderRequestRefused) as caught:
        await service.create(command(US_MOCK_ID, "alpaca_paper"), deps=deps)

    assert caught.value.code == code
    assert store.writes == [] and db.commits == 0 and mock_send.sends == 0


@pytest.mark.parametrize(
    ("published", "outcome", "detail"),
    [
        (
            ApprovalWindowDecision(
                code=ApprovalWindowCode.DEFER_SESSION_CLOSED,
                observed_at=NOW,
                valid_until=NOW,
                policy_stamp=None,
                market="equity_kr",
                account_mode="kis_live",
                action="place",
                order_type="limit",
                evidence=None,
                detail=None,
            ),
            "not_published",
            {"code": ApprovalWindowCode.DEFER_SESSION_CLOSED.value},
        ),
        (RuntimeError("boom"), "unresolved", {"error_class": "RuntimeError"}),
    ],
)
async def test_an_unpublished_proposal_is_reported_not_hidden(
    monkeypatch, published, outcome, detail
) -> None:
    async def send(proposal_id, **kwargs):
        assert kwargs["notifier"] is None
        if isinstance(published, Exception):
            raise published
        return published

    monkeypatch.setattr(dispatch_module, "send_proposal_for_approval", send)
    db, store = FakeDb(), FakeStore()
    deps = make_deps(db, store=store, publish=service._publish)

    body = await service.create(command(KR_BUY_ID, "kis_live"), deps=deps)

    assert (body["outcome"], body["detail"]) == (outcome, detail)
    assert body["success"] is False
    assert store.results["req-00000001"] == ("dispatch", outcome, detail)


async def test_a_us_mock_row_keeps_its_own_account_type() -> None:
    db = FakeDb(rows={US_MOCK_ID: us_row()})
    body = await service.create(
        command(US_MOCK_ID, "kiwoom_mock_us"), deps=make_deps(db)
    )
    assert (body["account_type"], body["account"]) == ("mock", "kiwoom_mock_us")
