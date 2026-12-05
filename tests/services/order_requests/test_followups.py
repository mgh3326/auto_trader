"""hk 8493 — follow-ups of PR #3009 on the mock paths of board order requests.

No database and no broker: the order request service and gateways are real; the
KIS broker POST, the paper broker and the ledgers are fakes that record calls.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core import config as config_module
from app.mcp_server.tooling import order_execution
from app.services import kiwoom_mock_place
from app.services.brokers.kis.pre_send import PreSendFreshnessError
from app.services.mock_strategy import us_broker as us_broker_module
from app.services.order_requests import mock as mock_paths
from app.services.order_requests import service
from app.services.order_requests.store import NewRequest
from app.services.order_requests.vocabulary import OrderRequestRefused
from app.services.order_send_intent_service import (
    DuplicateOrderIntent,
    OrderSendIntentService,
)
from tests.services.order_proposals.order_request_support import (
    KR_MOCK_ID,
    US_MOCK_ID,
    FakeDb,
    FakeStore,
    command,
    make_deps,
)
from tests.services.order_proposals.test_order_request_mock_paths import (
    REF,
    US_NOW,
    _alpaca,
    _Journal,
    _order,
    _Paper,
    _send,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ET = ZoneInfo("America/New_York")


# ----------------------------------------------- 1: KIS mock duplicate intent ---


class _Intents:
    """In-memory ``review.order_send_intents`` behind the real service calls."""

    held: dict[tuple[str, str], int] = {}

    def __init__(self, db: Any) -> None:
        pass

    async def reserve(self, *, account_scope, idempotency_key, **kwargs):
        if (account_scope, idempotency_key) in self.held:
            raise DuplicateOrderIntent("already reserved")
        self.held[(account_scope, idempotency_key)] = len(self.held) + 1
        return self.held[(account_scope, idempotency_key)]

    async def reserve_board_mock(self, *, idempotency_key, symbol, side):
        existing = self.held.get(("kis_mock", idempotency_key))
        if existing is not None:
            raise DuplicateOrderIntent("already reserved", reservation_id=existing)
        return await self.reserve(
            account_scope="kis_mock", idempotency_key=idempotency_key
        )

    async def reservation_id(self, *, account_scope, idempotency_key):
        return self.held.get((account_scope, idempotency_key))

    async def release_if_matches(self, *, account_scope, idempotency_key, **kwargs):
        return 1 if self.held.pop((account_scope, idempotency_key), None) else 0


class _KisBroker:
    """The one KIS broker POST; every call is recorded."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.posts = 0

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.posts += 1
        if not isinstance(self.error, PreSendFreshnessError):
            kwargs["send_outcome"].mark_dispatched()
        if self.error is not None:
            raise self.error
        return {"rt_cd": "0", "odno": "0000123"}


@pytest.fixture
def kis_path(monkeypatch):
    """The real ``_place_order_impl`` up to a fake broker POST."""
    _Intents.held = {}

    @contextlib.asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(config_module, "validate_kis_mock_config", lambda *a: [])
    monkeypatch.setattr(order_execution, "_order_session_factory", lambda: session)
    monkeypatch.setattr(order_execution, "OrderSendIntentService", _Intents)
    monkeypatch.setattr(order_execution, "record_signal", AsyncMock())
    monkeypatch.setattr(order_execution, "mark_signal_outcome", AsyncMock())
    monkeypatch.setattr(order_execution, "_record_order_history", AsyncMock())
    monkeypatch.setattr(
        order_execution, "_fetch_current_price", AsyncMock(return_value=70000.0)
    )
    monkeypatch.setattr(
        order_execution,
        "_build_preview",
        AsyncMock(
            return_value={
                "symbol": "005930",
                "side": "buy",
                "order_type": "limit",
                "price": 70000.0,
                "quantity": 10,
                "estimated_value": 700000.0,
                "fee": 0,
            }
        ),
    )
    monkeypatch.setattr(
        order_execution,
        "_check_balance_and_warn",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(
        order_execution, "evaluate_sector_concentration", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        "app.mcp_server.tooling.kis_mock_ledger._fetch_kis_mock_baseline_qty",
        AsyncMock(return_value=None),
    )

    def broker(error: Exception | None) -> _KisBroker:
        post = _KisBroker(error)
        monkeypatch.setattr(order_execution, "_execute_order", post)
        return post

    return broker


def _deps(store: FakeStore) -> service.Deps:
    return make_deps(FakeDb(), store=store, mock_send=mock_paths.prepared_mock_send)


async def test_a_kis_duplicate_replays_the_first_outcome(kis_path) -> None:
    post, store = kis_path(httpx.ReadTimeout("slow")), FakeStore()
    deps = _deps(store)

    first = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps
    )
    second = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000002"), deps=deps
    )

    assert first["outcome"] == "uncertain"
    assert second["outcome"] == "uncertain"  # never "rejected": it may rest
    assert second["detail"]["reason"] == "duplicate_order_intent"
    assert second["detail"]["replayed_from"] == "req-00000001"
    held = {
        k: v
        for k, v in first["detail"].items()
        if k not in {"reserved_intent_key", "reserved_intent_id"}
    }
    assert held.items() <= second["detail"].items()
    assert post.posts == 1
    # A third request still answers from the send that holds the reservation.
    third = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000003"), deps=deps
    )
    assert third["detail"]["replayed_from"] == "req-00000001"
    assert post.posts == 1


@pytest.mark.parametrize("reservation_visible_before_cash", [True, False])
async def test_kis_duplicate_replays_when_first_order_reserved_the_cash(
    kis_path, monkeypatch, reservation_visible_before_cash
) -> None:
    post, store = kis_path(None), FakeStore()
    balance = AsyncMock(side_effect=[(None, None), (None, {"success": False})])
    monkeypatch.setattr(order_execution, "_check_balance_and_warn", balance)
    record = AsyncMock(return_value={"success": True, "status": "accepted"})
    monkeypatch.setattr(
        "app.mcp_server.tooling.kis_mock_ledger._record_kis_mock_order", record
    )
    deps = _deps(store)

    first = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps
    )
    if not reservation_visible_before_cash:
        monkeypatch.setattr(
            _Intents,
            "reservation_id",
            AsyncMock(side_effect=[None, first["detail"]["reserved_intent_id"]]),
        )
    second = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000002"), deps=deps
    )

    assert first["outcome"] == second["outcome"] == "accepted"
    assert second["detail"]["replayed_from"] == "req-00000001"
    assert post.posts == 1
    assert (
        record.await_args.kwargs["extra_metadata"]["board_request_ref"]
        == first["mock_ref"]
    )
    assert balance.await_count == (1 if reservation_visible_before_cash else 2)


@pytest.mark.parametrize("blocked_at", ["holdings", "preview", "reserve"])
async def test_board_kis_replays_before_mutable_checks_or_at_insert_conflict(
    kis_path, monkeypatch, blocked_at
):
    post, store = kis_path(None), FakeStore()
    monkeypatch.setattr(
        "app.mcp_server.tooling.kis_mock_ledger._record_kis_mock_order",
        AsyncMock(return_value={"success": True, "status": "accepted"}),
    )
    real_place = order_execution._place_order_impl

    async def place(**kwargs):
        kwargs["side"] = "sell" if blocked_at == "holdings" else "buy"
        return await real_place(**kwargs)

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    sell = AsyncMock(return_value=(10.0, 60000.0, None))
    monkeypatch.setattr(order_execution, "_validate_sell_side", sell)
    deps = _deps(store)
    first = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps
    )
    if blocked_at == "holdings":
        sell.return_value = (0, 0, {"success": False})
    elif blocked_at == "preview":
        order_execution._build_preview.side_effect = ValueError("quote moved")
    else:
        monkeypatch.setattr(_Intents, "reservation_id", AsyncMock(return_value=None))

    second = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000002"), deps=deps
    )

    assert first["outcome"] == second["outcome"] == "accepted"
    assert second["detail"]["replayed_from"] == "req-00000001"
    assert post.posts == 1
    if blocked_at == "holdings":
        sell.assert_awaited_once()
    if blocked_at == "preview":
        order_execution._build_preview.assert_awaited_once()


@pytest.mark.parametrize("refusal", ["holdings", "preview"])
async def test_board_kis_rechecks_reservation_after_mutable_refusal(
    kis_path, monkeypatch, refusal
):
    post, store = kis_path(None), FakeStore()
    monkeypatch.setattr(
        "app.mcp_server.tooling.kis_mock_ledger._record_kis_mock_order",
        AsyncMock(return_value={"success": True, "status": "accepted"}),
    )
    real_place = order_execution._place_order_impl

    async def place(**kwargs):
        kwargs["side"] = "sell" if refusal == "holdings" else "buy"
        return await real_place(**kwargs)

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    sell = AsyncMock(return_value=(10.0, 60000.0, None))
    monkeypatch.setattr(order_execution, "_validate_sell_side", sell)
    deps = _deps(store)
    first = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps
    )
    probe = AsyncMock(side_effect=[None, first["detail"]["reserved_intent_id"]])
    monkeypatch.setattr(_Intents, "reservation_id", probe)
    if refusal == "holdings":
        sell.return_value = (0, 0, {"success": False})
    else:
        order_execution._build_preview.side_effect = ValueError("quote moved")

    second = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000002"), deps=deps
    )

    assert first["outcome"] == second["outcome"] == "accepted"
    assert second["detail"]["replayed_from"] == "req-00000001"
    assert probe.await_count == 2
    assert probe.await_args_list[0] == probe.await_args_list[1]
    assert post.posts == 1


@pytest.mark.parametrize("first_outcome", ["accepted", "rejected"])
async def test_a_kis_duplicate_replays_the_stored_result_of_the_holder(
    monkeypatch, first_outcome
) -> None:
    sends: list[str] = []

    async def place(**kwargs):
        tracker = kwargs["send_outcome"]
        sends.append(kwargs["reason"])
        if len(sends) == 1:
            tracker.reserved_intent_key = "day-key"
            tracker.reserved_intent_id = 1
            return {
                "success": first_outcome == "accepted",
                "correlation_id": "c1",
                "ledger_id": 41,
                "error_code": None if first_outcome == "accepted" else "broker",
            }
        tracker.duplicate_intent_key = "day-key"
        tracker.duplicate_intent_id = 1
        return {"success": False, "error": "duplicate order intent"}

    monkeypatch.setattr(config_module, "validate_kis_mock_config", lambda *a: [])
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    deps = _deps(FakeStore())

    first = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps
    )
    second = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000002"), deps=deps
    )

    assert second["outcome"] == first["outcome"]
    assert second["success"] is first["success"]
    assert second["detail"]["ledger_id"] == 41
    assert "reserved_intent_key" not in second["detail"]


async def test_a_kis_duplicate_of_another_surface_is_uncertain(kis_path) -> None:
    post, store = kis_path(httpx.ReadTimeout("slow")), FakeStore()
    deps = _deps(store)
    await service.create(command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps)
    # The holder is unknown here (e.g. the public MCP tool reserved the key).
    store.results.clear()

    body = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000002"), deps=deps
    )

    assert body["outcome"] == "uncertain"
    assert body["detail"]["reason"] == "duplicate_order_intent"
    assert "replayed_from" not in body["detail"]
    assert post.posts == 1


async def test_a_released_kis_reservation_is_not_a_holder(kis_path) -> None:
    post, store = kis_path(PreSendFreshnessError(["stale_quote"])), FakeStore()
    deps = _deps(store)

    body = await service.create(
        command(KR_MOCK_ID, "kis_mock", "req-00000001"), deps=deps
    )

    assert body["outcome"] == "rejected"  # proven unsent, reservation released
    assert "reserved_intent_key" not in body["detail"]
    assert _Intents.held == {}
    assert post.posts == 1


# ---------------------------------------------- 2: Alpaca netting refusals ---


def _row(side: str, status: str, **meta: Any) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=meta.pop("symbol", "AAPL"),
        side=side,
        status=status,
        episode_id=meta.pop("episode_id", "ep-1"),
        opened_at=meta.pop("opened_at", None),
        meta=meta,
    )


class _BookJournal(_Journal):
    def __init__(self, rows: list | None = None, error: Exception | None = None):
        super().__init__()
        self.rows, self.error = rows or [], error
        self.updates: list[dict] = []

    async def list_orders(self, *, venue, account_ref):
        assert venue == "alpaca_paper" and account_ref.startswith("alpaca_paper:")
        if self.error is not None:
            raise self.error
        return self.rows

    async def update(self, client_order_id, *, status, broker_order_id=None, meta=None):
        self.updates.append({"status": status, "meta": meta})
        await super().update(
            client_order_id, status=status, broker_order_id=broker_order_id
        )


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        # A filled ROB-1474 short the paper account still holds.
        ([_row("short", "filled", filled_qty="5")], "opposite_open_short"),
        # Partly covered.
        (
            [
                _row("short", "filled", filled_qty="5"),
                _row("cover", "filled", filled_qty="2"),
            ],
            "opposite_open_short",
        ),
        ([_row("short", "uncertain")], "opposite_short_unresolved"),
        (
            [
                _row("short", "filled", filled_qty="5"),
                _row("cover", "sending"),
            ],
            "opposite_short_unresolved",
        ),
        (
            [
                _row("short", "filled", symbol="OLD", filled_qty="5"),
                _row(
                    "cover",
                    "filled",
                    symbol="OLD",
                    filled_qty="5",
                    symbol_change={"from": "OLD", "to": "AAPL"},
                ),
                _row(
                    "short", "filled", symbol="OLD", filled_qty="2", episode_id="ep-2"
                ),
            ],
            "opposite_open_short",
        ),
        ([_row("sell", "sending")], "opposite_open_order"),
        (
            [
                _row("short", "filled", symbol="OLD", filled_qty="5"),
                _row(
                    "cover",
                    "partially_filled",
                    symbol="OLD",
                    filled_qty="2",
                    broker_terminal=True,
                    symbol_change={"from": "OLD", "to": "AAPL"},
                ),
            ],
            "opposite_open_short",
        ),
        (
            [
                _row(
                    "sell",
                    "uncertain",
                    symbol="OLD",
                    symbol_change={"from": "OLD", "to": "AAPL"},
                )
            ],
            "opposite_open_order",
        ),
    ],
)
async def test_an_open_short_or_unresolved_sell_refuses_before_any_send(
    monkeypatch, rows, reason
) -> None:
    paper, journal = _Paper(), _BookJournal(rows)
    _alpaca(monkeypatch, paper, journal)

    with pytest.raises(OrderRequestRefused) as caught:
        await _send("alpaca_paper", US_MOCK_ID)

    assert (caught.value.code, caught.value.reason) == (
        "mock_preflight_refused",
        reason,
    )
    assert paper.submitted == []
    assert [call[0] for call in journal.calls] == ["lock"]


@pytest.mark.parametrize(
    "rows",
    [
        [_row("short", "closed", filled_qty="5")],
        [
            _row("short", "filled", filled_qty="5"),
            _row("cover", "filled", filled_qty="5"),
        ],
        [_row("short", "rejected", filled_qty="0")],
        [_row("short", "filled", filled_qty="5", symbol="MSFT")],
        [_row("sell", "planned")],
        [_row("buy", "uncertain")],
    ],
)
async def test_a_settled_or_unrelated_journal_does_not_block(monkeypatch, rows) -> None:
    paper, journal = _Paper(), _BookJournal(rows)
    _alpaca(monkeypatch, paper, journal)

    outcome, _ = await _send("alpaca_paper", US_MOCK_ID)

    assert outcome == "accepted" and len(paper.submitted) == 1


async def test_an_unreadable_journal_refuses_before_any_send(monkeypatch) -> None:
    paper = _Paper()
    _alpaca(monkeypatch, paper, _BookJournal(error=RuntimeError("db")))

    with pytest.raises(OrderRequestRefused) as caught:
        await _send("alpaca_paper", US_MOCK_ID)

    assert caught.value.reason == "journal_read_failed"
    assert paper.submitted == []


# ------------------------------------------ 3: session window and plan expiry ---


async def _refusal(monkeypatch, paper: _Paper, now: datetime) -> OrderRequestRefused:
    journal = _BookJournal()
    _alpaca(monkeypatch, paper, journal)
    monkeypatch.setattr(mock_paths, "_now", lambda: now, raising=False)

    with pytest.raises(OrderRequestRefused) as caught:
        await _send("alpaca_paper", US_MOCK_ID)

    assert paper.submitted == []
    assert [call[0] for call in journal.calls] in ([], ["lock"])
    return caught.value


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 7, 8, 0, tzinfo=ET),  # pre-market
        datetime(2026, 12, 7, 16, 30, tzinfo=ET),  # after hours
        datetime(2026, 12, 5, 11, 0, tzinfo=ET),  # Saturday
    ],
)
async def test_a_closed_session_refuses_before_any_send(monkeypatch, now) -> None:
    paper = _Paper()
    account = AsyncMock(wraps=paper.get_account)
    monkeypatch.setattr(paper, "get_account", account)
    refused = await _refusal(monkeypatch, paper, now)
    account.assert_not_awaited()
    assert (refused.code, refused.reason) == (
        "mock_preflight_refused",
        "us_session_closed",
    )


async def test_an_expired_plan_refuses_before_any_send(monkeypatch) -> None:
    expiry = (await _order(US_MOCK_ID)).expiry
    # Inside the regular session, one second after the plan expired.
    refused = await _refusal(
        monkeypatch, _Paper(), expiry.astimezone(ET) + timedelta(seconds=1)
    )
    assert refused.code == "plan_expired"


class _Clock(_Paper):
    def __init__(self, *, is_open: bool, skew: timedelta) -> None:
        super().__init__()
        self.is_open, self.skew = is_open, skew

    async def get_clock(self):
        clock = await super().get_clock()
        return clock.model_copy(
            update={"is_open": self.is_open, "timestamp": US_NOW + self.skew}
        )


@pytest.mark.parametrize(
    ("paper", "reason"),
    [
        (_Clock(is_open=False, skew=timedelta(0)), "paper_market_closed"),
        (_Clock(is_open=True, skew=timedelta(minutes=5)), "paper_clock_stale"),
    ],
)
async def test_the_paper_clock_must_agree(monkeypatch, paper, reason) -> None:
    refused = await _refusal(monkeypatch, paper, US_NOW)
    assert (refused.code, refused.reason) == ("mock_preflight_refused", reason)


@pytest.mark.parametrize(
    ("later", "reason"),
    [
        (datetime(2026, 12, 7, 16, 0, 1, tzinfo=ET), "us_session_closed"),
        (None, "plan_expired"),
    ],
)
async def test_a_window_lost_after_the_claim_is_a_proven_no_order(
    monkeypatch, later, reason
) -> None:
    if later is None:
        later = (await _order(US_MOCK_ID)).expiry.astimezone(ET) + timedelta(seconds=1)
    paper, journal = _Paper(), _BookJournal()
    _alpaca(monkeypatch, paper, journal)
    clock = [US_NOW]
    monkeypatch.setattr(mock_paths, "_now", lambda: clock[0], raising=False)
    claim = journal.claim

    async def claim_then_time_passes(client_order_id):
        claimed = await claim(client_order_id)
        clock[0] = later
        return claimed

    journal.claim = claim_then_time_passes

    outcome, detail = await _send("alpaca_paper", US_MOCK_ID)

    assert (outcome, detail["reason"]) == ("rejected", reason)
    assert paper.submitted == []
    assert journal.updates[-1]["status"] == "rejected"
    assert journal.updates[-1]["meta"]["no_order_proven"] is True


# ------------------------------------------------ 4: read-only leg status ---


def _status_module() -> Any:
    from app.services.order_requests import status

    return status


class _Rows:
    def __init__(self, rows: list) -> None:
        self.rows = rows

    def all(self) -> list:
        return self.rows


class _LedgerDb:
    """Answers one ledger SELECT; any other statement fails the test."""

    def __init__(self, rows: list) -> None:
        self.rows, self.statements = rows, []

    async def scalars(self, stmt):
        self.statements.append(str(stmt))
        return _Rows(self.rows)

    async def execute(self, stmt):
        self.statements.append(str(stmt))
        return _Rows(self.rows)


@pytest.fixture
def broker_traps(monkeypatch):
    calls: list[str] = []

    def trap(name):
        def spy(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"broker surface reached: {name}")

        return spy

    monkeypatch.setattr(order_execution, "_place_order_impl", trap("kis"))
    monkeypatch.setattr(kiwoom_mock_place, "place_kiwoom_mock_order", trap("kiwoom"))
    monkeypatch.setattr(us_broker_module, "UsPaperBroker", trap("alpaca"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", trap("http"))
    return calls


async def _stored(account: str, outcome: str | None, detail: dict) -> FakeStore:
    store = FakeStore()
    await store.insert_request(
        None,
        NewRequest(
            request_id="req-00000001",
            plan_id=US_MOCK_ID,
            plan_version=3,
            market="us",
            symbol="AAPL",
            account=account,
            account_type="mock",
            side="buy",
            limit_price=Decimal("190"),
            quantity=Decimal("3"),
            strategy="level_plan.x",
            requested_by="board:operator@example.com",
            proposal_id=None,
            mock_ref=REF,
            order_snapshot={},
        ),
    )
    if outcome is not None:
        await store.insert_result(
            None,
            request_id="req-00000001",
            kind="mock_send",
            outcome=outcome,
            detail=detail,
        )
    return store


@pytest.mark.parametrize(
    ("account", "detail", "row", "expected"),
    [
        (
            "alpaca_paper",
            {"client_order_id": REF},
            SimpleNamespace(
                client_order_id=REF,
                status="uncertain",
                broker_order_id=None,
                meta={},
            ),
            {"status": "uncertain", "broker_order_bound": False},
        ),
        (
            "kis_mock",
            {"ledger_id": 41},
            SimpleNamespace(
                id=41,
                correlation_id="c1",
                status="accepted",
                lifecycle_state="accepted",
                order_no="0000123",
                quantity=Decimal("10"),
            ),
            {"ledger_id": 41, "broker_order_bound": True},
        ),
        (
            "kiwoom_mock",
            {"client_order_id": "kwoomm-1"},
            SimpleNamespace(
                id=9,
                client_order_id="kwoomm-1",
                status="filled",
                lifecycle_state="filled",
                broker_order_id="000012",
                filled_qty=Decimal("10"),
                trading_day="20261207",
            ),
            {"status": "filled", "filled_qty": "10"},
        ),
    ],
)
async def test_status_maps_a_request_to_its_ledger_evidence_without_sending(
    broker_traps, account, detail, row, expected
) -> None:
    store = await _stored(account, "uncertain", detail)
    db = _LedgerDb([row])

    found = await _status_module().read_status(db, "req-00000001", store=store)

    assert found is not None
    assert found["evidence_state"] == "found" and found["evidence_reason"] is None
    (leg,) = found["evidence"]
    assert expected.items() <= leg.items()
    assert "000012" not in str(found) and "0000123" not in str(found)
    assert broker_traps == []
    assert db.statements and all(s.lstrip().startswith("SELECT") for s in db.statements)
    assert store.writes == [("request", "req-00000001"), ("result", "req-00000001")]


async def test_status_of_a_lost_result_is_unresolved_never_no_order(
    broker_traps,
) -> None:
    store = await _stored("alpaca_paper", None, {})
    db = _LedgerDb([])

    found = await _status_module().read_status(db, "req-00000001", store=store)

    assert found is not None
    assert (found["outcome"], found["evidence_state"]) == ("unresolved", "not_found")
    assert found["evidence_reason"] == "no_ledger_row"
    assert broker_traps == []


async def test_status_of_an_unknown_request_id_reads_nothing() -> None:
    db = _LedgerDb([])
    assert await _status_module().read_status(db, "req-none", store=FakeStore()) is None
    assert db.statements == []


async def test_status_cli_reads_in_a_read_only_transaction(monkeypatch) -> None:
    from scripts import order_request_status as cli

    request_status = _status_module()

    statements: list[str] = []

    class Db:
        async def execute(self, stmt):
            statements.append(str(stmt))

        async def rollback(self):
            statements.append("rollback")

    @contextlib.asynccontextmanager
    async def sessions():
        yield Db()

    monkeypatch.setattr(request_status, "read_status", AsyncMock(return_value=None))

    assert await cli.read("req-00000001", sessions=sessions) is None
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[-1] == "rollback"


class _BoundLedgerDb(_LedgerDb):
    """A row is visible only if the SELECT binds it to its owning request."""

    def __init__(self, row, expected_binding):
        super().__init__([row])
        self.expected_binding = expected_binding

    async def scalars(self, stmt):
        return await self.execute(stmt)

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        if (
            ".reason =" in sql or ".extra_metadata" in sql
        ) and self.expected_binding in stmt.compile().params.values():
            return _Rows(self.rows)
        if ".correlation_id =" in sql:
            return _Rows(self.rows)
        return _Rows([])


def _kis_row():
    return SimpleNamespace(
        id=41,
        correlation_id="same-day-key",
        status="accepted",
        lifecycle_state="accepted",
        order_no="0000123",
        quantity=Decimal("10"),
    )


async def test_status_does_not_bind_a_kis_order_by_shared_correlation(broker_traps):
    store = await _stored("kis_mock", "uncertain", {"correlation_id": "same-day-key"})
    db = _BoundLedgerDb(_kis_row(), "order_request unrelated plan 1")

    found = await _status_module().read_status(db, "req-00000001", store=store)

    assert found["evidence"] == []
    assert broker_traps == []


@pytest.mark.parametrize("replayed", [False, True])
async def test_status_uses_the_kis_reservation_owner_binding(broker_traps, replayed):
    from dataclasses import replace

    detail = {"duplicate_intent_key": "day-key", "duplicate_intent_id": 1}
    if replayed:
        detail.update(replayed_from="owner-0000001", correlation_id="same-day-key")
    store = await _stored("kis_mock", "uncertain", detail)
    duplicate = store.requests["req-00000001"]
    await store.insert_request(
        None,
        replace(
            duplicate, request_id="owner-0000001", plan_id=101, mock_ref="orq-owner"
        ),
    )
    await store.insert_result(
        None,
        request_id="owner-0000001",
        kind="mock_send",
        outcome="accepted",
        detail={"reserved_intent_key": "day-key", "reserved_intent_id": 1},
    )
    await store.insert_request(
        None, replace(duplicate, request_id="later-0000001", mock_ref="orq-later")
    )
    await store.insert_result(
        None,
        request_id="later-0000001",
        kind="mock_send",
        outcome="accepted",
        detail={"reserved_intent_key": "day-key", "reserved_intent_id": 2},
    )
    db = _BoundLedgerDb(_kis_row(), "orq-owner")

    found = await _status_module().read_status(db, "req-00000001", store=store)

    assert found["evidence"][0]["ledger_id"] == 41
    assert ".extra_metadata" in db.statements[-1]
    assert broker_traps == []


@pytest.mark.parametrize("account", ["kiwoom_mock", "kiwoom_mock_us"])
async def test_status_finds_kiwoom_place_evidence_without_a_result(
    broker_traps, account
):
    store = await _stored(account, None, {})
    row = SimpleNamespace(
        id=19,
        client_order_id="kwoomm-1",
        status="accepted",
        lifecycle_state="accepted",
        broker_order_id="000012",
        filled_qty=Decimal("0"),
        trading_day="20261207",
    )
    db = _BoundLedgerDb(row, f"order_request {REF}")

    found = await _status_module().read_status(db, "req-00000001", store=store)

    assert found["outcome"] == "unresolved"
    assert found["evidence"][0]["ledger_id"] == 19
    assert store.writes == [("request", "req-00000001")]
    assert broker_traps == []


async def test_status_does_not_attach_a_reused_kiwoom_client_id(broker_traps):
    store = await _stored("kiwoom_mock", "rejected", {"client_order_id": "kwoomm-1"})
    db = _LedgerDb([])
    await _status_module().read_status(db, "req-00000001", store=store)
    assert ".reason =" in db.statements[-1]
    assert ".client_order_id =" not in db.statements[-1]


@pytest.mark.parametrize("has_result", [True, False])
async def test_status_does_not_treat_kis_reason_text_as_ownership(
    broker_traps, has_result
):
    store = await _stored(
        "kis_mock",
        "accepted" if has_result else None,
        {"ledger_id": 41} if has_result else {},
    )
    db = _LedgerDb([])
    await _status_module().read_status(db, "req-00000001", store=store)
    sql = db.statements[-1]
    assert ".reason =" not in sql
    assert (".id =" if has_result else ".extra_metadata") in sql


async def test_status_leaves_a_key_only_duplicate_unbound_after_reuse(broker_traps):
    from dataclasses import replace

    store = await _stored("kis_mock", "uncertain", {"duplicate_intent_key": "day-key"})
    later = replace(store.requests["req-00000001"], request_id="later-0000001")
    await store.insert_request(None, later)
    await store.insert_result(
        None,
        request_id=later.request_id,
        kind="mock_send",
        outcome="accepted",
        detail={"reserved_intent_key": "day-key"},
    )
    db = _BoundLedgerDb(
        _kis_row(), f"order_request {later.request_id} plan {later.plan_id}"
    )

    found = await _status_module().read_status(db, "req-00000001", store=store)

    assert found["evidence"] == []
    assert db.statements == []


async def test_historical_ticker_change_does_not_apply_to_a_reused_ticker():
    rows = [
        _row("short", "filled", symbol="OLD", filled_qty="5"),
        _row(
            "cover",
            "filled",
            symbol="OLD",
            filled_qty="5",
            symbol_change={
                "from": "OLD",
                "to": "AAPL",
                "verified_at": "2026-12-01T15:00:00+00:00",
            },
        ),
        _row(
            "short",
            "filled",
            symbol="OLD",
            filled_qty="2",
            episode_id="ep-2",
            opened_at=datetime.fromisoformat("2026-12-02T15:00:00+00:00"),
        ),
    ]
    assert mock_paths._journal_opposition(rows, "AAPL") is None
    assert mock_paths._journal_opposition(rows, "OLD") == "opposite_open_short"


async def test_board_reservation_reads_locked_conflict_before_ending_transaction():
    db = SimpleNamespace(
        scalar=AsyncMock(side_effect=[None, 75]),
        rollback=AsyncMock(),
        commit=AsyncMock(),
    )
    with pytest.raises(DuplicateOrderIntent) as caught:
        await OrderSendIntentService(db).reserve_board_mock(
            idempotency_key="day-key", symbol="005930", side="sell"
        )
    assert caught.value.reservation_id == 75
    insert_stmt, select_stmt = [call.args[0] for call in db.scalar.await_args_list]
    assert "ON CONFLICT ON CONSTRAINT uq_order_send_intent_scope_key" in str(
        insert_stmt
    )
    assert "WHERE false RETURNING" in str(insert_stmt)
    assert "order_send_intents.idempotency_key =" in str(select_stmt)
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
