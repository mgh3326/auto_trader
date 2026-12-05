"""hk 8471 test support: stored plan rows, a read-only fake session, a fake store.

The fake session answers exactly the level plan read statements and the stored
quote query, so the preview and create tests run the real plan reader, row
mapping and order shaping without a database.
"""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from app.services.level_plans import service as level_service
from app.services.order_requests import service
from app.services.order_requests.store import NewRequest, StoredRequest

KST = ZoneInfo("Asia/Seoul")
#: A Monday inside the KRX regular session.
NOW = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
EXPIRY = datetime(2026, 12, 11, 23, 59, tzinfo=KST)
EMAIL = "operator@example.com"
RULE = "level-plan-v2-rule-1"
STRATEGY = f"level_plan.{RULE}"
PROPOSAL_ID = uuid.UUID("00000000-0000-0000-0000-000000008471")

KR_BUY_ID = 101
US_MOCK_ID = 102
KR_REDUCE_ID = 103
KR_MOCK_ID = 104
UPBIT_ID = 105
US_REDUCE_ID = 106


def plan_row(plan_id: int, **overrides: Any) -> SimpleNamespace:
    """One ``public.level_plans`` row as the v2 reader selects it (KR live buy)."""
    values: dict[str, Any] = {
        "id": plan_id,
        "batch_id": 7,
        "market": "kr",
        "symbol": "005930",
        "plan_version": 3,
        "state": "active",
        "reason_code": None,
        "rationale_codes": ["support_zone"],
        "quote_currency": "KRW",
        "quantity": Decimal("10"),
        "notional": Decimal("700000"),
        "sell_target_price": Decimal("76000"),
        "stop_price": Decimal("67000"),
        "invalidation_price": Decimal("66000"),
        "valid_until": EXPIRY,
        "budget": Decimal("1000000"),
        "budget_source": "watchlist",
        "data_cutoff": NOW - timedelta(hours=14),
        "last_bar_at": NOW - timedelta(hours=14),
        "mock_only": False,
        "atr": Decimal("1500"),
        "support_price": Decimal("68000"),
        "resistance_price": Decimal("76000"),
        "reason_detail": None,
        "input_sha256": "0" * 64,
        "buy_limit_price": Decimal("70000"),
        "buy_max_price": Decimal("70500"),
        "scoring_run_id": "11111111-1111-1111-1111-111111111111",
        "session": "krx_regular",
        "venue": "KRX",
        "account_type": "live",
        "side": "buy",
        "rule_version": RULE,
        "horizon": "short",
        "trigger_kind": "ask_at_or_below",
        "trigger_params": {"price": "70000"},
        "price_method": "limit_at_plan",
        "price_lower": Decimal("70000"),
        "price_upper": Decimal("70500"),
        "price_params": None,
        "judgement": None,
        "thesis_state": None,
        "next_review_date": None,
        "scoring_board": "buy",
        "scoring_rank": 1,
        "scoring_score": "0.8",
        "held": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def us_row(plan_id: int = US_MOCK_ID, **overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "market": "us",
        "symbol": "AAPL",
        "quote_currency": "USD",
        "quantity": Decimal("3"),
        "notional": Decimal("570"),
        "sell_target_price": Decimal("210"),
        "stop_price": Decimal("182"),
        "invalidation_price": Decimal("180"),
        "buy_limit_price": Decimal("190.00"),
        "buy_max_price": Decimal("191.00"),
        "price_lower": Decimal("190.00"),
        "price_upper": Decimal("191.00"),
        "trigger_params": {"price": "190"},
        "session": "us_regular",
        "venue": "US",
        "account_type": "mock",
        "mock_only": True,
    }
    values.update(overrides)
    return plan_row(plan_id, **values)


def reduce_row(plan_id: int = KR_REDUCE_ID, **overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "side": "reduce",
        "quantity": Decimal("5"),
        "buy_limit_price": None,
        "buy_max_price": None,
        "trigger_kind": "bid_target_or_stop",
        "trigger_params": {"target_price": "76000", "stop_price": "67000"},
        "price_method": "limit_at_bid",
        "price_lower": Decimal("66400"),
        "price_upper": Decimal("76000"),
        "price_params": {"stop_price": "67000", "max_slippage_bps": "100"},
    }
    values.update(overrides)
    return plan_row(plan_id, **values)


def default_rows() -> dict[int, SimpleNamespace]:
    return {
        KR_BUY_ID: plan_row(KR_BUY_ID),
        US_MOCK_ID: us_row(),
        KR_REDUCE_ID: reduce_row(),
        KR_MOCK_ID: plan_row(KR_MOCK_ID, account_type="mock", mock_only=True),
        UPBIT_ID: plan_row(
            UPBIT_ID,
            market="upbit",
            symbol="KRW-BTC",
            session="crypto_24h",
            venue="UPBIT",
            quantity=Decimal("0.001"),
            notional=Decimal("100000"),
            price_lower=Decimal("100000000"),
            price_upper=Decimal("100500000"),
        ),
        US_REDUCE_ID: reduce_row(
            US_REDUCE_ID,
            market="us",
            symbol="AAPL",
            quote_currency="USD",
            session="us_regular",
            venue="US",
            account_type="mock",
            mock_only=True,
            price_lower=Decimal("180"),
            price_upper=Decimal("210"),
        ),
    }


class _Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def first(self) -> Any:
        return self.value

    def scalar(self) -> Any:
        return self.value


class FakeDb:
    """Answers the plan and quote reads; any other statement fails the test."""

    def __init__(
        self,
        rows: dict[int, SimpleNamespace] | None = None,
        *,
        latest: dict[int, int] | None = None,
        batch_params: dict[str, Any] | None = None,
        quote: SimpleNamespace | None = None,
    ) -> None:
        self.rows = default_rows() if rows is None else rows
        self.latest = latest or {}
        self.batch_params = batch_params or {}
        self.quote = quote
        self.statements: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self._last_row: SimpleNamespace | None = None

    async def execute(self, stmt: Any, params: dict | None = None) -> _Result:
        sql = str(stmt).strip()
        self.statements.append(sql)
        if sql == "SET TRANSACTION READ ONLY":
            return _Result(None)
        if stmt is level_service._PLAN_BY_ID:
            self._last_row = self.rows.get(params["plan_id"])
            return _Result(self._last_row)
        if stmt is level_service._BATCH_BY_ID:
            row = self._last_row
            return _Result(
                SimpleNamespace(
                    id=params["batch_id"],
                    market=row.market,
                    cutoff_at=row.data_cutoff,
                    rules_version="level-plan-v1",
                    params=self.batch_params,
                )
            )
        if stmt is level_service._LATEST_VERSION:
            row = self._last_row
            return _Result(self.latest.get(row.id, row.plan_version))
        if sql.startswith("SELECT") and "candles_1m" in sql:
            return _Result(self.quote)
        raise AssertionError(f"unexpected statement: {sql[:80]}")

    @contextlib.asynccontextmanager
    async def begin_nested(self):
        yield

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def add(self, *args: Any) -> None:
        raise AssertionError("a plan read must not write")


def quote_bar(close: str = "70200", venue: str = "KRX") -> SimpleNamespace:
    return SimpleNamespace(
        bar_start=NOW - timedelta(minutes=2),
        close=Decimal(close),
        first_received_at=NOW - timedelta(seconds=55),
        venue=venue,
        source="KIS",
    )


class FakeStore:
    """In-memory ``review.order_requests``; every write is recorded."""

    def __init__(self) -> None:
        self.requests: dict[str, NewRequest] = {}
        self.results: dict[str, tuple[str, str, dict]] = {}
        self.writes: list[tuple[str, str]] = []
        self.locked: list[str] = []

    async def lock_request(self, db: Any, request_id: str) -> None:
        self.locked.append(request_id)

    async def read_request(self, db: Any, request_id: str) -> StoredRequest | None:
        new = self.requests.get(request_id)
        if new is None:
            return None
        result = self.results.get(request_id)
        return StoredRequest(
            request_id=new.request_id,
            plan_id=new.plan_id,
            plan_version=new.plan_version,
            account=new.account,
            account_type=new.account_type,
            proposal_id=new.proposal_id,
            mock_ref=new.mock_ref,
            order_snapshot=dict(new.order_snapshot),
            outcome=None if result is None else result[1],
            detail=None if result is None else dict(result[2]),
        )

    async def read_intent_owner(self, db: Any, *, account: str, intent_key: str) -> Any:
        from app.services.order_requests.store import IntentOwner

        for request_id, (_, outcome, detail) in reversed(self.results.items()):
            if (
                self.requests[request_id].account == account
                and detail.get("reserved_intent_key") == intent_key
            ):
                return IntentOwner(request_id, outcome, dict(detail))
        return None

    async def insert_request(self, db: Any, request: NewRequest) -> None:
        assert request.request_id not in self.requests
        self.requests[request.request_id] = request
        self.writes.append(("request", request.request_id))

    async def insert_result(
        self, db: Any, *, request_id: str, kind: str, outcome: str, detail: dict
    ) -> None:
        assert request_id in self.requests and request_id not in self.results
        self.results[request_id] = (kind, outcome, dict(detail))
        self.writes.append(("result", request_id))


class Spy:
    """Records calls; returns a fixed value or raises a fixed error."""

    def __init__(self, value: Any = None, error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.calls: list[tuple[tuple, dict]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return self.value


class MockSendSpy:
    """Stands in for ``prepared_mock_send``: one entry check, one send."""

    def __init__(
        self,
        result: tuple[str, dict] = ("accepted", {"status": "accepted"}),
        refusal: Exception | None = None,
    ) -> None:
        self.result = result
        self.refusal = refusal
        self.entered: list[dict] = []
        self.sends = 0

    @contextlib.asynccontextmanager
    async def __call__(self, account, order, *, mock_ref, request_id):
        self.entered.append(
            {
                "account": account,
                "order": order,
                "mock_ref": mock_ref,
                "request_id": request_id,
            }
        )
        if self.refusal is not None:
            raise self.refusal

        async def send():
            self.sends += 1
            return self.result[0], dict(self.result[1])

        yield send


def make_deps(
    db: FakeDb,
    *,
    store: FakeStore | None = None,
    create_proposal: Any = None,
    publish: Any = None,
    mock_send: Any = None,
    board: bool = True,
    proposals: bool = True,
    now: datetime = NOW,
) -> service.Deps:
    @contextlib.asynccontextmanager
    async def sessions():
        yield db

    return replace(
        service.default_deps(),
        sessions=sessions,
        now=lambda: now,
        store=store or FakeStore(),
        create_proposal=create_proposal or Spy(PROPOSAL_ID),
        publish=publish or Spy(("pending_operator_approval", {})),
        mock_send=mock_send or MockSendSpy(),
        board_enabled=lambda: board,
        proposals_enabled=lambda: proposals,
    )


def command(
    plan_id: int, account: str, request_id: str = "req-00000001"
) -> service.CreateCommand:
    return service.CreateCommand(
        plan_id=plan_id,
        account=account,
        request_id=request_id,
        operator_email=EMAIL,
    )
