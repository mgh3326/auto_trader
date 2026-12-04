"""hk 8354 — the issuance route issues live US regular rows for ``toss_live``.

The account is the stored row's, never the caller's: a ``live`` row whose market is
``us`` is a Toss issuance when the route carries the Toss dependencies, and a live
KR row stays the KIS one. Fake-backed; the SQL of each store runs in CI.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.execution_intent_gateway_server import create_app
from app.routers import execution_intent_gateway as route
from app.services.execution_intent_gateway.level_plan_funding_io import (
    KisLiveCashReader,
    KisMockCashReader,
    TossLiveCashReader,
)
from app.services.execution_intent_gateway.level_plan_issue_http import (
    IssueDeps,
    LiveIssueDeps,
    TossLiveIssueDeps,
    confirm_text,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    kis_live_account_ref,
    kis_mock_account_ref,
    toss_live_account_ref,
)
from app.services.execution_intent_gateway.level_plan_source import (
    SqlLiveFacts,
    SqlTossFacts,
)
from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    FakeCash,
    make_funding,
)
from tests.services.execution_intent_gateway.test_level_plan_live_issuance import (
    LIVE_ACCOUNT_REF,
    FakeLive,
)
from tests.services.execution_intent_gateway.test_level_plan_live_issuance import (
    Harness as KisHarness,
)
from tests.services.execution_intent_gateway.test_level_plan_toss_issuance import (
    NOW_TOSS,
    TOSS_ACCOUNT_REF,
    FakeToss,
    Harness,
    toss_row,
    us_session_close,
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
    """The loopback app over a Toss (or KIS) harness, with both live sides wired.

    Separate cash readers per account make a wrong pick visible: the Toss cash is
    the one read for a US row, the KIS cash is not.
    """

    def __init__(
        self,
        harness: Any,
        *,
        toss_ref: Any = lambda: TOSS_ACCOUNT_REF,
        live_ref: Any = lambda: LIVE_ACCOUNT_REF,
        with_toss: bool = True,
        with_live: bool = True,
    ) -> None:
        self.harness = harness
        self.mock_cash = FakeCash(read_at=NOW_TOSS)
        self.kis_cash = FakeCash(read_at=NOW_TOSS)
        self.toss_cash = FakeCash(read_at=NOW_TOSS)
        self.kis_live = FakeLive()
        self.toss_ref = toss_ref
        self.live_ref = live_ref
        self.with_toss = with_toss
        self.with_live = with_live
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
            clock=lambda: NOW_TOSS,
            session_close=us_session_close,
            live=(
                LiveIssueDeps(
                    funding=make_funding(self.kis_cash, account="kis_live"),
                    account_ref=self.live_ref,
                    facts=self.kis_live,
                )
                if self.with_live
                else None
            ),
            toss=(
                TossLiveIssueDeps(
                    funding=make_funding(self.toss_cash, account="toss_live"),
                    account_ref=self.toss_ref,
                    facts=h.toss,
                )
                if self.with_toss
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


def test_a_live_us_row_is_issued_for_toss_live_with_the_toss_accounts_reads() -> None:
    harness = Harness()
    client = Client(harness)

    answer = client.issue()

    assert answer.status_code == 200, answer.text
    (entry,) = answer.json()["intents"]
    assert entry["status"] == "issued", entry
    (stored,) = harness.writer.stored
    assert (stored.account, stored.venue, stored.symbol) == (
        "toss_live",
        "us",
        "AAPL",
    )
    assert stored.level_plan.account_ref == TOSS_ACCOUNT_REF
    assert harness.toss.strategy_reads == [("level_plan.level-plan-v1", "us")]
    assert client.toss_cash.reads == 1
    assert client.kis_cash.reads == 0 and client.mock_cash.reads == 0


def test_issuing_the_same_toss_version_again_returns_the_same_intent() -> None:
    harness = Harness()
    client = Client(harness)
    first = client.issue().json()["intents"][0]
    second = client.issue().json()["intents"][0]
    assert (first["status"], second["status"]) == ("issued", "existing")
    assert second["intent_id"] == first["intent_id"]
    assert len(harness.writer.stored) == 1


def test_a_strategy_the_registry_does_not_show_live_is_refused() -> None:
    harness = Harness(toss=FakeToss(live=False))
    (entry,) = Client(harness).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "strategy_not_live")
    assert harness.writer.stored == [] and harness.toss.strategy_reads != []


def test_unknown_usd_cash_is_refused() -> None:
    harness = Harness()
    client = Client(harness)
    client.toss_cash.error = "cash_field_missing"
    (entry,) = client.issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "cash_unknown")
    assert harness.writer.stored == []


def test_an_unresolvable_toss_account_is_unassigned() -> None:
    harness = Harness()
    (entry,) = Client(harness, toss_ref=lambda: None).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "account_unassigned")
    assert harness.writer.stored == [] and harness.toss.strategy_reads == []


def test_the_route_never_accepts_an_account_from_the_body() -> None:
    harness = Harness()
    client = Client(harness)
    for extra in (
        {"account": "toss_live"},
        {"account": "kis_live"},
        {"account_ref": TOSS_ACCOUNT_REF},
        {"account_type": "live"},
    ):
        assert client.issue(extra).status_code == 422, extra
    assert harness.writer.stored == []


def test_an_unsettled_prior_toss_order_is_refused_and_never_cancelled() -> None:
    harness = Harness()
    harness.prior()  # accepted by the broker, no terminal order detail
    (entry,) = Client(harness).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "prior_intent_unsettled")
    assert harness.writer.stored == []


def test_a_live_us_row_without_toss_deps_is_refused_as_before() -> None:
    # No Toss dependencies: the row falls back to the KIS live path, which does not
    # issue a US market — the pre-hk-8354 answer, unchanged.
    harness = Harness()
    (entry,) = Client(harness, with_toss=False).issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "market_not_supported")
    assert harness.writer.stored == []


def test_a_mock_row_of_a_market_us_plan_is_still_kis_mock() -> None:
    harness = Harness(toss_row(account_type="mock", mock_only=True))
    client = Client(harness)
    (entry,) = client.issue().json()["intents"]
    # A mock US row was never issuable and still is not: the mock path is KR only.
    assert (entry["status"], entry["reason"]) == ("refused", "market_not_supported")
    assert client.mock_cash.reads == 0


def test_a_live_kr_row_still_takes_the_kis_live_path() -> None:
    harness = KisHarness()
    client = Client(harness, with_toss=False)
    (entry,) = client.issue().json()["intents"]
    assert entry["status"] == "issued", entry
    (stored,) = harness.writer.stored
    assert (stored.account, stored.venue) == ("kis_live", "krx")
    assert client.kis_live.strategy_reads == [("level_plan.level-plan-v1", "kr")]
    assert client.kis_cash.reads == 1 and client.toss_cash.reads == 0


def test_the_toss_gate_off_is_a_closed_refusal_not_a_503() -> None:
    harness = Harness()
    harness.writer.store_intent = SqlAlchemyGatewayStore(  # type: ignore[method-assign]
        lambda: None,  # type: ignore[arg-type,return-value]
        environment={},
    ).store_intent
    answer = Client(harness).issue()
    (entry,) = answer.json()["intents"]
    assert (answer.status_code, entry["status"], entry["reason"]) == (
        200,
        "refused",
        "toss_live_us_disabled",
    )
    assert harness.writer.stored == []


def test_the_served_route_wires_the_toss_account_apart_from_the_others() -> None:
    deps = route.get_level_plan_issue_deps(gateway=object())  # type: ignore[arg-type]

    assert isinstance(deps.funding.cash, KisMockCashReader)
    assert deps.account_ref is kis_mock_account_ref
    live = deps.live
    assert live is not None
    assert isinstance(live.funding.cash, KisLiveCashReader)
    assert live.account_ref is kis_live_account_ref
    assert isinstance(live.facts, SqlLiveFacts)
    toss = deps.toss
    assert toss is not None
    assert isinstance(toss.funding.cash, TossLiveCashReader)
    assert toss.funding.account == "toss_live"
    assert toss.account_ref is toss_live_account_ref
    assert isinstance(toss.facts, SqlTossFacts)
    assert toss.funding.lock is not deps.funding.lock
    assert toss.funding.lock is not live.funding.lock


def test_the_toss_account_reference_is_the_one_the_forwarder_compares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.execution_intent_gateway.toss_live_us_forwarder as forwarder

    reference = "d" * 64
    monkeypatch.setattr(forwarder, "configured_account_reference", lambda: reference)
    assert toss_live_account_ref() == reference
    monkeypatch.setattr(forwarder, "configured_account_reference", lambda: None)
    assert toss_live_account_ref() is None
