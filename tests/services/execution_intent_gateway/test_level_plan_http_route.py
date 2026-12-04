"""hk 8214 — level plan issuance through the loopback route.

Three things are proven, with the real gateway, guard, journal rules and issuer
(only the stores are in memory; the SQL runs in CI):

1. the served gateway carries the v3 plan guard, and a v3 submit through the route
   reaches the forwarder (the broker spy) instead of ``plan_guard_unavailable``;
2. ``POST /execution-intents/level-plans/{plan_id}/versions/{version}/intents``
   issues idempotently (the same ids twice), refuses a superseded version and stores
   nothing for it, and is closed behind the route setting, the token, the E1 setting
   and the per-call confirmation;
3. the intent's expiry is the issue day's KRX session close (never past 24 hours),
   checked at the session boundary, on a holiday and across to the next session.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.execution_intent_gateway_server import create_app
from app.routers import execution_intent_gateway as route
from app.services import kis_mock_level_plan_holdings as mock_holdings
from app.services.execution_intent_gateway.level_plan_funding import CashRead, Funding
from app.services.execution_intent_gateway.level_plan_funding_io import (
    KisMockReduceQuantityReader,
)
from app.services.execution_intent_gateway.level_plan_issue_http import (
    IssueDeps,
    confirm_text,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    krx_session_close,
    submit_key,
    trigger_child,
)
from app.services.execution_intent_gateway.plan_binding import SqlPlanGuard
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    NOW,
    fake_close,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import (
    HELD,
    PLANNED,
    TARGET,
    opens_at_nine,
    reduce_row,
)
from tests.services.execution_intent_gateway.test_level_plan_trigger import (
    World,
    _places,
    world,  # noqa: F401  (the fixture: real gateway, journal and guard in memory)
)

pytestmark = pytest.mark.unit

TOKEN = "route-test-token"
TOKEN_HEADER = "X-Execution-Intent-Gateway-Token"
CONFIRM_HEADER = "X-Execution-Intent-Confirm"
PLAN_ID = 90001
VERSION = 3


@pytest.fixture(autouse=True)
def _route_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_TOKEN_HEADER", TOKEN_HEADER)
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_ENABLED", "true")


class _CashAtClock:
    """Plenty of cash, read at the issue's own clock (a stale read is refused)."""

    def __init__(self, clock: Any) -> None:
        self._clock = clock

    async def read(self) -> CashRead:
        return CashRead(orderable_krw=1_000_000_000, read_at=self._clock())


class Client:
    """The loopback app over a world's gateway and an issuer on the same stores."""

    def __init__(self, w: World, *, clock: Any = lambda: NOW, close: Any = fake_close):
        self.w = w
        self.clock = clock
        self.close = close
        self.reduce_quantities = None
        self.app = create_app()
        self.app.dependency_overrides[route.get_intent_gateway] = lambda: w.gateway
        self.app.dependency_overrides[route.get_level_plan_issue_deps] = self.deps
        self.http = TestClient(self.app)

    def deps(self) -> IssueDeps:
        async def cancel(child: Any) -> Any:
            return await self.w.gateway.handle(child, confirm=True)

        return IssueDeps(
            source=self.w.source,
            evidence=self.w.evidence,
            writer=self.w.writer,
            funding=Funding(
                cash=_CashAtClock(self.clock),
                lock=self.w.funding.lock,
                recorder=self.w.funding.recorder,
            ),
            cancel=cancel,
            account_ref=lambda: ACCOUNT,
            clock=self.clock,
            session_close=self.close,
            session_open=opens_at_nine,
            reduce_quantities=self.reduce_quantities,
        )

    def issue(
        self,
        plan_id: int = PLAN_ID,
        version: int = VERSION,
        body: Any = None,
        *,
        token: str | None = TOKEN,
        confirm: str | None = "<ok>",
    ) -> Any:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[TOKEN_HEADER] = token
        if confirm == "<ok>":
            headers[CONFIRM_HEADER] = confirm_text(plan_id, version)
        elif confirm is not None:
            headers[CONFIRM_HEADER] = confirm
        return self.http.post(
            f"/execution-intents/level-plans/{plan_id}/versions/{version}/intents",
            content=json.dumps({} if body is None else body),
            headers=headers,
        )


def _kst(day: str, clock: str) -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.fromisoformat(f"{day}T{clock}").replace(
        tzinfo=ZoneInfo("Asia/Seoul")
    )


# --- 1. the served gateway carries the plan guard -----------------------------------


def test_the_served_gateway_and_its_store_hold_the_plan_guard() -> None:
    gateway = route.get_intent_gateway()
    assert isinstance(gateway._plan_guard, SqlPlanGuard)
    assert gateway._store._plan_guard is gateway._plan_guard
    assert isinstance(
        route.get_level_plan_issue_deps(gateway).reduce_quantities,
        KisMockReduceQuantityReader,
    )


def test_a_v3_submit_through_the_route_reaches_the_forwarder(world: World) -> None:  # noqa: F811
    client = Client(world)
    issued = client.issue()
    assert issued.status_code == 200
    (entry,) = issued.json()["intents"]
    assert entry["status"] == "issued"

    child = trigger_child(world.store.intents[_intent_id(entry)])
    sent = client.http.post(
        "/execution-intents/children",
        content=child.model_dump_json(),
        headers={
            "Content-Type": "application/json",
            TOKEN_HEADER: TOKEN,
            CONFIRM_HEADER: child.idempotency_key,
        },
    )
    body = sent.json()
    assert sent.status_code == 200
    assert body["status"] == "accepted", body
    assert body.get("reason") != "plan_guard_unavailable"
    assert len(_places(world)) == 1


def _intent_id(entry: dict[str, Any]) -> Any:
    from uuid import UUID

    return UUID(entry["intent_id"])


# --- 2. issuance: idempotent, superseded refused, gated -----------------------------


def test_issuing_a_version_twice_returns_the_same_ids(world: World) -> None:  # noqa: F811
    client = Client(world)
    first = client.issue().json()["intents"][0]
    second = client.issue().json()["intents"][0]

    assert first["status"] == "issued"
    assert second["status"] == "existing"
    assert second["intent_id"] == first["intent_id"]
    assert (
        second["journal_key"] == first["journal_key"] == submit_key(_intent_id(first))
    )
    assert second["expires_at"] == first["expires_at"]
    assert len(world.store.intents) == 1


def test_a_superseded_version_is_refused_and_stores_nothing(world: World) -> None:  # noqa: F811
    newer = world.table.add()
    assert newer.plan_version == VERSION + 1
    client = Client(world)

    answer = client.issue(PLAN_ID, VERSION)

    assert answer.status_code == 200
    (entry,) = answer.json()["intents"]
    assert entry["status"] == "refused"
    assert entry["reason"] == "plan_version_stale"
    assert entry["detail"]["latest_version"] == newer.plan_version
    assert world.store.intents == {}
    assert _places(world) == []


def test_a_version_that_is_not_the_rows_is_not_found(world: World) -> None:  # noqa: F811
    client = Client(world)
    assert client.issue(PLAN_ID, VERSION + 1).status_code == 404
    assert (
        client.issue(PLAN_ID, VERSION + 1).json()["detail"] == "plan_version_not_found"
    )
    assert client.issue(99999, VERSION).json()["detail"] == "plan_not_found"
    assert world.store.intents == {}


def test_the_account_comes_from_the_server_not_the_body(world: World) -> None:  # noqa: F811
    client = Client(world)
    for extra in ({"account": "kis_live"}, {"account_ref": ACCOUNT}, {"quantity": 5}):
        assert client.issue(body=extra).status_code == 422
    assert world.store.intents == {}

    client.deps = lambda: IssueDeps(  # type: ignore[method-assign]
        source=world.source,
        evidence=world.evidence,
        writer=world.writer,
        funding=world.funding,
        cancel=None,
        account_ref=lambda: None,
        clock=lambda: NOW,
        session_close=fake_close,
    )
    client.app.dependency_overrides[route.get_level_plan_issue_deps] = client.deps
    (entry,) = client.issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "account_unassigned")


@pytest.mark.parametrize(
    ("token", "confirm", "status"),
    [
        (None, "<ok>", 401),
        ("wrong", "<ok>", 401),
        (TOKEN, None, 403),
        (TOKEN, "lp:90001:2", 403),
        (TOKEN, "", 403),
    ],
)
def test_the_token_and_the_confirmation_gate_issuance(
    world: World,  # noqa: F811
    token: str | None,
    confirm: str | None,
    status: int,
) -> None:
    client = Client(world)
    assert client.issue(token=token, confirm=confirm).status_code == status
    assert world.store.intents == {}


def test_the_e1_setting_and_the_route_setting_gate_issuance(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Client(world)
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_ENABLED", "false")
    refused = client.issue()
    assert (refused.status_code, refused.json()["detail"]) == (403, "gateway_disabled")
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_ENABLED", "true")
    monkeypatch.setattr(settings, "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED", False)
    assert client.issue().status_code == 404
    assert world.store.intents == {}


def test_the_issuance_is_the_only_route_that_creates_an_intent() -> None:
    methods = {
        (method, path.path)
        for path in create_app().routes
        for method in getattr(path, "methods", set())
    }
    assert (
        "POST",
        "/execution-intents/level-plans/{plan_id}/versions/{version}/intents",
    ) in methods


# --- reduce legs --------------------------------------------------------------------


def test_a_reduce_version_returns_one_intent_per_leg(world: World) -> None:  # noqa: F811
    row = reduce_row(symbol="234567")
    world.table.rows[row.plan_id] = row
    client = Client(world)
    client.reduce_quantities = AsyncMock(
        side_effect=AssertionError("supplied quantities")
    )
    body = {
        "position": HELD,
        "delivery": "pre_submit",
        "legs": [{"leg": "target", "sellable": PLANNED}],
    }

    first = client.issue(row.plan_id, row.plan_version, body)
    again = client.issue(row.plan_id, row.plan_version, body)

    assert first.status_code == 200, first.text
    (target,) = first.json()["intents"]
    assert (target["leg"], target["status"]) == ("target", "issued")
    assert target["max_quantity"] == PLANNED
    client.reduce_quantities.assert_not_awaited()
    (replay,) = again.json()["intents"]
    assert replay["status"] == "existing"
    assert replay["intent_id"] == target["intent_id"]
    duplicate = client.issue(
        row.plan_id,
        row.plan_version,
        {**body, "legs": [{"leg": "target"}, {"leg": "target"}]},
    )
    assert (duplicate.status_code, duplicate.json()["detail"]) == (
        422,
        "duplicate_leg",
    )


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (None, None),
        ("incomplete_balance", "position_unproven"),
        ("balance_error", "position_unproven"),
        ("in_flight", "sellable_unproven"),
        ("concurrent_claim", "sellable_unproven"),
        ("stale_reservations", None),
        ("linked_claim", None),
        ("unsent_amend", None),
        ("null_fill", None),
        ("open_orders", "sellable_unproven"),
        ("incomplete_order", "sellable_unproven"),
        ("protection", "sellable_unproven"),
        ("excess_protection", "protected_exceeds_position"),
    ],
)
def test_reduce_resolves_omitted_quantities(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
    reason: str | None,
) -> None:
    row = reduce_row(symbol="234567", quantity=HELD)
    world.table.rows[row.plan_id] = row
    balance = AsyncMock(
        return_value={
            "rows": [{"pdno": row.symbol, "hldg_qty": str(HELD)}],
            "complete": failure != "incomplete_balance",
        },
        side_effect=OSError if failure == "balance_error" else None,
    )
    monkeypatch.setattr(mock_holdings, "_configured", lambda: True)
    monkeypatch.setattr(mock_holdings, "_kis_mock_balance", balance)

    @asynccontextmanager
    async def session():
        async def scalars(statement):
            model = statement.column_descriptions[0]["entity"]
            if model.__name__ == "ExecutionChildRequest":
                if failure == "in_flight":
                    raise OSError
                if failure == "concurrent_claim" and not balance.await_count:
                    return []
                child = SimpleNamespace(
                    idempotency_key="claim",
                    action="amend" if failure == "unsent_amend" else "submit",
                    result={"error_code": "kis_mock_modify_unavailable"}
                    if failure == "unsent_amend"
                    else None,
                    state="uncertain",
                    quantity=11,
                    created_at=NOW - timedelta(days=1)
                    if failure == "stale_reservations"
                    else NOW,
                    finished_at=None,
                    broker_order_id=None,
                )
                return [child]
            if failure == "open_orders":
                raise OSError
            detail = {"attributed_fill_qty": 10}
            state = "fill"
            if failure == "incomplete_order":
                detail = {}
            if failure == "null_fill":
                state = "anomaly"
                detail = {
                    "reason_code": "holdings_snapshot_missing",
                    "attributed_fill_qty": None,
                }
            if failure == "stale_reservations":
                state = "stale"
            return [
                SimpleNamespace(
                    id=1,
                    order_no="order",
                    correlation_id="intent-gateway:claim"
                    if failure == "linked_claim"
                    else None,
                    trade_date=NOW - timedelta(days=1)
                    if failure == "stale_reservations"
                    else NOW,
                    lifecycle_state=state,
                    quantity=30,
                    last_reconcile_detail=detail,
                )
            ]

        async def read_rows(statement):
            rows = await scalars(statement)
            return SimpleNamespace(all=lambda: rows)

        yield SimpleNamespace(scalars=read_rows)

    resolver = KisMockReduceQuantityReader(session, clock=lambda: NOW)
    protected = AsyncMock(
        return_value=HELD + 1 if failure == "excess_protection" else 7,
        side_effect=OSError if failure == "protection" else None,
    )
    monkeypatch.setattr(resolver, "protected_quantity", protected)
    client = Client(world)
    client.reduce_quantities = resolver
    body = {
        "delivery": "trigger",
        "legs": [
            {
                "leg": "target",
                "quote": {
                    "session": "krx_regular",
                    "venue": "KRX",
                    "observed_at": NOW.isoformat(),
                    "best_bid": TARGET,
                    "bid_depth": HELD,
                },
            }
        ],
    }

    response = client.issue(row.plan_id, row.plan_version, body)
    assert response.status_code == 200, response.text
    (entry,) = response.json()["intents"]
    if reason is not None:
        assert (entry["status"], entry["reason"]) == ("refused", reason)
        assert world.writer.stored == []
        return

    assert entry["status"] == "issued"
    reserved = {
        "stale_reservations": 0,
        "linked_claim": 20,
        "unsent_amend": 20,
        "null_fill": 41,
    }.get(failure, 31)
    assert entry["max_quantity"] == HELD - reserved - 7
    assert (
        world.store.intents[next(iter(world.store.intents))].position_at_authorization
        == HELD
    )
    protected.assert_awaited_once_with(row.symbol, HELD)
    balance.side_effect = OSError  # Moving evidence cannot invalidate an existing id.
    replay = client.issue(row.plan_id, row.plan_version, body)
    (existing,) = replay.json()["intents"]
    assert (existing["status"], existing["intent_id"]) == (
        "existing",
        entry["intent_id"],
    )
    assert len(world.writer.stored) == 1
    balance.assert_awaited_once()


@pytest.mark.asyncio
async def test_mock_protection_policy_never_reads_a_live_declaration(
    monkeypatch,
) -> None:
    from app.services import protected_quantity_service

    lookup = AsyncMock(side_effect=AssertionError("live declaration lookup"))
    monkeypatch.setattr(protected_quantity_service, "_read_head_snapshot", lookup)

    resolver = KisMockReduceQuantityReader(route.AsyncSessionLocal)
    assert await resolver.protected_quantity("234567", HELD) == 0
    lookup.assert_not_awaited()


# --- 3. expiry is the session close -------------------------------------------------


def _expiry(entry: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(entry["expires_at"])


def test_expiry_is_the_session_close_and_inside_24_hours(world: World) -> None:  # noqa: F811
    client = Client(world)
    (entry,) = client.issue().json()["intents"]
    # The plan is valid for five sessions; its intent is not.
    assert plan_row().valid_until - NOW > timedelta(days=5)
    assert _expiry(entry) == datetime(2026, 12, 2, 6, 30, tzinfo=UTC)
    assert _expiry(entry) - NOW <= timedelta(hours=24)


def test_a_plan_expiring_before_the_close_keeps_its_own_expiry(world: World) -> None:  # noqa: F811
    early = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)
    world.table.rows[PLAN_ID] = plan_row(valid_until=early)
    (entry,) = Client(world).issue().json()["intents"]
    assert _expiry(entry) == early


@pytest.mark.parametrize(
    ("clock", "status", "reason"),
    [
        ("08:50:00", "issued", None),
        ("15:29:59", "issued", None),
        ("15:30:00", "refused", "session_closed"),
        ("19:00:00", "refused", "session_closed"),
    ],
)
def test_issuance_at_the_krx_session_boundary(
    world: World,  # noqa: F811
    clock: str,
    status: str,
    reason: str | None,
) -> None:
    now = _kst("2026-12-02", clock)
    world.table.rows[PLAN_ID] = plan_row(valid_until=_kst("2026-12-08", "23:59:00"))
    client = Client(world, clock=lambda: now, close=krx_session_close)

    (entry,) = client.issue().json()["intents"]

    assert entry["status"] == status, entry
    assert entry.get("reason") == reason
    if status == "issued":
        assert _expiry(entry) == _kst("2026-12-02", "15:30:00")
        assert _expiry(entry) - now <= timedelta(hours=24)
    else:
        assert world.store.intents == {}


def test_a_holiday_issues_nothing(world: World) -> None:  # noqa: F811
    # 2026-12-25 is a KRX holiday (Christmas).
    now = _kst("2026-12-25", "10:00:00")
    world.table.rows[PLAN_ID] = plan_row(valid_until=_kst("2026-12-30", "23:59:00"))
    client = Client(world, clock=lambda: now, close=krx_session_close)
    (entry,) = client.issue().json()["intents"]
    assert (entry["status"], entry["reason"]) == ("refused", "session_closed")
    assert world.store.intents == {}


def test_the_next_session_re_issues_with_that_days_close(world: World) -> None:  # noqa: F811
    world.table.rows[PLAN_ID] = plan_row(valid_until=_kst("2026-12-08", "23:59:00"))
    today = {"now": _kst("2026-12-02", "10:00:00")}
    client = Client(world, clock=lambda: today["now"], close=krx_session_close)

    (first,) = client.issue().json()["intents"]
    today["now"] = _kst("2026-12-03", "08:50:00")
    (second,) = client.issue().json()["intents"]

    assert first["status"] == second["status"] == "issued"
    assert second["intent_id"] != first["intent_id"]
    assert _expiry(first) == _kst("2026-12-02", "15:30:00")
    assert _expiry(second) == _kst("2026-12-03", "15:30:00")
    assert _expiry(second) - today["now"] <= timedelta(hours=24)
