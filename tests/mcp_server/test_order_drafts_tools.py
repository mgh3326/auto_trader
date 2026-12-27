"""hk 8543/8577 — the order draft MCP tools (DEFAULT only, gate off by default)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.config import settings
from app.mcp_server.profiles import McpProfile
from app.mcp_server.tooling import order_drafts_registration as registration
from app.mcp_server.tooling.registry import register_all_tools
from app.services.order_drafts import store
from app.services.order_drafts.vocabulary import OrderDraftRefused
from tests._mcp_tooling_support import DummyMCP
from tests.mcp_server._registration_recorder import RegistrationRecorder
from tests.routers.test_order_drafts import DraftWriteDb
from tests.services.order_drafts.test_service import command

pytestmark = pytest.mark.unit

TOOLS = {
    "order_draft_save",
    "order_draft_withdraw",
    "order_draft_list",
    "order_draft_skip",
}


def _stored(**overrides) -> store.StoredVersion:
    base = {
        "draft_key": "draft-0001",
        "version": 1,
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "trigger": None,
        "limit_price": "70000",
        "quantity": "10",
        "max_notional": None,
        "currency": "KRW",
        "target_price": None,
        "stop_price": None,
        "reduce_basis": None,
        "quote_price": None,
        "quote_observed_at": None,
        "valid_until": "2026-12-14T09:00:00+00:00",
        "group_key": "draft-0001",
        "source": "dots",
        "source_ref": None,
        "note": None,
        "created_by": "dots",
        "created_at": "2026-12-07T09:00:00+00:00",
        "open": True,
        "events": (),
    }
    return store.StoredVersion(**{**base, **overrides})


class FakeSession:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.commits = 0
        self.rolled_back = 0

    async def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))

    def begin(self):
        session = self

        class _Tx:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *exc):
                return False

        return _Tx()

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rolled_back += 1


class _SessionCM:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    async def __aenter__(self) -> FakeSession:
        return self.session

    async def __aexit__(self, *exc) -> None:
        return None


@pytest.fixture
def fake_session(monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(registration, "_session", lambda: _SessionCM(session))
    return session


def test_the_tools_register_on_default_only_when_the_gate_is_on(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)
    on = RegistrationRecorder()
    register_all_tools(on, profile=McpProfile.DEFAULT)
    assert TOOLS <= set(on.tools)

    for profile in McpProfile:
        if profile is McpProfile.DEFAULT:
            continue
        recorder = RegistrationRecorder()
        register_all_tools(recorder, profile=profile)
        assert not (TOOLS & set(recorder.tools)), profile

    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", False)
    off = RegistrationRecorder()
    register_all_tools(off, profile=McpProfile.DEFAULT)
    assert not (TOOLS & set(off.tools))


def test_registration_names_match_the_closed_set():
    mcp = DummyMCP()
    registration.register_order_draft_tools(mcp)
    assert set(mcp.tools) == TOOLS == registration.ORDER_DRAFT_TOOL_NAMES


@pytest.mark.asyncio
async def test_save_returns_the_stored_row(fake_session, monkeypatch):
    calls: list[Any] = []

    async def save_draft(db, command):
        calls.append(command)
        return _stored()

    monkeypatch.setattr(registration.service, "save_draft", save_draft)

    result = await registration.order_draft_save(
        draft_key="draft-0001",
        kind="buy",
        account_mode="kis_live",
        market="kr",
        symbol="005930",
        session="krx_regular",
        side="buy",
        valid_until="2026-12-14T09:00:00Z",
        created_by="dots",
        limit_price="70000",
        quantity="10",
    )

    assert result["success"] is True
    assert result["draft"]["limit_price"] == "70000"
    assert result["draft"]["version"] == 1
    assert len(calls) == 1
    assert calls[0].draft_key == "draft-0001"


@pytest.mark.asyncio
async def test_save_returns_a_closed_refusal_code(fake_session, monkeypatch):
    async def save_draft(db, command):
        raise OrderDraftRefused("valid_until_past", field="valid_until")

    monkeypatch.setattr(registration.service, "save_draft", save_draft)

    result = await registration.order_draft_save(
        draft_key="draft-0001",
        kind="buy",
        account_mode="kis_live",
        market="kr",
        symbol="005930",
        session="krx_regular",
        side="buy",
        valid_until="2020-01-01T00:00:00Z",
        created_by="dots",
        quantity="10",
    )

    assert result == {
        "success": False,
        "error": "valid_until_past",
        "field": "valid_until",
    }


@pytest.mark.asyncio
async def test_withdraw_passes_actor_and_reason(fake_session, monkeypatch):
    calls: list[dict[str, Any]] = []

    async def withdraw_draft(db, draft_key, *, actor, reason):
        calls.append({"draft_key": draft_key, "actor": actor, "reason": reason})
        return _stored(open=False)

    monkeypatch.setattr(registration.service, "withdraw_draft", withdraw_draft)

    result = await registration.order_draft_withdraw(
        "draft-0001", actor="operator:robin", reason="picked another"
    )

    assert result["success"] is True
    assert calls == [
        {
            "draft_key": "draft-0001",
            "actor": "operator:robin",
            "reason": "picked another",
        }
    ]


@pytest.mark.asyncio
async def test_list_is_read_only_and_returns_groups(fake_session, monkeypatch):
    async def list_drafts(db, **kwargs):
        return [
            store.DraftGroup(group_key="g1", drafts=(_stored(),)),
        ]

    monkeypatch.setattr(registration.service, "list_drafts", list_drafts)

    result = await registration.order_draft_list(open_only=True, market="kr")

    assert result["success"] is True
    assert result["groups"][0]["group_key"] == "g1"
    assert fake_session.statements == ["SET TRANSACTION READ ONLY"]


@pytest.mark.asyncio
async def test_skip_passes_version_actor_and_reason(fake_session, monkeypatch):
    calls: list[dict[str, Any]] = []

    async def skip_draft(db, draft_key, *, version, actor, reason):
        calls.append(
            {
                "draft_key": draft_key,
                "version": version,
                "actor": actor,
                "reason": reason,
            }
        )
        return _stored(open=False)

    monkeypatch.setattr(registration.service, "skip_draft", skip_draft)

    result = await registration.order_draft_skip(
        "draft-0001", version=1, actor="operator:robin", reason="too far"
    )

    assert result["success"] is True
    assert calls == [
        {
            "draft_key": "draft-0001",
            "version": 1,
            "actor": "operator:robin",
            "reason": "too far",
        }
    ]


@pytest.mark.asyncio
async def test_skip_returns_a_closed_refusal_code(fake_session, monkeypatch):
    async def skip_draft(db, draft_key, **kwargs):
        raise OrderDraftRefused("draft_not_open", field="version")

    monkeypatch.setattr(registration.service, "skip_draft", skip_draft)

    result = await registration.order_draft_skip(
        "draft-0001", version=1, actor="operator:robin", reason="too far"
    )

    assert result == {"success": False, "error": "draft_not_open", "field": "version"}


@pytest.mark.asyncio
async def test_save_rejects_operator_source_before_db(monkeypatch):
    def unexpected_session():
        pytest.fail("operator source must be refused before opening a session")

    monkeypatch.setattr(registration, "_session", unexpected_session)
    result = await registration.order_draft_save(
        draft_key="op:chart-0001",
        kind="buy",
        account_mode="kis_live",
        market="kr",
        symbol="005930",
        session="krx_regular",
        side="buy",
        valid_until="2040-01-01T00:00:00Z",
        created_by="board:operator@example.com",
        source="operator",
        limit_price="70000",
        quantity="10",
    )
    assert result == {"success": False, "error": "invalid_source", "field": "source"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "close"),
    [
        ("op:chart-0001", None),
        ("draft-0001", None),
        ("draft-0001", "withdraw"),
        ("draft-0001", "skip"),
    ],
)
async def test_mcp_respects_operator_ownership(fake_session, monkeypatch, key, close):
    db = DraftWriteDb()
    monkeypatch.setattr(fake_session, "execute", db.execute)
    expiry = datetime.now(UTC) + timedelta(days=1)
    if not key.startswith("op:") or close:
        await registration.service.save_draft(
            fake_session, command(draft_key=key, source="operator", valid_until=expiry)
        )
    if close:
        actor = "operator:robin"
        if close == "withdraw":
            result = await registration.order_draft_withdraw(key, actor=actor)
            kind = "withdrawn"
        else:
            result = await registration.order_draft_skip(
                key, version=1, actor=actor, reason="later"
            )
            kind = "skipped"
        assert result["success"] and not result["draft"]["open"]
        assert [(e["kind"], e["actor"]) for e in db.events] == [(kind, actor)]

    before = (list(db.drafts), list(db.events))
    result = await registration.order_draft_save(
        draft_key=key,
        kind="buy",
        account_mode="kis_live",
        market="kr",
        symbol="005930",
        session="krx_regular",
        side="buy",
        valid_until=expiry.isoformat(),
        created_by="dots",
        quantity="10",
    )
    assert result == {"success": False, "error": "operator_owned", "field": "draft_key"}
    assert (db.drafts, db.events) == before
