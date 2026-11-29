"""hk 5421: several strategies on one Kiwoom mock account, through the place path.

The shared place sequence (``app.services.kiwoom_mock_place``) with an in-memory
broker, recorder and signal recorder. No database, network or real broker.
Synthetic symbols, quantities and cash only.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import kiwoom_mock_place
from app.services.brokers.kiwoom.order_preflight import (
    PREFLIGHT_CASH_INSUFFICIENT,
    PREFLIGHT_OK,
    PREFLIGHT_SELLABLE_EXCEEDED,
    PreflightResult,
)
from app.services.kiwoom_mock_order_ledger_service import (
    AccountLockUnavailable,
    account_lock_key,
)
from app.services.kiwoom_mock_place import (
    KiwoomMockPlaceDeps,
    KiwoomMockUsPlaceDeps,
    UsPlacePreflight,
    place_kiwoom_mock_order,
    place_kiwoom_mock_us_order,
)
from app.services.order_proposals import revalidation
from app.services.strategy_sleeves.shared_account import SleeveStake
from tests.test_mcp_kiwoom_order_variants import (
    FakeKiwoomPlaceRecorder,
    FakeKiwoomSignalRecorder,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

FROZEN_NOW = datetime(2026, 11, 16, 1, 0, tzinfo=UTC)  # 2026-11-16 10:00 KST
D = Decimal


class FakeBroker:
    """One mock account: cash and holdings that every order of every strategy shares.

    Each await yields to the event loop, so two places run concurrently
    interleave between the cash read and the POST unless something serializes
    them.
    """

    def __init__(self, *, cash: int, holdings: dict[str, int] | None = None) -> None:
        self.cash = cash
        self.holdings = dict(holdings or {})
        self.posts: list[dict[str, Any]] = []
        self.preflights = 0

    async def preflight(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        price: int,
        account_client: Any,
        fetch_quote: Any,
    ) -> PreflightResult:
        del account_client, fetch_quote
        self.preflights += 1
        await asyncio.sleep(0)
        if side == "buy":
            cash = self.cash
            await asyncio.sleep(0)
            if price * quantity > cash:
                return PreflightResult(
                    ok=False,
                    error_code=PREFLIGHT_CASH_INSUFFICIENT,
                    error_detail="synthetic cash short",
                    estimated_evidence={"orderable_cash": cash},
                )
            return PreflightResult(
                ok=True,
                error_code=PREFLIGHT_OK,
                estimated_evidence={"orderable_cash": cash},
            )
        held = self.holdings.get(symbol, 0)
        if quantity > held:
            return PreflightResult(
                ok=False,
                error_code=PREFLIGHT_SELLABLE_EXCEEDED,
                error_detail="synthetic sellable short",
            )
        return PreflightResult(
            ok=True,
            error_code=PREFLIGHT_OK,
            estimated_evidence={"sellable_quantity": held},
        )

    def order_client_cls(self) -> Any:
        broker = self

        class _OrderClient:
            def __init__(self, _client: Any) -> None:
                del _client

            async def _post(self, side: str, **kwargs: Any) -> dict[str, Any]:
                await asyncio.sleep(0)
                broker.posts.append({"side": side, **kwargs})
                if side == "buy":
                    broker.cash -= kwargs["price"] * kwargs["quantity"]
                return {
                    "return_code": 0,
                    "return_msg": "ok",
                    "ord_no": f"{len(broker.posts):010d}",
                }

            async def place_buy_order(self, **kwargs: Any) -> dict[str, Any]:
                return await self._post("buy", **kwargs)

            async def place_sell_order(self, **kwargs: Any) -> dict[str, Any]:
                return await self._post("sell", **kwargs)

        return _OrderClient


class UnserializedRecorder(FakeKiwoomPlaceRecorder):
    """The same recorder without the account lock: the race it would allow."""

    @contextlib.asynccontextmanager
    async def account_exclusive(self):
        yield


def _deps(
    broker: FakeBroker,
    recorder: FakeKiwoomPlaceRecorder,
    signal: FakeKiwoomSignalRecorder,
) -> KiwoomMockPlaceDeps:
    async def _no_quote(_symbol: str) -> tuple[int | None, str]:
        raise AssertionError("the fake preflight never reads a quote")

    return KiwoomMockPlaceDeps(
        new_client=lambda: object(),
        account_client_cls=lambda client: client,
        order_client_cls=broker.order_client_cls(),
        preflight=broker.preflight,
        fetch_quote=_no_quote,
        place_recorder=lambda: recorder,
        signal_recorder=lambda: signal,
        utc_now=lambda: FROZEN_NOW,
    )


def _stake(sleeve_id: int, held: str, *, open_sell: str = "0") -> SleeveStake:
    return SleeveStake(
        sleeve_id=sleeve_id,
        state="live",
        budget_cap=D("10000000"),
        held=D(held),
        open_sell=D(open_sell),
        used=D("0"),
        has_stake=D(held) != 0 or D(open_sell) > 0,
    )


async def _place(deps: KiwoomMockPlaceDeps, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "symbol": "005930",
        "side": "sell",
        "quantity": 1,
        "price": 1000,
        "dry_run": False,
        "strategy": "unit-test",
        "deps": deps,
    }
    kwargs.update(overrides)
    return await place_kiwoom_mock_order(**kwargs)


def _assert_not_sent(response: dict[str, Any], code: str) -> None:
    assert response["success"] is False
    assert response["error_code"] == code
    assert response["status"] == "not_submitted"
    assert response["dispatch_started"] is False
    assert response["reconcile_required"] is False


# --- two strategies, one symbol: exits stay inside each sleeve ----------------------


async def test_two_sleeves_in_one_symbol_each_sell_only_their_own_quantity() -> None:
    broker = FakeBroker(cash=0, holdings={"005930": 15})
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "10"), _stake(2, "5")]
    signal = FakeKiwoomSignalRecorder()
    deps = _deps(broker, recorder, signal)

    first = await _place(
        deps, quantity=10, sleeve_id=1, sleeve_rung_id=11, strategy="sleeve-a"
    )
    assert first["success"] is True, first
    second = await _place(
        deps, quantity=5, sleeve_id=2, sleeve_rung_id=21, strategy="sleeve-b"
    )
    assert second["success"] is True, second
    assert [post["quantity"] for post in broker.posts] == [10, 5]
    # Each read excluded the rung being sent from its sleeve's open sells.
    assert [read["exclude_rung_id"] for read in recorder.stake_reads] == [11, 21]


async def test_a_sleeve_cannot_close_another_sleeves_quantity() -> None:
    broker = FakeBroker(cash=0, holdings={"005930": 15})
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "10"), _stake(2, "5")]
    signal = FakeKiwoomSignalRecorder()

    # The broker would sell 6 (the account holds 15); sleeve 2 owns only 5.
    response = await _place(
        _deps(broker, recorder, signal), quantity=6, sleeve_id=2, sleeve_rung_id=21
    )

    _assert_not_sent(response, "exit_exceeds_sleeve_quantity")
    assert response["shared_account"]["sleeve_available"] == "5"
    assert broker.posts == []
    assert recorder.reserved == {}  # refused before the reservation
    assert "signal_not_sent:shared_account_refused" in signal.events
    assert recorder.lock_events == ["lock", "unlock"]


async def test_an_unsleeved_sell_of_a_sleeve_symbol_is_refused_and_says_why() -> None:
    broker = FakeBroker(cash=0, holdings={"005930": 15})
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "10"), _stake(2, "0")]
    signal = FakeKiwoomSignalRecorder()

    response = await _place(_deps(broker, recorder, signal), quantity=1)

    _assert_not_sent(response, "symbol_owned_by_sleeve")
    assert response["shared_account"] == {"owner_sleeve_ids": "1"}
    assert broker.posts == []


async def test_an_unsleeved_order_on_an_account_without_sleeves_is_unchanged() -> None:
    broker = FakeBroker(cash=10_000, holdings={"005930": 3})
    recorder = FakeKiwoomPlaceRecorder()
    signal = FakeKiwoomSignalRecorder()
    deps = _deps(broker, recorder, signal)

    sold = await _place(deps, quantity=3)
    bought = await _place(deps, side="buy", quantity=2)

    assert sold["success"] is True and bought["success"] is True
    # Only the sell needed the sleeves read; an unsleeved buy reads nothing.
    assert len(recorder.stake_reads) == 1


async def test_a_sleeves_read_that_fails_refuses_the_sell() -> None:
    broker = FakeBroker(cash=0, holdings={"005930": 15})
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes_error = RuntimeError("synthetic outage")
    signal = FakeKiwoomSignalRecorder()

    response = await _place(_deps(broker, recorder, signal), quantity=1)

    _assert_not_sent(response, "shared_account_unreadable")
    assert response["shared_account"] == {"error_class": "RuntimeError"}
    assert broker.posts == []


async def test_a_replayed_signal_does_not_claim_the_refused_order_was_never_sent() -> (
    None
):
    broker = FakeBroker(cash=0, holdings={"005930": 15})
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "10")]
    signal = FakeKiwoomSignalRecorder()
    deps = _deps(broker, recorder, signal)

    await _place(deps, quantity=11, sleeve_id=1, correlation_id="corr-1")
    replay = await _place(deps, quantity=11, sleeve_id=1, correlation_id="corr-1")

    assert replay["error_code"] == "exit_exceeds_sleeve_quantity"
    # An earlier attempt under the same identity may have sent: no not-sent claim.
    assert "status" not in replay
    assert "reconcile_required" not in replay


# --- the shared cash: concurrent buys are serialized ------------------------------


async def test_concurrent_buys_on_one_account_cannot_both_spend_the_same_cash() -> None:
    broker = FakeBroker(cash=1_000_000)
    recorder = FakeKiwoomPlaceRecorder()
    signal = FakeKiwoomSignalRecorder()
    deps = _deps(broker, recorder, signal)

    results = await asyncio.gather(
        _place(deps, side="buy", symbol="005930", quantity=600, price=1000),
        _place(deps, side="buy", symbol="000660", quantity=600, price=1000),
    )

    accepted = [r for r in results if r["success"] is True]
    refused = [r for r in results if r["success"] is False]
    assert len(accepted) == 1 and len(refused) == 1
    assert refused[0]["error"] == PREFLIGHT_CASH_INSUFFICIENT
    assert refused[0]["estimated_evidence"]["orderable_cash"] == 400_000
    assert len(broker.posts) == 1
    assert broker.cash == 400_000
    # Strictly nested: one place's account steps finished before the next began.
    assert recorder.lock_events == ["lock", "unlock", "lock", "unlock"]


async def test_without_the_account_lock_the_same_buys_overspend_the_cash() -> None:
    """Control: proves the race above is real, so the lock is what prevents it."""
    broker = FakeBroker(cash=1_000_000)
    recorder = UnserializedRecorder()
    signal = FakeKiwoomSignalRecorder()
    deps = _deps(broker, recorder, signal)

    results = await asyncio.gather(
        _place(deps, side="buy", symbol="005930", quantity=600, price=1000),
        _place(deps, side="buy", symbol="000660", quantity=600, price=1000),
    )

    assert all(r["success"] is True for r in results)
    assert broker.cash == -200_000


async def test_an_account_lock_that_cannot_be_taken_sends_nothing() -> None:
    broker = FakeBroker(cash=1_000_000)
    recorder = FakeKiwoomPlaceRecorder()
    recorder.lock_error = AccountLockUnavailable("LockNotAvailableError")
    signal = FakeKiwoomSignalRecorder()

    response = await _place(
        _deps(broker, recorder, signal), side="buy", quantity=1, price=1000
    )

    _assert_not_sent(response, "account_lock_unavailable")
    assert response["shared_account"] == {"cause_type": "LockNotAvailableError"}
    assert broker.preflights == 0  # the account was not even read
    assert broker.posts == []
    assert "signal_not_sent:shared_account_refused" in signal.events


async def test_a_dry_run_takes_no_lock_and_reads_no_sleeves() -> None:
    broker = FakeBroker(cash=0, holdings={"005930": 15})

    def _forbidden() -> FakeKiwoomPlaceRecorder:
        raise AssertionError("a preview must not touch the place recorder")

    deps = _deps(broker, FakeKiwoomPlaceRecorder(), FakeKiwoomSignalRecorder())
    deps = dataclasses.replace(deps, place_recorder=_forbidden)

    response = await _place(deps, quantity=1, dry_run=True, sleeve_id=1)

    assert response["success"] is True
    assert broker.posts == []


def test_one_lock_key_per_mock_account() -> None:
    assert account_lock_key("kiwoom_mock") != account_lock_key("kiwoom_mock_us")
    with pytest.raises(ValueError):
        account_lock_key("kis_live")


# --- the US mock account takes the same lock and the same exit check -------------


async def test_a_us_sleeve_sell_beyond_its_own_quantity_is_refused() -> None:
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(7, "2")]
    signal = FakeKiwoomSignalRecorder()
    posts: list[Any] = []

    class _OrderClient:
        def __init__(self, _client: Any) -> None:
            del _client

        async def place_sell_order(self, **kwargs: Any) -> dict[str, Any]:
            posts.append(kwargs)
            return {"return_code": 0, "ord_no": "000000001"}

    async def _preflight(**_kwargs: Any) -> UsPlacePreflight:
        return UsPlacePreflight(ok=True, stex_tp="ND")

    deps = KiwoomMockUsPlaceDeps(
        new_client=lambda: object(),
        order_client_cls=_OrderClient,
        preflight=_preflight,
        place_recorder=lambda: recorder,
        signal_recorder=lambda: signal,
        utc_now=lambda: FROZEN_NOW,
        finalize=lambda base, _broker: base,
    )

    response = await place_kiwoom_mock_us_order(
        symbol="NVDA",
        side="sell",
        quantity=3,
        price=D("100"),
        dry_run=False,
        strategy="sleeve-us",
        sleeve_id=7,
        sleeve_rung_id=70,
        deps=deps,
    )

    _assert_not_sent(response, "exit_exceeds_sleeve_quantity")
    assert posts == []
    assert recorder.lock_events == ["lock", "unlock"]
    assert recorder.stake_reads == [{"symbol": "NVDA", "exclude_rung_id": 70}]


# --- the proposal path hands the sleeve and the rung to the place path --------------


def test_only_a_sleeve_tagged_kiwoom_proposal_passes_its_sleeve() -> None:
    rung = SimpleNamespace(id=55)
    tagged = SimpleNamespace(account_mode="kiwoom_mock", sleeve_id=3)
    assert revalidation._kiwoom_sleeve_kwargs(tagged, rung) == {
        "sleeve_id": 3,
        "sleeve_rung_id": 55,
    }
    us = SimpleNamespace(account_mode="kiwoom_mock_us", sleeve_id=4)
    assert revalidation._kiwoom_sleeve_kwargs(us, rung)["sleeve_id"] == 4
    untagged = SimpleNamespace(account_mode="kiwoom_mock", sleeve_id=None)
    assert revalidation._kiwoom_sleeve_kwargs(untagged, rung) == {}
    live = SimpleNamespace(account_mode="kis_live", sleeve_id=3)
    assert revalidation._kiwoom_sleeve_kwargs(live, rung) == {}


async def test_the_kr_proposal_adapter_forwards_the_sleeve_and_rejects_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _fake_place(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {
            "success": False,
            "error_code": "exit_exceeds_sleeve_quantity",
            "error": "kiwoom_mock_shared_account_refused: exit_exceeds_sleeve_quantity",
            "status": "not_submitted",
            "dispatch_started": False,
            "reconcile_required": False,
        }

    monkeypatch.setattr(kiwoom_mock_place, "mock_config_error", lambda: None)
    monkeypatch.setattr(kiwoom_mock_place, "place_kiwoom_mock_order", _fake_place)

    adapted = await revalidation._place_kiwoom_mock_proposal_order(
        dry_run=False,
        kwargs={
            "symbol": "005930",
            "side": "sell",
            "market": "equity_kr",
            "order_type": "limit",
            "quantity": D("6"),
            "price": D("1000"),
            "strategy": "sleeve-b",
            "sleeve_id": 2,
            "sleeve_rung_id": 21,
        },
    )

    assert seen["sleeve_id"] == 2 and seen["sleeve_rung_id"] == 21
    assert adapted["success"] is False
    assert adapted["error"] == "exit_exceeds_sleeve_quantity"


# --- review round 1 -----------------------------------------------------------------


async def test_a_sleeve_send_is_recorded_after_the_reservation_and_before_the_post() -> (
    None
):
    """r4730918300: the next order counts this one before the approval commits."""
    broker = FakeBroker(cash=10_000)
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "0")]
    events: list[str] = []
    order_client = broker.order_client_cls()

    class _Recording(order_client):  # type: ignore[misc, valid-type]
        async def _post(self, side: str, **kwargs: Any) -> dict[str, Any]:
            events.extend(recorder.events)
            return await super()._post(side, **kwargs)

    deps = dataclasses.replace(
        _deps(broker, recorder, FakeKiwoomSignalRecorder()),
        order_client_cls=_Recording,
    )

    response = await _place(
        deps, side="buy", quantity=2, price=1000, sleeve_id=1, sleeve_rung_id=12
    )

    assert response["success"] is True, response
    assert events == ["reserve", "sleeve_send"]
    [send] = recorder.sleeve_sends
    assert send["sleeve_id"] == 1 and send["rung_id"] == 12
    assert send["client_order_id"] == response["client_order_id"]
    assert (send["side"], send["quantity"], send["price"]) == ("buy", D(2), D(1000))


async def test_an_unrecorded_sleeve_send_is_not_sent_and_frees_its_key() -> None:
    broker = FakeBroker(cash=10_000)
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "0")]
    recorder.sleeve_send_error = RuntimeError("synthetic outage")
    signal = FakeKiwoomSignalRecorder()

    response = await _place(
        _deps(broker, recorder, signal),
        side="buy",
        quantity=1,
        sleeve_id=1,
        sleeve_rung_id=12,
    )

    _assert_not_sent(response, "sleeve_send_unrecorded")
    assert response["reservation_released"] is True
    assert recorder.reserved == {}
    assert broker.posts == []
    assert "signal_not_sent:shared_account_refused" in signal.events


async def test_two_sleeves_placing_the_same_order_the_same_day_get_two_keys() -> None:
    """r4730919541: rung 0 of two proposals no longer shares a send key."""
    broker = FakeBroker(cash=10_000)
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "0"), _stake(2, "0")]
    deps = _deps(broker, recorder, FakeKiwoomSignalRecorder())

    first = await _place(
        deps, side="buy", quantity=1, rung=0, sleeve_id=1, sleeve_rung_id=11
    )
    second = await _place(
        deps, side="buy", quantity=1, rung=0, sleeve_id=2, sleeve_rung_id=21
    )

    assert first["success"] is True and second["success"] is True
    assert first["client_order_id"] != second["client_order_id"]
    assert first["correlation_id"] != second["correlation_id"]
    assert len(broker.posts) == 2


async def test_a_rung_already_sent_under_its_legacy_key_is_not_sent_again() -> None:
    """r4730919541: replay continuity with keys made before the sleeve rung id."""
    from app.services.kiwoom_mock_order_ledger_service import (
        build_client_order_id,
        kr_trading_day,
    )

    broker = FakeBroker(cash=10_000)
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(1, "0")]
    legacy = build_client_order_id(
        symbol="005930",
        side="buy",
        quantity=1,
        price=1000,
        exchange="KRX",
        trading_day=kr_trading_day(FROZEN_NOW),
        rung=0,
    )
    recorder.reserved[legacy] = 99

    response = await _place(
        _deps(broker, recorder, FakeKiwoomSignalRecorder()),
        side="buy",
        quantity=1,
        rung=0,
        sleeve_id=1,
        sleeve_rung_id=11,
    )

    assert response["error"] == "kiwoom_mock_duplicate_order_intent"
    assert response["client_order_id"] == legacy
    assert response["reconcile_required"] is True
    assert broker.posts == []


async def test_a_us_sleeve_buy_is_refused_before_anything_is_sent() -> None:
    """r4730918303: a US sleeve could never prove a holding to sell."""
    recorder = FakeKiwoomPlaceRecorder()
    recorder.stakes = [_stake(7, "0")]
    posts: list[Any] = []

    class _OrderClient:
        def __init__(self, _client: Any) -> None:
            del _client

        async def place_buy_order(self, **kwargs: Any) -> dict[str, Any]:
            posts.append(kwargs)
            return {"return_code": 0, "ord_no": "000000001"}

    async def _preflight(**_kwargs: Any) -> UsPlacePreflight:
        return UsPlacePreflight(ok=True, stex_tp="ND")

    deps = KiwoomMockUsPlaceDeps(
        new_client=lambda: object(),
        order_client_cls=_OrderClient,
        preflight=_preflight,
        place_recorder=lambda: recorder,
        signal_recorder=FakeKiwoomSignalRecorder,
        utc_now=lambda: FROZEN_NOW,
        finalize=lambda base, _broker: base,
    )

    response = await place_kiwoom_mock_us_order(
        symbol="NVDA",
        side="buy",
        quantity=1,
        price=D("100"),
        dry_run=False,
        strategy="sleeve-us",
        sleeve_id=7,
        sleeve_rung_id=70,
        deps=deps,
    )

    _assert_not_sent(response, "sleeve_exit_unsupported")
    assert posts == []


class _LockSession:
    """A session whose try-lock answers from a script; counts open sessions."""

    def __init__(self, pool: _LockPool) -> None:
        self.pool = pool

    async def __aenter__(self) -> _LockSession:
        self.pool.open += 1
        self.pool.max_open = max(self.pool.max_open, self.pool.open)
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.pool.open -= 1

    async def scalar(self, *_args: Any, **_kwargs: Any) -> bool:
        self.pool.attempts += 1
        return self.pool.answers.pop(0)

    async def rollback(self) -> None:
        return None


class _LockPool:
    def __init__(self, answers: list[bool]) -> None:
        self.answers = answers
        self.open = 0
        self.max_open = 0
        self.attempts = 0

    def __call__(self) -> _LockSession:
        return _LockSession(self)


async def test_a_waiting_place_gives_its_connection_back_between_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r4730918302: waiters do not hold pooled connections while they wait."""
    from app.services import kiwoom_mock_order_ledger_service as ledger

    pool = _LockPool([False, False, True])
    sleeps: list[float] = []
    open_while_sleeping: list[int] = []

    async def _sleep(pause: float) -> None:
        sleeps.append(pause)
        open_while_sleeping.append(pool.open)

    monkeypatch.setattr(ledger.asyncio, "sleep", _sleep)
    recorder = ledger.KiwoomMockPlaceRecorder(pool)

    async with recorder.account_exclusive():
        assert pool.open == 1  # the holder keeps exactly its own session
    assert pool.attempts == 3
    assert open_while_sleeping == [0, 0]
    assert sleeps == [0.05, 0.1]
    assert pool.open == 0 and pool.max_open == 1


async def test_a_lock_not_taken_in_time_refuses_without_holding_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import kiwoom_mock_order_ledger_service as ledger

    pool = _LockPool([False] * 1000)
    clock = iter(range(0, 1000, 10))

    async def _sleep(_pause: float) -> None:
        return None

    monkeypatch.setattr(ledger.asyncio, "sleep", _sleep)
    monkeypatch.setattr(ledger.time, "monotonic", lambda: float(next(clock)))
    recorder = ledger.KiwoomMockPlaceRecorder(pool)

    with pytest.raises(AccountLockUnavailable) as raised:
        async with recorder.account_exclusive():
            raise AssertionError("must not run without the lock")
    assert raised.value.cause_type == "LockWaitTimeout"
    assert pool.open == 0
