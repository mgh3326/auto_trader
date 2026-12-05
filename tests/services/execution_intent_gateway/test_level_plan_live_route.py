"""hk 8352 — the level plan issuance route issues for ``kis_live``.

``POST /execution-intents/level-plans/{plan_id}/versions/{version}/intents`` chooses
the account from the stored plan row (``account_type == "live"``), never from the
caller, and runs the hk 8274 issuer for it unchanged. Fake-backed: the same issuer,
the same stores in memory; the SQL of each store runs in CI.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.execution_intent_gateway_server import create_app
from app.routers import execution_intent_gateway as route
from app.services.execution_intent_gateway.kis_live_forwarder import KisLiveForwarder
from app.services.execution_intent_gateway.level_plan_funding_io import (
    KisLiveCashReader,
    KisMockCashReader,
)
from app.services.execution_intent_gateway.level_plan_issue_http import (
    IssueDeps,
    LiveIssueDeps,
    confirm_text,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    kis_live_account_ref,
    kis_mock_account_ref,
)
from app.services.execution_intent_gateway.level_plan_source import SqlLiveFacts
from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    NOW,
    FakeCash,
    fake_close,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import opens_at_nine
from tests.services.execution_intent_gateway.test_level_plan_live_issuance import (
    LIVE_ACCOUNT_REF,
    FakeLive,
    Harness,
    live_row,
)

pytestmark = pytest.mark.unit

TOKEN = "route-test-token"
TOKEN_HEADER = "X-Execution-Intent-Gateway-Token"
CONFIRM_HEADER = "X-Execution-Intent-Confirm"
PLAN_ID = 90001


@pytest.fixture(autouse=True)
def _route_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN_HEADER", TOKEN_HEADER)
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_ENABLED", "true")


class Client:
    """The loopback app over one harness: live cash and facts on the live side,
    a separate mock cash on the mock side (so a wrong account is visible)."""

    def __init__(
        self,
        harness: Harness,
        *,
        live: bool = True,
        live_ref: Any = lambda: LIVE_ACCOUNT_REF,
    ) -> None:
        self.harness = harness
        self.mock_cash = FakeCash()
        self.live_ref = live_ref
        self.with_live = live
        self.app = create_app()
        self.app.dependency_overrides[route.get_level_plan_issue_deps] = self.deps
        self.http = TestClient(self.app)

    def deps(self) -> IssueDeps:
        h = self.harness
        return IssueDeps(
            source=h.source,
            evidence=h.evidence,
            writer=h.writer,
            funding=make_funding(self.mock_cash),
            cancel=h.cancel,
            account_ref=lambda: ACCOUNT,
            clock=lambda: NOW,
            session_close=fake_close,
            session_open=opens_at_nine,
            live=(
                LiveIssueDeps(
                    funding=h.funding, account_ref=self.live_ref, facts=h.live
                )
                if self.with_live
                else None
            ),
        )

    def issue(self, body: Any = None, *, plan_id: int = PLAN_ID) -> Any:
        version = self.harness.table.rows[plan_id].plan_version
        return self.http.post(
            f"/execution-intents/level-plans/{plan_id}/versions/{version}/intents",
            content=json.dumps({} if body is None else body),
            headers={
                "Content-Type": "application/json",
                TOKEN_HEADER: TOKEN,
                CONFIRM_HEADER: confirm_text(plan_id, version),
            },
        )


def test_a_live_row_is_issued_for_kis_live_with_the_live_accounts_own_reads() -> None:
    harness = Harness()
    client = Client(harness)

    answer = client.issue()

    assert answer.status_code == 200, answer.text
    (entry,) = answer.json()["intents"]
    assert entry["status"] == "issued"
    (stored,) = harness.writer.stored
    assert (stored.account, stored.level_plan.account_ref) == (
        "kis_live",
        LIVE_ACCOUNT_REF,
    )
    # The registry was asked for this rule at market kr; the live cash was read and
    # the mock account's cash never was.
    assert harness.live.strategy_reads == [("level_plan.level-plan-v1", "kr")]
    assert harness.cash.reads == 1
    assert client.mock_cash.reads == 0
    # Nothing was sent or cancelled by issuing.
    assert harness.cancels == []


def test_a_live_kr_nxt_row_is_issued_as_an_nxt_intent_over_the_route() -> None:
    # hk 8459: NOW is 10:00 KST, so the day's NXT after session is still ahead.
    row = live_row(
        market="kr_nxt",
        venue="NXT",
        session="nxt_after",
        symbol="005930",
        quantity=150,
    )
    harness = Harness(row)
    client = Client(harness)

    answer = client.issue()

    assert answer.status_code == 200, answer.text
    (entry,) = answer.json()["intents"]
    assert entry["status"] == "issued", entry
    assert (entry["max_quantity"], entry["expires_at"][:19]) == (
        100,
        "2026-12-02T11:00:00",
    )
    (stored,) = harness.writer.stored
    assert (stored.account, stored.venue, stored.level_plan.session) == (
        "kis_live",
        "nxt",
        "nxt_after",
    )
    assert harness.cancels == []


def test_a_live_kr_nxt_row_outside_the_p2_list_is_refused_over_the_route() -> None:
    harness = Harness(live_row(market="kr_nxt", venue="NXT", session="nxt_after"))
    client = Client(harness)

    (entry,) = client.issue().json()["intents"]

    assert (entry["status"], entry["reason"]) == ("refused", "pilot_envelope_refused")
    assert harness.writer.stored == []


def test_issuing_the_live_version_again_returns_the_same_intent() -> None:
    harness = Harness()
    client = Client(harness)
    first = client.issue().json()["intents"][0]
    second = client.issue().json()["intents"][0]
    assert (first["status"], second["status"]) == ("issued", "existing")
    assert second["intent_id"] == first["intent_id"]
    assert len(harness.writer.stored) == 1


def test_a_strategy_the_registry_does_not_show_live_is_refused_and_stores_nothing() -> (
    None
):
    harness = Harness(live=FakeLive(live=False))
    answer = Client(harness).issue()
    (entry,) = answer.json()["intents"]
    assert (answer.status_code, entry["status"], entry["reason"]) == (
        200,
        "refused",
        "strategy_not_live",
    )
    assert harness.writer.stored == [] and harness.cash.reads == 0


def test_an_unreadable_registry_is_refused() -> None:
    harness = Harness(live=FakeLive(error=True))
    (entry,) = Client(harness).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "strategy_unavailable")
    assert harness.writer.stored == []


def test_unknown_live_cash_is_refused() -> None:
    harness = Harness()
    harness.cash.error = "cash_field_missing"
    (entry,) = Client(harness).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "cash_unknown")
    assert harness.writer.stored == []


def test_an_unresolvable_live_account_is_unassigned() -> None:
    harness = Harness()
    (entry,) = Client(harness, live_ref=lambda: None).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "account_unassigned")
    assert harness.writer.stored == [] and harness.live.strategy_reads == []


def test_the_route_never_accepts_an_account_from_the_body() -> None:
    harness = Harness()
    client = Client(harness)
    for extra in (
        {"account": "kis_live"},
        {"account": "kis_mock"},
        {"account_ref": LIVE_ACCOUNT_REF},
        {"account_type": "live"},
    ):
        assert client.issue(extra).status_code == 422, extra
    assert harness.writer.stored == []
    assert harness.live.strategy_reads == []


def test_a_mock_row_is_still_issued_for_kis_mock_when_live_is_wired() -> None:
    harness = Harness(plan_row())
    client = Client(harness)

    answer = client.issue()

    (entry,) = answer.json()["intents"]
    assert entry["status"] == "issued"
    (stored,) = harness.writer.stored
    assert (stored.account, stored.level_plan.account_ref) == ("kis_mock", ACCOUNT)
    assert client.mock_cash.reads == 1 and harness.cash.reads == 0
    assert harness.live.strategy_reads == []


def test_a_live_row_is_refused_as_before_when_the_route_has_no_live_deps() -> None:
    harness = Harness()
    client = Client(harness, live=False)
    (entry,) = client.issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "account_type_not_mock")
    assert harness.writer.stored == []
    assert harness.live.strategy_reads == []


def test_a_live_row_of_a_mock_only_plan_is_refused() -> None:
    harness = Harness(live_row(mock_only=True))
    (entry,) = Client(harness).issue().json()["intents"]
    assert entry["status"] == "refused"
    assert entry["reason"] == "account_type_not_live"
    assert harness.writer.stored == []


def test_an_unsettled_prior_live_order_is_refused_and_never_cancelled() -> None:
    harness = Harness()
    harness.prior()  # accepted, no recorded final fill
    (entry,) = Client(harness).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "prior_intent_unsettled")
    assert harness.cancels == [] and harness.writer.stored == []


def test_the_served_route_wires_the_live_account_apart_from_the_mock_one() -> None:
    deps = route.get_level_plan_issue_deps(gateway=object())  # type: ignore[arg-type]

    assert isinstance(deps.funding.cash, KisMockCashReader)
    assert deps.account_ref is kis_mock_account_ref
    live = deps.live
    assert live is not None
    assert isinstance(live.funding.cash, KisLiveCashReader)
    assert live.account_ref is kis_live_account_ref
    assert isinstance(live.facts, SqlLiveFacts)
    assert live.funding.lock is not deps.funding.lock


def test_the_live_account_reference_is_the_one_the_forwarder_compares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.kis_live_p2_adapter as adapter

    reference = "c" * 64
    monkeypatch.setattr(adapter, "configured_account_reference", lambda: reference)
    forwarder = KisLiveForwarder(
        session_factory=lambda: None,
        kill_switch=None,
        journal=None,
        environment={},
    )
    assert kis_live_account_ref() == forwarder.account_ref() == reference

    def unresolvable() -> str:
        raise ValueError("KIS_ACCOUNT_NO is not set")

    monkeypatch.setattr(adapter, "configured_account_reference", unresolvable)
    assert kis_live_account_ref() is None


def test_r4790496095_the_live_gate_off_is_a_closed_refusal_not_a_503() -> None:
    harness = Harness()
    # The real gateway store with ``EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED`` unset.
    harness.writer.store_intent = SqlAlchemyGatewayStore(  # type: ignore[method-assign]
        lambda: None,  # type: ignore[arg-type,return-value]
        environment={},
    ).store_intent
    answer = Client(harness).issue()
    (entry,) = answer.json()["intents"]
    assert (answer.status_code, entry["status"], entry["reason"]) == (
        200,
        "refused",
        "kis_live_disabled",
    )
    assert harness.writer.stored == []
