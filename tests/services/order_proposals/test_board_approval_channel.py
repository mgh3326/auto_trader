"""hk 8469: the ``board`` approval channel publishes a binding without Telegram.

No database: a fake service records the call sequence. The telegram case pins
the exact call sequence and result (golden) so the channel switch cannot
change it.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.order_proposals import dispatch as dispatch_module
from app.services.order_proposals.approval_message import ApprovalDispatchMessages
from app.services.order_proposals.approval_window import (
    ApprovalWindowCode,
    ApprovalWindowDecision,
)
from app.telegram_contract import TelegramMethodResult

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
PID = uuid.UUID("00000000-0000-0000-0000-000000008469")


class _FakeService:
    channel: str | None = None
    instances: list[_FakeService] = []

    def __init__(self, session):
        self.calls: list[tuple[str, dict]] = []
        self.group = SimpleNamespace(
            proposal_id=PID,
            approval_nonce="n0",
            approval_channel=_FakeService.channel,
            approval_dispatch_membership_revision=0,
            valid_until=NOW + timedelta(hours=5),
            exit_handoff_id=None,
            source_asof={},
        )
        _FakeService.instances.append(self)

    async def get_proposal(self, proposal_id):
        return self.group, [SimpleNamespace(state="pending_approval")]

    async def set_approval_nonce(self, proposal_id, nonce, **kwargs):
        self.calls.append(("set_nonce", {}))
        self.group.approval_nonce = nonce

    async def start_approval_dispatch(self, proposal_id, **kwargs):
        kwargs = dict(kwargs)
        kwargs.pop("attempt_id")
        kwargs.pop("binding")
        self.calls.append(("start", kwargs))

    async def finish_web_approval_dispatch(self, proposal_id, **kwargs):
        kwargs.pop("attempt_id")
        self.calls.append(("finish_web", kwargs))

    async def finish_approval_dispatch(self, proposal_id, **kwargs):
        publication = kwargs.pop("publication")
        kwargs.pop("attempt_id")
        self.calls.append(("finish", {**kwargs, "message_id": publication.message_id}))
        from app.services.order_proposals.dispatch_contract import (
            ApprovalDispatchState,
            TelegramDispatchResult,
        )

        return TelegramDispatchResult.from_publication(
            publication, state=ApprovalDispatchState.SENT_CURRENT
        )

    def __getattr__(self, name):
        raise AssertionError(f"unexpected service call: {name}")


class _Session:
    async def commit(self):
        pass

    async def rollback(self):
        pass


@contextlib.asynccontextmanager
async def _factory():
    yield _Session()


class _Notifier:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send_approval_message(self, text, keyboard, **kwargs):
        self.sent.append((text, kwargs))
        return TelegramMethodResult(
            ok=True,
            message_id=77,
            status_code=200,
            error_code=None,
            error_classification=None,
            payload_chars=len(text),
        )


def _allowed() -> ApprovalWindowDecision:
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


@pytest.fixture
def patched(monkeypatch):
    _FakeService.instances = []

    async def window(*args, **kwargs):
        return _allowed()

    async def no_refusal(*args, **kwargs):
        return None

    async def no_batch(**kwargs):
        return None

    monkeypatch.setattr(dispatch_module, "OrderProposalsService", _FakeService)
    monkeypatch.setattr(dispatch_module, "evaluate_approval_window_boundary", window)
    monkeypatch.setattr(dispatch_module, "_exit_handoff_card_refusal", no_refusal)
    monkeypatch.setattr(dispatch_module, "_resolve_card_display_name", no_refusal)
    monkeypatch.setattr(
        dispatch_module, "_register_and_publish_batch_summary", no_batch
    )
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
    monkeypatch.setattr(settings, "ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR", "123")


async def test_board_channel_publishes_binding_without_telegram(patched):
    _FakeService.channel = "board"
    notifier = _Notifier()

    result = await dispatch_module.send_proposal_for_approval(
        PID, notifier=notifier, now=NOW, service_factory=_factory
    )

    assert notifier.sent == []  # spy: no Telegram call
    assert result.ok and result.message_id is None
    calls = _FakeService.instances[-1].calls
    assert [name for name, _ in calls] == ["set_nonce", "start", "finish_web"]
    assert calls[1][1]["channel"] == "web"
    assert calls[2][1]["approval_window_policy_stamp"] == "stamp-1"


async def test_board_channel_needs_no_telegram_allowlist(patched, monkeypatch):
    monkeypatch.setattr(settings, "ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR", "")
    _FakeService.channel = "board"
    notifier = _Notifier()

    result = await dispatch_module.send_proposal_for_approval(
        PID, notifier=notifier, now=NOW, service_factory=_factory
    )

    assert result.ok and notifier.sent == []


TELEGRAM_GOLDEN_CALLS = [
    ("set_nonce", {}),
    (
        "start",
        {"now": NOW, "payload_chars": 4, "context_message_count": 0},
    ),
    (
        "finish",
        {
            "chat_id": "123",
            "now": NOW,
            "approval_window_policy_stamp": "stamp-1",
            "approval_window_day_expiry": None,
            "message_id": 77,
        },
    ),
]
TELEGRAM_GOLDEN_RESULT = {
    "state": "sent_current",
    "message_id": 77,
    "status_code": 200,
    "error_code": None,
    "error_classification": None,
    "payload_chars": 4,
    "failure_code": None,
    "ok": True,
}


@pytest.mark.parametrize("channel", [None, "telegram"])
async def test_telegram_channel_is_unchanged(patched, channel):
    _FakeService.channel = channel
    notifier = _Notifier()

    result = await dispatch_module.send_proposal_for_approval(
        PID, notifier=notifier, now=NOW, service_factory=_factory
    )

    assert len(notifier.sent) == 1
    calls = [c for service in _FakeService.instances for c in service.calls]
    assert calls == TELEGRAM_GOLDEN_CALLS
    payload = result.as_dict()
    payload["state"] = result.state.value
    assert payload == TELEGRAM_GOLDEN_RESULT
