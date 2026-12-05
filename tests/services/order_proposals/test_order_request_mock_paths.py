"""hk 8471: each mock account sends once through its existing mock path.

The broker services behind each path are replaced by spies; the order request
gateway (gates, preflight, attribution, outcome classification) is real.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.core import config as config_module
from app.mcp_server.tooling import order_execution
from app.services import kiwoom_mock_place
from app.services.brokers.alpaca.schemas import (
    AccountSnapshot,
    Asset,
    CashBalance,
    MarketClock,
)
from app.services.mock_strategy import recorder as recorder_module
from app.services.mock_strategy import us_broker as us_broker_module
from app.services.order_requests import mock as mock_paths
from app.services.order_requests.plan import PlanSnapshot, shape_order
from app.services.order_requests.vocabulary import OrderRequestRefused
from tests.services.order_proposals.order_request_support import (
    KR_MOCK_ID,
    STRATEGY,
    US_MOCK_ID,
    FakeDb,
    Spy,
    default_rows,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

REF = "orq-" + "a" * 32
#: Monday inside the US regular session, before the plan expiry.
US_NOW = datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("America/New_York"))


async def _order(plan_id: int):
    from app.services.order_requests.service import _read_plan

    snapshot = await _read_plan(FakeDb(default_rows()), plan_id)
    assert isinstance(snapshot, PlanSnapshot)
    return shape_order(snapshot)


async def _send(account: str, plan_id: int) -> tuple[str, dict]:
    order = await _order(plan_id)
    async with mock_paths.prepared_mock_send(
        account, order, mock_ref=REF, request_id="req-00000001"
    ) as send:
        return await send()


# --------------------------------------------------------------------- KIS ---


@pytest.fixture
def kis_configured(monkeypatch):
    monkeypatch.setattr(config_module, "validate_kis_mock_config", lambda *a: [])


async def test_kis_mock_sends_once_with_plan_attribution(
    monkeypatch, kis_configured
) -> None:
    place = Spy({"success": True, "status": "accepted", "correlation_id": "c1"})
    monkeypatch.setattr(order_execution, "_place_order_impl", place)

    outcome, detail = await _send("kis_mock", KR_MOCK_ID)

    ((_, kwargs),) = place.calls
    assert kwargs["strategy"] == STRATEGY
    assert (kwargs["is_mock"], kwargs["dry_run"], kwargs["market"]) == (
        True,
        False,
        "kr",
    )
    assert (kwargs["symbol"], kwargs["side"], kwargs["order_type"]) == (
        "005930",
        "buy",
        "limit",
    )
    assert (kwargs["quantity"], kwargs["price"]) == (10.0, 70000.0)
    # The public mock tool's same-day dedupe stays on; no id override.
    assert kwargs["reserve_mock_derived_idempotency"] is True
    assert "client_order_id" not in kwargs
    assert (outcome, detail) == (
        "accepted",
        {"status": "accepted", "correlation_id": "c1"},
    )


async def test_kis_mock_gate_refuses_before_any_send(monkeypatch) -> None:
    monkeypatch.setattr(
        config_module, "validate_kis_mock_config", lambda *a: ["KIS_MOCK_ENABLED"]
    )
    place = Spy({"success": True})
    monkeypatch.setattr(order_execution, "_place_order_impl", place)

    with pytest.raises(OrderRequestRefused) as caught:
        await _send("kis_mock", KR_MOCK_ID)

    assert caught.value.code == "mock_account_disabled"
    assert caught.value.reason == "missing:KIS_MOCK_ENABLED"
    assert place.calls == []


@pytest.mark.parametrize(
    ("result", "disposition", "outcome"),
    [
        ({"success": True}, "accepted", "accepted"),
        (
            {"success": False, "error_code": "attribution_required"},
            "unknown",
            "rejected",
        ),
        ({"success": False}, "not_created", "rejected"),
        ({"success": False, "error_code": "unknown_response"}, "unknown", "uncertain"),
    ],
)
async def test_kis_outcomes_never_prove_more_than_the_service(
    result, disposition, outcome
) -> None:
    got, detail = mock_paths.classify_kis(
        {**result, "response_message": "broker text", "odno": "0001"}, disposition
    )
    assert got == outcome
    assert "response_message" not in detail and "odno" not in detail


@pytest.mark.parametrize(
    ("dispatched", "outcome"), [(False, "rejected"), (True, "uncertain")]
)
async def test_kis_exception_is_uncertain_once_a_post_may_have_happened(
    monkeypatch, kis_configured, dispatched, outcome
) -> None:
    calls = []

    async def place(**kwargs):
        calls.append(kwargs)
        if dispatched:
            kwargs["send_outcome"].mark_dispatched()
        raise RuntimeError("transport")

    monkeypatch.setattr(order_execution, "_place_order_impl", place)

    got, detail = await _send("kis_mock", KR_MOCK_ID)

    assert (got, detail) == (outcome, {"error_class": "RuntimeError"})
    assert len(calls) == 1


# ------------------------------------------------------------------ Kiwoom ---


@pytest.mark.parametrize(
    ("account", "plan_id", "gate", "function", "price"),
    [
        (
            "kiwoom_mock",
            KR_MOCK_ID,
            "validate_kiwoom_mock_config",
            "place_kiwoom_mock_order",
            70000,
        ),
        (
            "kiwoom_mock_us",
            US_MOCK_ID,
            "validate_kiwoom_mock_us_config",
            "place_kiwoom_mock_us_order",
            Decimal("190.00"),
        ),
    ],
)
async def test_kiwoom_mock_sends_once_with_plan_attribution(
    monkeypatch, account, plan_id, gate, function, price
) -> None:
    monkeypatch.setattr(config_module, gate, lambda *a: [])
    place = Spy(
        {
            "success": True,
            "ledger_status": "accepted",
            "ord_no": "000012345",
            "client_order_id": "kwoomm-1",
            "return_msg": "broker text",
        }
    )
    monkeypatch.setattr(kiwoom_mock_place, function, place)

    outcome, detail = await _send(account, plan_id)

    ((_, kwargs),) = place.calls
    assert kwargs["strategy"] == STRATEGY
    assert kwargs["ledger_reason"] == f"order_request {REF}"
    assert (kwargs["dry_run"], kwargs["side"]) == (False, "buy")
    assert kwargs["price"] == price
    assert isinstance(kwargs["quantity"], int)
    assert outcome == "accepted"
    assert detail == {"ledger_status": "accepted", "client_order_id": "kwoomm-1"}


@pytest.mark.parametrize(
    ("gate", "account", "plan_id", "function"),
    [
        (
            "validate_kiwoom_mock_config",
            "kiwoom_mock",
            KR_MOCK_ID,
            "place_kiwoom_mock_order",
        ),
        (
            "validate_kiwoom_mock_us_config",
            "kiwoom_mock_us",
            US_MOCK_ID,
            "place_kiwoom_mock_us_order",
        ),
    ],
)
async def test_kiwoom_gate_refuses_before_any_send(
    monkeypatch, gate, account, plan_id, function
) -> None:
    monkeypatch.setattr(config_module, gate, lambda *a: ["KIWOOM_MOCK_ENABLED"])
    place = Spy({})
    monkeypatch.setattr(kiwoom_mock_place, function, place)

    with pytest.raises(OrderRequestRefused) as caught:
        await _send(account, plan_id)

    assert caught.value.code == "mock_account_disabled"
    assert place.calls == []


@pytest.mark.parametrize(
    ("response", "outcome"),
    [
        ({"success": False, "ledger_status": "rejected"}, "rejected"),
        (
            {"success": False, "status": "not_submitted", "reconcile_required": False},
            "rejected",
        ),
        (
            {"success": False, "status": "not_submitted", "reconcile_required": True},
            "uncertain",
        ),
        ({"success": True, "ledger_status": "accepted"}, "uncertain"),
        ({"success": False, "status": "acceptance_uncertain"}, "uncertain"),
    ],
)
async def test_kiwoom_outcomes(response, outcome) -> None:
    assert mock_paths.classify_kiwoom(response)[0] == outcome


# ------------------------------------------------------------------ Alpaca ---


class _Paper:
    def __init__(
        self,
        *,
        open_sells: list | None = None,
        submit_error: Exception | None = None,
        buying_power: str = "10000",
        status: str = "ACTIVE",
    ) -> None:
        self.open_sells = open_sells or []
        self.submit_error = submit_error
        self.buying_power = Decimal(buying_power)
        self.status = status
        self.submitted: list = []

    async def get_account(self):
        return AccountSnapshot(
            id="acct-1",
            buying_power=self.buying_power,
            cash=self.buying_power,
            portfolio_value=self.buying_power,
            status=self.status,
            trading_blocked=False,
            account_blocked=False,
        )

    async def get_clock(self):
        return MarketClock(timestamp=US_NOW, is_open=True)

    async def get_asset(self, symbol):
        return Asset(id="a", symbol=symbol, status="active", tradable=True)

    async def list_open_orders(self, *, symbol, side):
        assert side == "sell"
        return self.open_sells

    async def get_cash(self):
        return CashBalance(cash=self.buying_power, buying_power=self.buying_power)

    async def submit_order(self, request):
        self.submitted.append(request)
        if self.submit_error is not None:
            raise self.submit_error
        return SimpleNamespace(
            id="broker-order-1",
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
        )


class _Journal:
    def __init__(self, *, busy: bool = False) -> None:
        self.busy = busy
        self.calls: list[tuple] = []

    def __call__(self):
        return self

    @contextlib.asynccontextmanager
    async def account_lock(self, *, venue, account_ref):
        if self.busy:
            raise ValueError("paper strategy account already in use")
        self.calls.append(("lock", venue))
        yield

    async def list_orders(self, *, venue, account_ref):
        return []

    async def record(self, intent):
        self.calls.append(("record", intent))

    async def claim(self, client_order_id):
        self.calls.append(("claim", client_order_id))
        return True

    async def update(self, client_order_id, *, status, broker_order_id=None):
        self.calls.append(("update", status, broker_order_id))


def _alpaca(monkeypatch, paper: _Paper, journal: _Journal) -> None:
    monkeypatch.setattr(
        us_broker_module, "UsPaperBroker", lambda: SimpleNamespace(service=paper)
    )
    monkeypatch.setattr(recorder_module, "MockStrategyRecorder", journal)
    monkeypatch.setattr(mock_paths, "_now", lambda: US_NOW, raising=False)


async def test_alpaca_paper_journals_claims_and_posts_one_limit_day_buy(
    monkeypatch,
) -> None:
    paper, journal = _Paper(), _Journal()
    _alpaca(monkeypatch, paper, journal)

    outcome, detail = await _send("alpaca_paper", US_MOCK_ID)

    assert (outcome, detail) == ("accepted", {"client_order_id": REF})
    (request,) = paper.submitted
    assert (request.symbol, request.side, request.type, request.time_in_force) == (
        "AAPL",
        "buy",
        "limit",
        "day",
    )
    assert (request.qty, request.limit_price) == (Decimal("3"), Decimal("190.00"))
    assert request.extended_hours is None
    assert [call[0] for call in journal.calls] == ["lock", "record", "claim", "update"]
    intent = journal.calls[1][1]
    assert intent.strategy_id == STRATEGY
    assert (intent.venue, intent.episode_id, intent.client_order_id) == (
        "alpaca_paper",
        REF,
        REF,
    )
    assert intent.meta["source"] == "order_request"
    assert intent.meta["plan_id"] == US_MOCK_ID
    assert "executor" not in intent.meta  # the level plan executor never adopts it
    assert journal.calls[-1] == ("update", "accepted", "broker-order-1")


async def test_alpaca_post_failure_is_uncertain_and_posted_once(monkeypatch) -> None:
    paper, journal = _Paper(submit_error=TimeoutError("slow")), _Journal()
    _alpaca(monkeypatch, paper, journal)

    outcome, detail = await _send("alpaca_paper", US_MOCK_ID)

    assert (outcome, detail["error_class"]) == ("uncertain", "TimeoutError")
    assert len(paper.submitted) == 1
    assert journal.calls[-1] == ("update", "uncertain", None)


@pytest.mark.parametrize(
    ("paper", "journal", "code", "reason"),
    [
        (
            _Paper(open_sells=[object()]),
            _Journal(),
            "mock_preflight_refused",
            "opposite_open_order",
        ),
        (
            _Paper(buying_power="100"),
            _Journal(),
            "mock_preflight_refused",
            "insufficient_buying_power",
        ),
        (
            _Paper(status="INACTIVE"),
            _Journal(),
            "mock_preflight_refused",
            "paper_account_not_active",
        ),
        (_Paper(), _Journal(busy=True), "mock_account_busy", None),
    ],
)
async def test_alpaca_refusals_happen_before_the_journal_and_post(
    monkeypatch, paper, journal, code, reason
) -> None:
    _alpaca(monkeypatch, paper, journal)

    with pytest.raises(OrderRequestRefused) as caught:
        await _send("alpaca_paper", US_MOCK_ID)

    assert (caught.value.code, caught.value.reason) == (code, reason)
    assert paper.submitted == []
    assert [call[0] for call in journal.calls] in ([], ["lock"])


async def test_alpaca_gates_off_refuse_with_the_real_broker_boundary() -> None:
    # Default settings: MOCK_STRATEGY_US_ENABLED is off, so the real
    # UsPaperBroker refuses before any client exists.
    with pytest.raises(OrderRequestRefused) as caught:
        await _send("alpaca_paper", US_MOCK_ID)
    assert caught.value.code == "mock_account_disabled"
