"""hk 8469: the web core refuses a binding other than the one the board reviewed."""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services.order_proposals import telegram_callback as tc
from app.services.order_proposals.dispatch_contract import CallbackEnvelope

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PID = uuid.UUID("00000000-0000-0000-0000-000000008469")
NOW = datetime(2026, 12, 5, tzinfo=UTC)


class _Service:
    def __init__(self, session):
        pass

    async def current_callback_envelope(self, proposal_id, *, action):
        # The server has re-published binding B since the board read A.
        return CallbackEnvelope(
            action=action,
            subject_short="00000000",
            attempt_id=uuid.uuid4(),
            membership_revision=2,
            membership_digest="digest-B",
            nonce="nonce-B",
        )

    async def get_proposal(self, proposal_id):
        return SimpleNamespace(exit_intent=None), []


class _Session:
    async def commit(self):
        pass


@contextlib.asynccontextmanager
async def _factory():
    yield _Session()


@pytest.fixture
def trapped(monkeypatch):
    called = []

    async def trap(**kwargs):
        called.append(kwargs)
        return {"handled": True}

    monkeypatch.setattr(tc, "OrderProposalsService", _Service)
    monkeypatch.setattr(tc, "_handle_deny", trap)
    monkeypatch.setattr(tc, "_handle_approve", trap)
    monkeypatch.setattr(tc, "_handle_loss_cut_first_click", trap)
    return called


@pytest.mark.parametrize("action", ["approve", "deny", "loss-cut-confirm"])
async def test_stale_reviewed_binding_never_reaches_a_handler(trapped, action):
    result = await tc.handle_web_approval(
        PID,
        action=action,
        actor_subject="board:operator@example.com",
        now=NOW,
        service_factory=_factory,
        expected_binding=("nonce-A", "digest-A"),
    )
    assert result["reason"] == "binding_stale"
    assert trapped == []


async def test_matching_binding_reaches_the_handler(trapped):
    result = await tc.handle_web_approval(
        PID,
        action="deny",
        actor_subject="board:operator@example.com",
        now=NOW,
        service_factory=_factory,
        expected_binding=("nonce-B", "digest-B"),
    )
    assert result == {"handled": True}
    assert len(trapped) == 1
