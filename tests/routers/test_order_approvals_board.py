"""hk 8469: board approval routes — gates before DB, shared core, replay refusal."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import order_approvals_board
from app.services.order_proposals import telegram_callback

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

EMAIL = "operator@example.com"
PID = uuid.UUID("00000000-0000-0000-0000-000000008469")
BASE = "/trading/api/order-approvals"
HEADERS = {"X-Order-Approval-Token": "board-secret", "X-Operator-Email": EMAIL}
BODY = {"nonce": "n1", "approval_hash": "digest-1"}


class _Scalars:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class FakeDb:
    def __init__(self, group):
        self.groups = group if isinstance(group, list) else [group]

    async def scalars(self, stmt):
        return _Scalars([group for group in self.groups if group is not None])

    async def rollback(self):
        pass


def _group(**overrides):
    values = {
        "proposal_id": PID,
        "approval_nonce": "n1",
        "approval_nonce_used_at": None,
        "approval_dispatch_membership_digest": "digest-1",
        "approval_channel": "board",
        "action": "place",
        "exit_intent": None,
        "target_broker_order_id": None,
        "source_asof": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_ENABLED", True)
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", "board-secret")
    monkeypatch.setattr(
        settings, "ORDER_APPROVAL_OPERATOR_EMAILS", f"other@example.com, {EMAIL}"
    )


@pytest.fixture
def core(monkeypatch):
    calls: list[dict] = []
    state = {"group": None}

    async def spy(proposal_id, **kwargs):
        calls.append({"proposal_id": proposal_id, **kwargs})
        group = state["group"]
        action = kwargs["action"]
        if action == "approve" and group.exit_intent == "loss_cut":
            # First click: consumes the first nonce, publishes a second binding.
            group.approval_nonce = "n2"
            group.approval_dispatch_membership_digest = "digest-2"
            return {"handled": True, "confirmation_token": "c" * 32}
        group.approval_nonce_used_at = datetime(2026, 12, 5, tzinfo=UTC)
        return {"handled": True, "reason": action}

    monkeypatch.setattr(telegram_callback, "handle_web_approval", spy)
    return calls, state


async def call(db, method, path, **kwargs):
    app = FastAPI()
    app.include_router(order_approvals_board.router)
    app.add_middleware(AuthMiddleware)
    opened = []

    async def session():
        opened.append(True)
        yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.request(method, BASE + path, **kwargs)
    return response, opened


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/pending", "GET"),
        (f"/{PID}", "GET"),
        (f"/{PID}/approve", "POST"),
        (f"/{PID}/deny", "POST"),
        (f"/{PID}/loss-cut-confirm", "POST"),
    ],
)
@pytest.mark.parametrize(
    ("setting", "headers", "status"),
    [
        (("ORDER_APPROVAL_BOARD_ENABLED", False), HEADERS, 404),
        (("ORDER_APPROVAL_BOARD_TOKEN", ""), HEADERS, 403),
        (("ORDER_APPROVAL_OPERATOR_EMAILS", " , "), HEADERS, 403),
        # A token shared with any other credential is refused.
        (("STRATEGY_APPROVAL_TOKEN", "board-secret"), HEADERS, 403),
        (None, {"X-Operator-Email": EMAIL}, 401),
        (None, {**HEADERS, "X-Order-Approval-Token": "wrong"}, 401),
        (None, {"X-Order-Approval-Token": "board-secret"}, 403),
        (None, {**HEADERS, "X-Operator-Email": "intruder@example.com"}, 403),
        (
            None,
            [
                ("X-Order-Approval-Token", "board-secret"),
                ("X-Operator-Email", EMAIL),
                ("X-Operator-Email", EMAIL),
            ],
            403,
        ),
    ],
)
async def test_gates_refuse_before_db(
    configured, core, monkeypatch, path, method, setting, headers, status
):
    if setting is not None:
        monkeypatch.setattr(settings, *setting)
    response, opened = await call(
        FakeDb(_group()), method, path, headers=headers, json=BODY
    )
    assert response.status_code == status
    assert opened == []
    assert core[0] == []


async def test_session_cookie_does_not_substitute(configured, core):
    response, opened = await call(
        FakeDb(_group()),
        "POST",
        f"/{PID}/approve",
        headers={"X-Operator-Email": EMAIL},
        cookies={"session": "any"},
        json=BODY,
    )
    assert response.status_code == 401 and opened == []


@pytest.mark.parametrize("proposal_action", ["place", None])
async def test_approve_reaches_shared_core_once_and_replay_is_refused(
    configured, core, proposal_action
):
    calls, state = core
    group = state["group"] = _group(action=proposal_action)
    db = FakeDb(group)

    first, _ = await call(db, "POST", f"/{PID}/approve", headers=HEADERS, json=BODY)
    replay, _ = await call(db, "POST", f"/{PID}/approve", headers=HEADERS, json=BODY)

    assert first.status_code == 200
    assert len(calls) == 1
    assert calls[0]["action"] == "approve"
    assert calls[0]["actor_subject"] == f"board:{EMAIL}"
    assert replay.status_code == 409
    assert replay.json()["detail"] == {"error": "nonce_used"}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"nonce": "old", "approval_hash": "digest-1"}, "binding_stale"),
        ({"nonce": "n1", "approval_hash": "other"}, "binding_stale"),
    ],
)
async def test_stale_binding_is_refused(configured, core, body, code):
    calls, state = core
    state["group"] = _group()
    response, _ = await call(
        FakeDb(state["group"]), "POST", f"/{PID}/approve", headers=HEADERS, json=body
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": code}
    assert calls == []


async def test_deny_records_operator_email(configured, core):
    calls, state = core
    state["group"] = _group()
    response, _ = await call(
        FakeDb(state["group"]), "POST", f"/{PID}/deny", headers=HEADERS, json=BODY
    )
    assert response.status_code == 200
    assert calls[0]["action"] == "deny"
    assert calls[0]["actor_subject"] == f"board:{EMAIL}"


async def test_loss_cut_needs_both_clicks(configured, core):
    calls, state = core
    group = state["group"] = _group(exit_intent="loss_cut")
    db = FakeDb(group)

    no_token, _ = await call(
        db, "POST", f"/{PID}/loss-cut-confirm", headers=HEADERS, json=BODY
    )
    assert no_token.status_code == 400 and calls == []

    first, _ = await call(db, "POST", f"/{PID}/approve", headers=HEADERS, json=BODY)
    token = first.json()["confirmation_token"]
    assert len(calls) == 1 and group.approval_nonce_used_at is None

    # The first binding is gone; the second click must echo the new one.
    stale, _ = await call(
        db,
        "POST",
        f"/{PID}/loss-cut-confirm",
        headers=HEADERS,
        json={**BODY, "confirmation_token": token},
    )
    assert stale.status_code == 409

    second, _ = await call(
        db,
        "POST",
        f"/{PID}/loss-cut-confirm",
        headers=HEADERS,
        json={"nonce": "n2", "approval_hash": "digest-2", "confirmation_token": token},
    )
    assert second.status_code == 200
    assert [c["action"] for c in calls] == ["approve", "loss-cut-confirm"]
    assert calls[1]["confirmation_token"] == token
    assert calls[1]["actor_subject"] == f"board:{EMAIL}"


def test_board_and_web_routes_share_one_core():
    from app.routers import invest_loss_cut_approvals

    # The web router binds the function at import; the board router calls the
    # module attribute. Both are the same execution core.
    assert (
        invest_loss_cut_approvals.handle_web_approval
        is telegram_callback.handle_web_approval
    )


async def test_board_token_equal_to_a_secretstr_token_is_refused(
    configured, core, monkeypatch
):
    from pydantic import SecretStr

    monkeypatch.setattr(
        settings, "crypto_pending_order_discord_bot_token", SecretStr("board-secret")
    )
    response, opened = await call(
        FakeDb(_group()), "POST", f"/{PID}/approve", headers=HEADERS, json=BODY
    )
    assert response.status_code == 403 and opened == []


async def test_router_passes_the_reviewed_binding_to_the_core(configured, core):
    calls, state = core
    state["group"] = _group()
    await call(
        FakeDb(state["group"]), "POST", f"/{PID}/approve", headers=HEADERS, json=BODY
    )
    assert calls[0]["expected_binding"] == ("n1", "digest-1")


def test_board_headers_are_filtered_from_the_access_logs():
    from pathlib import Path

    sections = Path("Caddyfile").read_text().split("format filter {")
    assert len(sections) == 3  # global and site access logs
    for section in sections[1:]:
        filters = section.split("}", 1)[0]
        assert "request>headers>X-Order-Approval-Token delete" in filters
        assert "request>headers>X-Operator-Email delete" in filters


def _item(group):
    action = group.action or "place"
    return SimpleNamespace(
        proposal_id=str(group.proposal_id),
        action=action,
        model_dump=lambda mode: {
            "proposal_id": str(group.proposal_id),
            "action": action,
        },
    )


async def test_pending_excludes_cancel_replace_and_counts_only_places(
    configured, monkeypatch
):
    groups = [
        _group(proposal_id=uuid.UUID(int=index), action=action)
        for index, action in enumerate(("place", None, "cancel", "replace"), start=1)
    ]

    class _Inbox:
        def __init__(self, db, *, now):
            pass

        async def list_inbox(self):
            items = [_item(group) for group in groups]
            return SimpleNamespace(
                as_of=datetime(2026, 12, 5, tzinfo=UTC), count=4, items=items
            )

    monkeypatch.setattr(order_approvals_board, "TraderApprovalInboxService", _Inbox)
    response, _ = await call(FakeDb(groups), "GET", "/pending", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["count"] == 2
    assert [item["proposal_id"] for item in response.json()["items"]] == [
        str(groups[0].proposal_id),
        str(groups[1].proposal_id),
    ]


@pytest.mark.parametrize("action", ["cancel", "replace"])
async def test_get_one_hides_cancel_and_replace(configured, monkeypatch, action):
    group = _group(action=action)

    class _Inbox:
        def __init__(self, db, *, now):
            pass

        async def get_item(self, proposal_id):
            return SimpleNamespace(
                as_of=datetime(2026, 12, 5, tzinfo=UTC), item=_item(group)
            )

    monkeypatch.setattr(order_approvals_board, "TraderApprovalInboxService", _Inbox)
    response, _ = await call(FakeDb(group), "GET", f"/{PID}", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["detail"] == "proposal_not_found"


@pytest.mark.parametrize("action", ["place", None])
async def test_get_one_keeps_place_and_legacy_null_action(
    configured, monkeypatch, action
):
    group = _group(action=action)

    class _Inbox:
        def __init__(self, db, *, now):
            pass

        async def get_item(self, proposal_id):
            return SimpleNamespace(
                as_of=datetime(2026, 12, 5, tzinfo=UTC), item=_item(group)
            )

    monkeypatch.setattr(order_approvals_board, "TraderApprovalInboxService", _Inbox)
    response, _ = await call(FakeDb(group), "GET", f"/{PID}", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["item"]["action"] == "place"
    assert response.json()["item"]["nonce"] == "n1"


@pytest.mark.parametrize("current_action", ["cancel", "replace", "missing"])
@pytest.mark.parametrize("path", ["/pending", f"/{PID}"])
async def test_get_hides_a_missing_or_changed_proposal(
    configured, monkeypatch, current_action, path
):
    previously_read = _group(action="place")
    current = None if current_action == "missing" else _group(action=current_action)

    class _Inbox:
        def __init__(self, db, *, now):
            pass

        async def list_inbox(self):
            return SimpleNamespace(
                as_of=datetime(2026, 12, 5, tzinfo=UTC),
                count=1,
                items=[_item(previously_read)],
            )

        async def get_item(self, proposal_id):
            return SimpleNamespace(
                as_of=datetime(2026, 12, 5, tzinfo=UTC), item=_item(previously_read)
            )

    monkeypatch.setattr(order_approvals_board, "TraderApprovalInboxService", _Inbox)
    response, _ = await call(FakeDb(current), "GET", path, headers=HEADERS)
    if path == "/pending":
        assert response.status_code == 200
        assert response.json()["items"] == []
        assert response.json()["count"] == 0
    else:
        assert response.status_code == 404


@pytest.mark.parametrize("proposal_action", ["cancel", "replace"])
@pytest.mark.parametrize("route_action", ["approve", "deny", "loss-cut-confirm"])
@pytest.mark.parametrize("include_confirmation", [True, False])
async def test_post_refuses_cancel_and_replace_before_shared_core(
    configured, core, proposal_action, route_action, include_confirmation
):
    calls, state = core
    group = state["group"] = _group(action=proposal_action)
    before = vars(group).copy()
    body = {
        **BODY,
        **({"confirmation_token": "c" * 32} if include_confirmation else {}),
    }
    response, _ = await call(
        FakeDb(group), "POST", f"/{PID}/{route_action}", headers=HEADERS, json=body
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "board_action_unsupported"}
    assert vars(group) == before
    assert calls == []
