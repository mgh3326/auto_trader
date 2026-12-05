"""hk 8027 — cash reservation and budget priority for level plan buys.

No database, no broker. The real issuer, the real hold arithmetic
(:func:`held_notional`) and the real evidence reconciliation run over the in-memory
journal and ledger fakes the other level plan tests use. What is proven:

* two plans triggering together with cash for one: the higher scoring rank gets the
  intent, the other is ``not_funded`` — whatever the request order or the plan ids —
  and the first plan that does not fit ends the round;
* only a plan that passed every issuer check is funded, and one that did not never
  uses or stops the budget;
* an earlier intent holds its notional until the ledger finishes its order: a
  confirmed cancel releases it, a fill consumes it (partly, for a partial fill), and
  an order the evidence cannot place stays held;
* unknown cash issues nothing, with a closed reason, and is never read as 0;
* a trigger delivered twice is one intent and one reservation.
"""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    IntentSnapshot,
)
from app.services.execution_intent_gateway.level_plan_funding import (
    CASH_FIELDS,
    CASH_REASONS,
    NOT_FUNDED_REASONS,
    OUTCOMES,
    CashRead,
    CashUnknown,
    Funding,
    check_fresh,
    fit,
    held_notional,
    order_candidates,
    parse_orderable_cash,
    rank_key,
)
from app.services.execution_intent_gateway.level_plan_funding_io import (
    KisMockCashReader,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    BatchEntry,
    IssueRequest,
    LevelPlanRefused,
    issue_level_plan_intent,
    issue_level_plan_intents,
    reserved_for_account,
    submit_key,
)
from app.services.execution_intent_gateway.query import LedgerEvidence, LedgerOrder
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    DAY_TEXT,
    NOW,
    FakeCash,
    FakeEvidence,
    FakeLock,
    FakeSource,
    LevelTable,
    MemoryRecorder,
    MemoryWriter,
    fake_close,
    plan_row,
)
from tests.services.execution_intent_gateway.support import (
    MemoryGatewayStore,
    intent_snapshot,
)

pytestmark = pytest.mark.unit

#: A plan that costs 1,000,000 KRW: 100 shares at the 10,000 limit.
COST = 1_000_000


def plan(plan_id: int, symbol: str, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "plan_id": plan_id,
        "symbol": symbol,
        "quantity": Decimal("100"),
        "price_lower": Decimal("10000"),
        "price_upper": Decimal("10200"),
        "invalidation_price": Decimal("9400"),
    }
    values.update(overrides)
    return plan_row(**values)


class Round:
    """One account's journal, ledger and cash; ``run`` is one funding round."""

    def __init__(self, *rows: Any, cash: int = 1_500_000) -> None:
        self.events: list[str] = []
        self.table = LevelTable(*rows)
        self.store = MemoryGatewayStore(events=self.events)
        self.source = FakeSource(self.table, self.store, events=self.events)
        self.evidence = FakeEvidence(events=self.events)
        self.writer = MemoryWriter(self.store, events=self.events)
        self.cash = FakeCash(cash)
        self.lock = FakeLock(self.events)
        self.recorder = MemoryRecorder()
        self.funding = Funding(self.cash, self.lock, self.recorder)

    async def run(
        self, *plan_ids: int, account_ref: str | None = ACCOUNT, now: Any = NOW
    ) -> list[BatchEntry]:
        self.cash.read_at = now
        return await issue_level_plan_intents(
            self.source,
            self.evidence,
            self.writer,
            requests=[
                IssueRequest(plan_id=p, position=0, account_ref=account_ref)
                for p in plan_ids
            ],
            now=now,
            funding=self.funding,
            session_close=fake_close,
        )

    def send(self, entry: BatchEntry, order_no: str, *, quantity: int = 100) -> str:
        """The intent's one entry order, as the gateway journaled it: accepted."""
        assert entry.result is not None
        intent_id = entry.result.intent_id
        key = submit_key(intent_id)
        child = ChildSnapshot(
            child_id=len(self.store.children) + 1,
            idempotency_key=key,
            request_digest=f"digest-{key}",
            action="submit",
            target_idempotency_key=None,
            quantity=quantity,
            limit_price_krw=10_000,
            state=ChildState.ACCEPTED,
            refusal_reason=None,
            broker_order_id=order_no,
            result=None,
            created_at=NOW,
        )
        self.store.children.append(child)
        self.store._intent_of_child[child.child_id] = intent_id
        return key

    def funded(self) -> list[str]:
        return [i.symbol for i in self.store.intents.values()]

    def record_of(self, symbol: str) -> Any:
        return next(e for e in reversed(self.recorder.entries) if e.symbol == symbol)


def refusal(entry: BatchEntry) -> LevelPlanRefused:
    assert entry.refusal is not None, "expected a refusal"
    return entry.refusal


# --- acceptance 1: priority ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_two_simultaneous_triggers_with_cash_for_one_fund_the_higher_rank(
    reverse: bool,
) -> None:
    # The lower rank has the lower plan id and is requested first: neither order
    # nor id may decide.
    low = plan(90001, "111111", scoring_rank=2, scoring_score="0.40")
    high = plan(90002, "222222", scoring_rank=1, scoring_score="0.90")
    r = Round(low, high, cash=1_500_000)
    ids = (90002, 90001) if reverse else (90001, 90002)
    entries = await r.run(*ids)

    by_plan = {e.request.plan_id: e for e in entries}
    assert [e.request.plan_id for e in entries] == list(ids)  # request order kept
    assert by_plan[90002].result is not None and by_plan[90002].result.created
    not_funded = refusal(by_plan[90001])
    assert not_funded.code == "not_funded"
    assert not_funded.detail["reason"] == "insufficient_cash"
    assert not_funded.detail["requested_krw"] == COST
    assert not_funded.detail["available_krw"] == 500_000
    assert not_funded.detail["scoring_rank"] == 2
    assert r.funded() == ["222222"]  # one intent stored, the better rank's
    assert r.cash.reads == 1  # the cash is read once per round


@pytest.mark.asyncio
async def test_the_decisions_are_recorded_in_funding_order_with_the_numbers() -> None:
    low = plan(90001, "111111", scoring_rank=2)
    high = plan(90002, "222222", scoring_rank=1)
    r = Round(low, high, cash=1_500_000)
    await r.run(90001, 90002)

    first, second = r.recorder.entries
    assert (first.symbol, first.outcome, first.reason) == (
        "222222",
        "funded",
        "reserved",
    )
    assert (second.symbol, second.outcome, second.reason) == (
        "111111",
        "not_funded",
        "insufficient_cash",
    )
    assert first.round_id == second.round_id
    assert (first.cash_krw, first.reserved_krw, first.available_krw) == (
        1_500_000,
        0,
        1_500_000,
    )
    assert first.intent_id is not None and second.intent_id is None
    # The second plan saw what the first had taken.
    assert (second.reserved_krw, second.available_krw) == (0, 500_000)
    assert second.requested_krw == COST and second.scoring_rank == 2


@pytest.mark.asyncio
async def test_the_first_plan_that_does_not_fit_ends_the_round() -> None:
    first = plan(90001, "111111", scoring_rank=1)
    second = plan(90002, "222222", scoring_rank=2)  # 1,000,000: does not fit
    third = plan(90003, "333333", scoring_rank=3, quantity=Decimal("10"))  # 100,000
    r = Round(first, second, third, cash=1_500_000)
    entries = await r.run(90003, 90002, 90001)

    outcomes = {e.request.plan_id: e for e in entries}
    assert outcomes[90001].result is not None
    assert refusal(outcomes[90002]).detail["reason"] == "insufficient_cash"
    # It would have fitted in the 500,000 left, but it ranks behind a plan that did
    # not: a lower rank never overtakes a higher one.
    assert refusal(outcomes[90003]).code == "not_funded"
    assert refusal(outcomes[90003]).detail["reason"] == "behind_unfunded_higher_rank"
    assert r.funded() == ["111111"]


@pytest.mark.asyncio
async def test_a_ranked_plan_comes_before_an_unranked_one_and_ties_are_deterministic() -> (
    None
):
    unranked = plan(90001, "111111")  # no scoring run
    ranked = plan(90002, "222222", scoring_rank=7)
    r = Round(unranked, ranked, cash=1_500_000)
    await r.run(90001, 90002)
    assert r.funded() == ["222222"]

    # Same rank: the higher score first, then the lower plan id.
    a = plan(90011, "444444", scoring_rank=3, scoring_score="0.50")
    b = plan(90012, "555555", scoring_rank=3, scoring_score="0.80")
    r = Round(a, b, cash=1_500_000)
    await r.run(90011, 90012)
    assert r.funded() == ["555555"]
    c = plan(90021, "666666", scoring_rank=3, scoring_score="0.50")
    d = plan(90022, "777777", scoring_rank=3, scoring_score="0.50")
    r = Round(d, c, cash=1_500_000)
    await r.run(90022, 90021)
    assert r.funded() == ["666666"]


@pytest.mark.asyncio
async def test_a_plan_that_fails_a_check_is_not_considered_and_stops_nothing() -> None:
    watch = plan(
        90001,
        "111111",
        scoring_rank=1,
        state="watch",
        reason_code="stale_bars",
        trigger_kind=None,
        price_method=None,
        price_lower=None,
        price_upper=None,
    )
    expired = plan(
        90002, "222222", scoring_rank=2, valid_until=NOW - timedelta(hours=1)
    )
    good = plan(90003, "333333", scoring_rank=3)
    r = Round(watch, expired, good, cash=1_500_000)
    entries = await r.run(90001, 90002, 90003)

    assert refusal(entries[0]).code == "row_not_active"
    assert refusal(entries[1]).code == "row_expired"
    assert entries[2].result is not None  # rank 3 is the best that could trade
    assert r.funded() == ["333333"]
    # Only the plan that reached the cash was recorded.
    assert [e.symbol for e in r.recorder.entries] == ["333333"]


@pytest.mark.asyncio
async def test_a_plan_over_the_intent_cap_never_reaches_the_cash() -> None:
    big = plan(90001, "111111", scoring_rank=1, quantity=Decimal("100000"))
    ok = plan(90002, "222222", scoring_rank=2)
    r = Round(big, ok, cash=10**12)
    entries = await r.run(90001, 90002)
    assert refusal(entries[0]).code == "notional_cap_exceeded"
    assert entries[1].result is not None


# --- acceptance 1: release on cancel, consumption on fill ------------------------------


@pytest.mark.asyncio
async def test_the_reservation_is_released_by_a_confirmed_cancel() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    b = plan(90002, "222222", scoring_rank=1)
    r = Round(a, b, cash=1_500_000)
    (funded_a,) = await r.run(90001)
    assert funded_a.result is not None
    root = r.send(funded_a, "7001")
    r.evidence.working(root, "7001")

    # The order is working, so its notional is still held.
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert book.total_krw == COST
    (blocked,) = await r.run(90002)
    assert refusal(blocked).detail["reason"] == "insufficient_cash"
    assert (
        r.record_of("222222").reserved_krw,
        r.record_of("222222").available_krw,
    ) == (
        COST,
        500_000,
    )

    # The broker confirmed the cancel and the ledger settled the order.
    r.evidence.settled(root, "7001")
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == 0
    (funded_b,) = await r.run(90002)
    assert funded_b.result is not None and funded_b.result.created
    assert r.record_of("222222").reserved_krw == 0


@pytest.mark.asyncio
async def test_the_reservation_is_consumed_by_a_fill() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    b = plan(90002, "222222", scoring_rank=1, quantity=Decimal("10"))  # 100,000
    r = Round(a, b, cash=500_000)
    r.cash.krw = 1_500_000
    (funded_a,) = await r.run(90001)
    root = r.send(funded_a, "7001")
    # The broker already debited the order (cash 500,000) and the fill is not in the
    # ledger yet: the hold is counted on top, which can only under-fund.
    r.cash.krw = 500_000
    r.evidence.working(root, "7001")
    (early,) = await r.run(90002)
    assert refusal(early).code == "not_funded"
    assert r.record_of("222222").reserved_krw == COST
    assert r.record_of("222222").available_krw == 500_000 - COST

    # The ledger now proves the whole order filled: the hold is consumed, and the
    # cash the broker reports is what is left.
    r.evidence.working(root, "7001", filled=100)
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == 0
    (late,) = await r.run(90002)
    assert late.result is not None and late.result.created
    record = r.record_of("222222")
    assert (record.reserved_krw, record.available_krw) == (0, 500_000)


@pytest.mark.asyncio
async def test_a_partial_fill_consumes_only_what_filled() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    (funded_a,) = await r.run(90001)
    root = r.send(funded_a, "7001")
    r.evidence.working(root, "7001", filled=40)
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert book.total_krw == 60 * 10_000
    assert [(h.basis, h.amount_krw) for h in book.held] == [("open", 600_000)]


@pytest.mark.asyncio
async def test_an_order_the_evidence_cannot_place_stays_fully_held() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    (funded_a,) = await r.run(90001)
    r.send(funded_a, "7001")  # accepted in the journal, nothing in the ledger
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert book.total_krw == COST  # unknown is held, never released


@pytest.mark.asyncio
async def test_an_intent_not_yet_sent_holds_its_whole_notional() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    await r.run(90001)
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert [(h.basis, h.amount_krw) for h in book.held] == [("unsent", COST)]


# --- pure hold arithmetic --------------------------------------------------------------


def _child(
    key: str, state: ChildState, *, quantity: int = 100, order_no: str | None = "1"
) -> ChildSnapshot:
    return ChildSnapshot(
        child_id=1,
        idempotency_key=key,
        request_digest=f"d-{key}",
        action="submit",
        target_idempotency_key=None,
        quantity=quantity,
        limit_price_krw=10_000,
        state=state,
        refusal_reason=None,
        broker_order_id=order_no,
        result=None,
        created_at=NOW,
    )


def _intent(**overrides: Any) -> IntentSnapshot:
    values: dict[str, Any] = {
        "max_quantity": 100,
        "max_notional_krw": COST,
        "limit_price_krw": 10_000,
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(overrides)
    return intent_snapshot(**values)


def test_an_expired_unsent_intent_holds_nothing() -> None:
    live = _intent()
    assert held_notional(live, (), LedgerEvidence(), now=NOW).amount_krw == COST
    expired = _intent(expires_at=NOW - timedelta(seconds=1))
    held = held_notional(expired, (), LedgerEvidence(), now=NOW)
    assert (held.amount_krw, held.basis) == (0, "released")


def test_a_refused_child_does_not_release_what_the_intent_may_still_send() -> None:
    intent = _intent()
    refused = _child("k", ChildState.REFUSED, order_no=None)
    # A refusal sent nothing and uses none of the cap: the intent could still send.
    assert (
        held_notional(intent, (refused,), LedgerEvidence(), now=NOW).amount_krw == COST
    )


def test_a_child_proven_not_sent_preserves_unsent_capacity_and_cash_hold() -> None:
    intent = _intent()
    not_sent = _child("k", ChildState.NOT_SENT, order_no=None)
    # No order was created, so the authorization remains usable and holds its cash.
    held = held_notional(intent, (not_sent,), LedgerEvidence(), now=NOW)
    assert (held.amount_krw, held.basis) == (COST, "unsent")


def test_an_uncertain_send_is_fully_held() -> None:
    intent = _intent()
    uncertain = _child("k", ChildState.UNCERTAIN, order_no=None)
    held = held_notional(intent, (uncertain,), LedgerEvidence(), now=NOW)
    assert (held.amount_krw, held.basis) == (COST, "open")


def test_a_confirmed_cancel_with_a_partial_fill_releases_the_rest() -> None:
    intent = _intent()
    child = _child("k", ChildState.ACCEPTED)
    evidence = LedgerEvidence(
        orders_by_root={
            "k": (
                LedgerOrder(
                    order_no="1",
                    status="accepted",
                    lifecycle_state="cancelled",
                    filled_qty=40,
                    broker_cancel_confirmed=True,
                ),
            )
        },
        filled_by_order_day={("1", DAY_TEXT): 40},
        fill_floor_by_order_day={("1", DAY_TEXT): 40},
    )
    assert held_notional(intent, (child,), evidence, now=NOW).amount_krw == 0


def test_a_soft_cancel_does_not_release() -> None:
    intent = _intent()
    child = _child("k", ChildState.ACCEPTED)
    evidence = LedgerEvidence(
        orders_by_root={
            "k": (
                LedgerOrder(
                    order_no="1",
                    status="accepted",
                    lifecycle_state="cancelled",
                    filled_qty=0,
                    broker_cancel_confirmed=False,
                ),
            )
        }
    )
    assert held_notional(intent, (child,), evidence, now=NOW).amount_krw == COST


def test_a_sell_intent_holds_no_cash() -> None:
    intent = _intent(side="sell")
    assert held_notional(intent, (), LedgerEvidence(), now=NOW).amount_krw == 0


# --- acceptance 1: unknown cash --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", list(CASH_REASONS[:3]))
async def test_unknown_cash_issues_nothing_and_says_why(reason: str) -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a)
    r.cash.error = reason
    (entry,) = await r.run(90001)

    assert refusal(entry).code == "cash_unknown"
    assert refusal(entry).detail == {"reason": reason}
    assert r.store.intents == {} and r.writer.stored == []
    (record,) = r.recorder.entries
    assert (record.outcome, record.reason) == ("cash_unknown", reason)
    assert (record.cash_krw, record.reserved_krw, record.available_krw) == (
        None,
        None,
        None,
    )
    assert record.intent_id is None


@pytest.mark.asyncio
async def test_a_stale_cash_read_is_unknown() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a)
    r.cash.read_at = NOW - timedelta(minutes=5)

    # ``run`` stamps the read at the round's clock; stale it by hand.
    class StaleCash:
        reads = 0

        async def read(self) -> CashRead:
            return CashRead(orderable_krw=10**9, read_at=NOW - timedelta(minutes=5))

    r.funding = Funding(StaleCash(), r.lock, r.recorder)
    (entry,) = await issue_level_plan_intents(
        r.source,
        r.evidence,
        r.writer,
        requests=[IssueRequest(plan_id=90001, position=0, account_ref=ACCOUNT)],
        now=NOW,
        funding=r.funding,
        session_close=fake_close,
    )
    assert refusal(entry).detail == {"reason": "cash_stale"}
    assert r.store.intents == {}


@pytest.mark.asyncio
async def test_unknown_cash_funds_nobody_even_a_plan_costing_one_share() -> None:
    cheap = plan(90001, "111111", scoring_rank=1, quantity=Decimal("1"))
    r = Round(cheap)
    r.cash.error = "cash_read_failed"
    (entry,) = await r.run(90001)
    assert refusal(entry).code == "cash_unknown"
    assert r.store.intents == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"stck_cash_ord_psbl_amt": "1500000"}, 1_500_000),
        ({"stck_cash_ord_psbl_amt": "1,500,000"}, 1_500_000),
        ({"stck_cash_ord_psbl_amt": 1500000.9}, 1_500_000),  # floored, never rounded up
        ({"stck_cash_ord_psbl_amt": "0"}, 0),  # a read zero is a zero
        ({"stck_cash_ord_psbl_amt": "", "ord_psbl_cash": "700"}, 700),
        ({"stck_cash_ord_psbl_amt": None, "ord_psbl_cash": "700"}, 700),
    ],
)
def test_the_orderable_cash_is_read_field_by_field(
    raw: dict[str, Any], expected: int
) -> None:
    assert parse_orderable_cash(raw) == expected


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "cash_field_missing"),
        ({}, "cash_field_missing"),
        ({"stck_cash_ord_psbl_amt": ""}, "cash_field_missing"),
        # The deposit is not the orderable cash: it ignores what buys already hold.
        ({"dnca_tot_amt": "9000000"}, "cash_field_missing"),
        ({"stck_cash_ord_psbl_amt": "abc"}, "cash_value_invalid"),
        ({"stck_cash_ord_psbl_amt": "-5"}, "cash_value_invalid"),
        ({"stck_cash_ord_psbl_amt": "NaN"}, "cash_value_invalid"),
        ({"stck_cash_ord_psbl_amt": "Infinity"}, "cash_value_invalid"),
        ({"stck_cash_ord_psbl_amt": True}, "cash_value_invalid"),
        # A malformed figure is not skipped for the next field.
        (
            {"stck_cash_ord_psbl_amt": "abc", "ord_psbl_cash": "700"},
            "cash_value_invalid",
        ),
    ],
)
def test_a_missing_or_malformed_cash_is_unknown_never_zero(
    raw: Any, reason: str
) -> None:
    with pytest.raises(CashUnknown) as unknown:
        parse_orderable_cash(raw)
    assert unknown.value.reason == reason
    assert "dnca_tot_amt" not in CASH_FIELDS


@pytest.mark.asyncio
async def test_the_kis_mock_reader_does_not_inherit_the_clients_zero_fallback() -> None:
    class Client:
        """``inquire_domestic_cash_balance`` as it answers when the field is blank:
        a summary whose orderable figure has already been defaulted to 0.0.
        """

        def __init__(self, summary: Any) -> None:
            self.summary = summary
            self.calls: list[bool] = []

        async def inquire_domestic_cash_balance(self, is_mock: bool = False) -> Any:
            self.calls.append(is_mock)
            if isinstance(self.summary, Exception):
                raise self.summary
            return self.summary

    blank = Client({"dnca_tot_amt": 0.0, "stck_cash_ord_psbl_amt": 0.0, "raw": {}})
    with pytest.raises(CashUnknown) as unknown:
        await KisMockCashReader(client=blank, clock=lambda: NOW).read()
    assert unknown.value.reason == "cash_field_missing"
    assert blank.calls == [True]  # the mock account, always

    ok = Client({"raw": {"stck_cash_ord_psbl_amt": "1234567"}})
    read = await KisMockCashReader(client=ok, clock=lambda: NOW).read()
    assert (read.orderable_krw, read.read_at) == (1_234_567, NOW)

    broken = Client(RuntimeError("EGW00201 rate limited"))
    with pytest.raises(CashUnknown) as failed:
        await KisMockCashReader(client=broken, clock=lambda: NOW).read()
    assert failed.value.reason == "cash_read_failed"


def test_a_cash_read_older_than_the_limit_is_stale() -> None:
    fresh = CashRead(orderable_krw=1, read_at=NOW - timedelta(seconds=30))
    assert check_fresh(fresh, now=NOW) is fresh
    with pytest.raises(CashUnknown) as stale:
        check_fresh(
            CashRead(orderable_krw=1, read_at=NOW - timedelta(seconds=31)), now=NOW
        )
    assert stale.value.reason == "cash_stale"


# --- acceptance 1: duplicate triggers --------------------------------------------------


@pytest.mark.asyncio
async def test_a_duplicate_trigger_in_one_round_is_one_intent_and_one_reservation() -> (
    None
):
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    first, duplicate = await r.run(90001, 90001)

    assert first.result is not None and first.result.created is True
    assert duplicate.result is not None and duplicate.result.created is False
    assert duplicate.result.intent_id == first.result.intent_id
    assert len(r.store.intents) == 1
    assert [e.outcome for e in r.recorder.entries] == ["funded"]  # reserved once


@pytest.mark.asyncio
async def test_a_trigger_delivered_again_returns_the_intent_and_reserves_nothing_more() -> (
    None
):
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    (first,) = await r.run(90001)
    reads = r.cash.reads
    (again,) = await r.run(90001)

    assert again.result is not None and again.result.created is False
    assert again.result.intent_id == first.result.intent_id  # type: ignore[union-attr]
    assert len(r.store.intents) == 1
    assert r.cash.reads == reads  # nothing to fund: the cash is not even read
    assert len(r.recorder.entries) == 1


@pytest.mark.asyncio
async def test_a_restated_plan_row_is_the_same_trigger() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    (first,) = await r.run(90001)
    r.table.rows[90005] = plan(90005, "111111", scoring_rank=1, batch_id=4102)
    (restated,) = await r.run(90005)
    assert restated.result is not None and restated.result.created is False
    assert restated.result.intent_id == first.result.intent_id  # type: ignore[union-attr]


# --- the round ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_round_runs_under_the_account_lock() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    await r.run(90001)
    assert r.lock.held == [ACCOUNT]
    lock, unlock = f"lock:{ACCOUNT}", f"unlock:{ACCOUNT}"
    store = next(e for e in r.events if e.startswith("store:"))
    assert r.events.index(lock) < r.events.index(store) < r.events.index(unlock)


@pytest.mark.asyncio
async def test_a_busy_account_serves_nobody_and_reads_nothing() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    b = plan(90002, "222222", scoring_rank=2)
    r = Round(a, b)
    r.lock.busy = True
    first, second = await r.run(90001, 90002)
    assert refusal(first).code == "account_busy"
    assert refusal(second).code == "account_busy"
    assert r.cash.reads == 0 and r.store.intents == {} and r.recorder.entries == []
    assert r.evidence.reads == [] and r.events == []  # not even a plan row was read

    r.lock.busy = False  # the trigger can be served again
    (retry,) = await r.run(90001)
    assert retry.result is not None and retry.result.created


@pytest.mark.asyncio
async def test_an_unusable_account_reference_takes_no_lock_and_reads_no_cash() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a)
    for ref in (None, "", "not-an-account"):
        (entry,) = await r.run(90001, account_ref=ref)
        assert refusal(entry).code == "account_unassigned"
    assert r.lock.held == [] and r.cash.reads == 0


@pytest.mark.asyncio
async def test_a_recorder_failure_does_not_undo_a_funded_round() -> None:
    class Broken:
        async def record(self, entries: Any) -> None:
            raise RuntimeError("table missing")

    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    r.funding = Funding(r.cash, r.lock, Broken())
    (entry,) = await r.run(90001)
    assert entry.result is not None and entry.result.created
    assert r.funded() == ["111111"]


@pytest.mark.asyncio
async def test_the_issue_result_carries_how_it_was_funded() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=1_500_000)
    (entry,) = await r.run(90001)
    assert entry.result is not None and entry.result.funding is not None
    funding = entry.result.funding
    assert funding.intent_id == entry.result.intent_id
    assert (funding.requested_krw, funding.cash_krw, funding.reserved_krw) == (
        COST,
        1_500_000,
        0,
    )


@pytest.mark.asyncio
async def test_the_single_issue_raises_not_funded_and_cash_unknown() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=999_999)

    async def issue() -> Any:
        r.cash.read_at = NOW
        return await issue_level_plan_intent(
            r.source,
            r.evidence,
            r.writer,
            request=IssueRequest(plan_id=90001, position=0, account_ref=ACCOUNT),
            now=NOW,
            funding=r.funding,
            session_close=fake_close,
        )

    with pytest.raises(LevelPlanRefused) as short:
        await issue()
    assert short.value.code == "not_funded"
    assert short.value.detail["reason"] == "insufficient_cash"

    r.cash.error = "cash_read_failed"
    with pytest.raises(LevelPlanRefused) as unknown:
        await issue()
    assert unknown.value.code == "cash_unknown"

    r.cash.error = None
    r.cash.krw = 1_000_000  # exactly the notional: it fits
    result = await issue()
    assert result.created is True


# --- ordering and vocabulary -------------------------------------------------------------


def test_the_order_is_a_pure_function_of_rank_score_and_plan_id() -> None:
    items = [
        SimpleNamespace(id=5, rank=None, score=None),
        SimpleNamespace(id=4, rank=2, score="0.1"),
        SimpleNamespace(id=3, rank=1, score="0.2"),
        SimpleNamespace(id=2, rank=1, score="0.9"),
        SimpleNamespace(id=1, rank=1, score="0.9"),
        SimpleNamespace(id=6, rank=1, score="not-a-number"),
    ]
    ordered = order_candidates(
        items, rank=lambda i: i.rank, score=lambda i: i.score, plan_id=lambda i: i.id
    )
    assert [i.id for i in ordered] == [1, 2, 3, 6, 4, 5]
    assert rank_key(1, "0.9", 1) < rank_key(2, "0.9", 1) < rank_key(None, None, 0)


def test_fit_is_strict_priority() -> None:
    funded = fit(requested_krw=100, available_krw=150, stopped=False)
    assert (funded.funded, funded.available_krw, funded.stopped) == (True, 50, False)
    short = fit(requested_krw=100, available_krw=99, stopped=False)
    assert (short.funded, short.reason, short.stopped) == (
        False,
        "insufficient_cash",
        True,
    )
    behind = fit(requested_krw=1, available_krw=10**9, stopped=True)
    assert (behind.funded, behind.reason) == (False, "behind_unfunded_higher_rank")


def test_the_migration_repeats_the_closed_vocabularies() -> None:
    migration = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261202_hk8027_level_plan_funding.py"
    ).read_text()
    for word in (*OUTCOMES, *NOT_FUNDED_REASONS, *CASH_REASONS, "reserved"):
        assert re.search(rf"'{word}'", migration), word


def test_a_plan_without_a_scoring_run_reads_as_unranked() -> None:
    assert plan_row().scoring_rank is None and plan_row().scoring_score is None


# --- the SQL account lock's wait (no database: a fake backend) ----------------------------


class _Backend:
    """One attempt at the lock, answering ``try_acquire`` from a script."""

    def __init__(self, got: bool, log: list[str]) -> None:
        self._got = got
        self._log = log

    async def try_acquire(self, key: int) -> bool:
        self._log.append("try")
        return self._got

    async def release(self, key: int) -> None:
        self._log.append("release")

    async def holds(self) -> bool:
        return self._got


def _lock(answers: list[bool], log: list[str], *, timeout: float = 10.0) -> Any:
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        SqlAccountLock,
    )

    script = iter(answers)
    clock = {"now": 0.0}
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    lock = SqlAccountLock(
        lambda: _Backend(next(script), log),
        timeout=timeout,
        first_backoff=0.1,
        max_backoff=0.4,
        clock=lambda: clock["now"],
        sleep=sleep,
    )
    lock.sleeps = sleeps  # type: ignore[attr-defined]
    return lock


@pytest.mark.asyncio
async def test_the_lock_is_tried_with_backoff_and_held_by_the_winner() -> None:
    log: list[str] = []
    lock = _lock([False, False, False, True], log)
    async with lock.hold(ACCOUNT) as lease:
        # The winner keeps its backend: the release comes only after the body.
        assert log == ["try"] * 4
        await lease.check()
    assert lock.sleeps == [0.1, 0.2, 0.4]  # doubling, capped
    assert log == ["try"] * 4 + [
        "release"
    ]  # a loser releases nothing: it holds nothing


@pytest.mark.asyncio
async def test_the_lock_gives_up_as_busy_and_never_starts_the_body() -> None:
    from app.services.execution_intent_gateway.level_plan_funding import (
        AccountLockBusy,
    )

    log: list[str] = []
    lock = _lock([False] * 50, log, timeout=1.0)
    started = False
    with pytest.raises(AccountLockBusy):
        async with lock.hold(ACCOUNT):
            started = True
    assert started is False
    assert sum(lock.sleeps) <= 1.0
    assert "release" not in log


@pytest.mark.asyncio
async def test_the_lock_is_released_when_the_body_fails() -> None:
    log: list[str] = []
    lock = _lock([True], log)
    with pytest.raises(RuntimeError):
        async with lock.hold(ACCOUNT):
            raise RuntimeError("boom")
    assert log == ["try", "release"]


@pytest.mark.asyncio
async def test_a_lease_whose_backend_no_longer_holds_the_lock_is_lost() -> None:
    from app.services.execution_intent_gateway.level_plan_funding import (
        AccountLockLost,
    )
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        SqlAccountLock,
    )

    class Dying(_Backend):
        alive = True

        async def holds(self) -> bool:
            return self.alive

    backend = Dying(True, [])
    lock = SqlAccountLock(lambda: backend)
    async with lock.hold(ACCOUNT) as lease:
        await lease.check()
        backend.alive = False
        with pytest.raises(AccountLockLost):
            await lease.check()


def test_the_account_key_is_a_stable_signed_64_bit_function_of_the_account() -> None:
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        account_lock_key,
    )

    key = account_lock_key(ACCOUNT)
    assert key == account_lock_key(ACCOUNT)
    assert -(2**63) <= key < 2**63
    assert key != account_lock_key(ACCOUNT[:-1] + "b")


# --- the real backend over a fake engine: committed, pid-checked -------------------------


class _Scalar:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value


class _Connection:
    """The statements and transaction boundaries of one dedicated connection."""

    def __init__(self, log: list[str], pids: list[int], *, got: bool = True) -> None:
        self.log = log
        self.pids = pids
        self.got = got

    async def execute(self, statement: Any, params: Any = None) -> _Scalar:
        sql = str(statement)
        if "pg_try_advisory_lock" in sql:
            self.log.append("acquire")
            return _Scalar(self.got)
        if "pg_backend_pid" in sql:
            self.log.append("pid")
            return _Scalar(self.pids.pop(0))
        if "pg_advisory_unlock" in sql:
            self.log.append("unlock")
            return _Scalar(True)
        if "pg_advisory_xact_lock" in sql:
            self.log.append("barrier")
            return _Scalar(None)
        raise AssertionError(sql)

    async def commit(self) -> None:
        self.log.append("commit")

    async def close(self) -> None:
        self.log.append("close")


def _engine(monkeypatch: pytest.MonkeyPatch, connection: _Connection) -> None:
    from app.core import db

    class Engine:
        async def connect(self) -> _Connection:
            return connection

    monkeypatch.setattr(db, "engine", Engine(), raising=False)


@pytest.mark.asyncio
async def test_the_lock_commits_right_after_taking_it_so_no_backend_idles_in_a_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        AccountLockBackend,
    )

    log: list[str] = []
    _engine(monkeypatch, _Connection(log, [4242, 4242]))
    backend = AccountLockBackend()
    assert await backend.try_acquire(7) is True
    # Taken, committed (the session-level lock survives it), then the barrier wait
    # and the pid in one transaction, committed.
    assert log == ["acquire", "commit", "barrier", "pid", "commit"]
    assert backend.proof() == (7, 4242)
    assert await backend.holds() is True
    assert log[-2:] == ["pid", "commit"]  # the check leaves no transaction open
    await backend.release(7)
    assert log[-2:] == ["unlock", "commit"] or log[-1] == "close"


@pytest.mark.asyncio
async def test_a_backend_that_changed_under_the_lock_does_not_hold_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        AccountLockBackend,
    )

    # A killed backend can be replaced on the connection's next use; the new one has
    # no lock, and its pid says so.
    _engine(monkeypatch, _Connection([], [4242, 9999]))
    backend = AccountLockBackend()
    assert await backend.try_acquire(7) is True
    assert await backend.holds() is False


@pytest.mark.asyncio
async def test_a_backend_that_cannot_answer_does_not_hold_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        AccountLockBackend,
    )

    _engine(monkeypatch, _Connection([], [4242]))  # no second pid: the read fails
    backend = AccountLockBackend()
    assert await backend.try_acquire(7) is True
    assert await backend.holds() is False


@pytest.mark.asyncio
async def test_a_refused_attempt_holds_no_connection_and_no_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        AccountLockBackend,
    )

    log: list[str] = []
    _engine(monkeypatch, _Connection(log, [], got=False))
    backend = AccountLockBackend()
    assert await backend.try_acquire(7) is False
    assert "close" in log and "pid" not in log
    assert await backend.holds() is False


# --- hk 8061: the lock is the round's for the whole round --------------------------------


@pytest.mark.asyncio
async def test_the_lock_is_checked_before_every_intent_is_stored() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    b = plan(90002, "222222", scoring_rank=2)
    r = Round(a, b, cash=5_000_000)
    first, second = await r.run(90001, 90002)
    assert first.result is not None and second.result is not None
    checks = [e for e in r.events if e.startswith(("check:", "store:"))]
    assert [c.split(":")[0] for c in checks] == ["check", "store", "check", "store"]
    # And the whole round sits inside the lock: unlock is the last thing.
    assert r.events[-1] == f"unlock:{ACCOUNT}"


@pytest.mark.asyncio
async def test_a_lock_lost_mid_round_stores_nothing_more_and_records_nothing_new() -> (
    None
):
    a = plan(90001, "111111", scoring_rank=1)
    b = plan(90002, "222222", scoring_rank=2)
    c = plan(90003, "333333", scoring_rank=3)
    r = Round(a, b, c, cash=5_000_000)
    r.lock.lost_after = 1  # the first check passes, the second finds the lock gone
    first, second, third = await r.run(90001, 90002, 90003)
    assert first.result is not None and first.result.created
    for entry in (second, third):
        assert refusal(entry).code == "account_busy"
        assert refusal(entry).detail == {"reason": "lock_lost"}
    assert r.funded() == ["111111"]  # only what was stored under the lock
    # The decision record has the one funded plan and no row for the lost ones: the
    # closed outcome/reason vocabulary has nothing true to say about them.
    assert [e.symbol for e in r.recorder.entries] == ["111111"]


@pytest.mark.asyncio
async def test_a_lock_lost_before_the_first_intent_funds_nobody() -> None:
    a = plan(90001, "111111", scoring_rank=1)
    r = Round(a, cash=5_000_000)
    r.lock.lost_after = 0
    (entry,) = await r.run(90001)
    assert refusal(entry).code == "account_busy"
    assert r.funded() == [] and r.recorder.entries == []
    (retry,) = await Round(a, cash=5_000_000).run(90001)  # a fresh round can serve it
    assert retry.result is not None and retry.result.created


# --- hk 8061: a superseded plan version releases its unsent hold --------------------------


def _republish(r: Round, symbol: str, **overrides: Any) -> Any:
    """A newer version of the symbol's plan, as the producer would publish it."""
    return r.table.add(
        symbol=symbol,
        quantity=Decimal("100"),
        price_lower=Decimal("10000"),
        price_upper=Decimal("10200"),
        invalidation_price=Decimal("9400"),
        **overrides,
    )


@pytest.mark.asyncio
async def test_a_superseded_version_that_never_sent_releases_its_hold() -> None:
    # The reviewer's case: cash 2,000,000, v1 issued for 1,000,000 but never triggered,
    # then v2 published. v1 can never send (plan_version_stale), so it holds nothing.
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    (issued,) = await r.run(90001)
    assert issued.result is not None
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == COST

    v2 = _republish(r, "111111", scoring_rank=1)
    assert v2.plan_version == 2
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert book.total_krw == 0
    assert [(h.basis, h.amount_krw) for h in book.held] == [("released", 0)]

    (second,) = await r.run(v2.plan_id)
    assert second.result is not None and second.result.created
    record = r.record_of("111111")
    assert (record.reserved_krw, record.available_krw) == (0, 2_000_000 - 0)


@pytest.mark.asyncio
async def test_repeated_republishing_does_not_pile_up_dead_holds() -> None:
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    other = plan(90009, "999999", scoring_rank=2)
    r = Round(v1, other, cash=2_000_000)
    await r.run(90001)
    v2 = _republish(r, "111111", scoring_rank=1)
    await r.run(v2.plan_id)
    v3 = _republish(r, "111111", scoring_rank=1)
    # Two dead versions would hold 2,000,000 and leave nothing for anyone else.
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == 0
    (third, queued) = await r.run(v3.plan_id, 90009)
    assert third.result is not None and queued.result is not None  # both fit: 2 x COST
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == (
        2 * COST
    )


@pytest.mark.asyncio
async def test_the_current_version_keeps_its_hold() -> None:
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    await r.run(90001)
    _republish(r, "222222")  # another symbol's version is not this one's successor
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == COST


@pytest.mark.asyncio
async def test_a_superseded_version_keeps_the_hold_of_an_order_it_sent() -> None:
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    (issued,) = await r.run(90001)
    root = r.send(issued, "7001")
    r.evidence.working(root, "7001")
    _republish(r, "111111")
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    # Nothing is left to send, but the order is the broker's until the ledger says so.
    assert [(h.basis, h.amount_krw) for h in book.held] == [("open", COST)]

    r.evidence.settled(root, "7001")
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == 0


@pytest.mark.asyncio
async def test_a_superseded_version_with_an_unplaceable_order_stays_fully_held() -> (
    None
):
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    (issued,) = await r.run(90001)
    r.send(issued, "7001")  # accepted in the journal, nothing in the ledger
    _republish(r, "111111")
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert book.total_krw == COST  # unknown never frees cash


@pytest.mark.asyncio
async def test_a_partly_filled_superseded_order_is_consumed_not_released_twice() -> (
    None
):
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    (issued,) = await r.run(90001)
    root = r.send(issued, "7001")
    r.evidence.working(root, "7001", filled=40)
    _republish(r, "111111")
    book = await reserved_for_account(r.source, r.evidence, now=NOW)
    assert [(h.basis, h.amount_krw) for h in book.held] == [("open", 600_000)]


@pytest.mark.asyncio
async def test_a_version_the_store_cannot_place_stays_held() -> None:
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=2_000_000)
    await r.run(90001)
    _republish(r, "111111")

    async def unknown(*, market: str, symbol: str) -> None:
        return None

    r.source.latest_version = unknown  # type: ignore[method-assign]
    assert (await reserved_for_account(r.source, r.evidence, now=NOW)).total_krw == COST


def test_held_notional_releases_only_the_unsent_part_when_superseded() -> None:
    intent = _intent()
    assert held_notional(intent, (), LedgerEvidence(), now=NOW).amount_krw == COST
    gone = held_notional(intent, (), LedgerEvidence(), now=NOW, superseded=True)
    assert (gone.amount_krw, gone.basis) == (0, "released")
    sent = _child("k", ChildState.ACCEPTED)
    kept = held_notional(intent, (sent,), LedgerEvidence(), now=NOW, superseded=True)
    assert (kept.amount_krw, kept.basis) == (COST, "open")


@pytest.mark.asyncio
async def test_the_latest_version_is_read_once_per_symbol_in_a_round() -> None:
    v1 = plan(90001, "111111", scoring_rank=1, plan_version=1)
    r = Round(v1, cash=5_000_000)
    await r.run(90001)
    v2 = _republish(r, "111111", scoring_rank=1)
    await r.run(v2.plan_id)
    reads = {"n": 0}
    original = r.source.latest_version

    async def counting(*, market: str, symbol: str) -> int | None:
        reads["n"] += 1
        return await original(market=market, symbol=symbol)

    r.source.latest_version = counting  # type: ignore[method-assign]
    await reserved_for_account(r.source, r.evidence, now=NOW)
    assert reads["n"] == 1  # two intents of one symbol, one read


@pytest.mark.asyncio
async def test_a_lease_lost_before_the_store_commit_stores_nothing() -> None:
    """hk 8500: the store's own transaction proves the lock before it commits."""
    from app.services.execution_intent_gateway import store as store_module

    executed: list[str] = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, statement, params=None):
            executed.append(str(statement))

        async def scalar(self, statement, params=None):
            sql = str(statement)
            executed.append(sql)
            if "pg_locks" in sql:
                assert params == {"pid": 4242, "classid": 0, "objid": 7}
                return False  # the backend that took the lock is gone
            return None

        async def commit(self):
            executed.append("commit")

    from app.schemas.execution_intent import ExecutionIntentV1
    from tests.services.execution_intent_gateway.test_intent_schema import (
        intent_payload,
    )

    intent = ExecutionIntentV1.model_validate(intent_payload())
    gateway_store = store_module.SqlAlchemyGatewayStore(lambda: Session())
    with pytest.raises(store_module.IntentNotStorable, match="account_lock_lost"):
        await gateway_store.store_intent(
            intent, now=intent.expires_at - timedelta(hours=1), account_lock=(7, 4242)
        )
    assert "commit" not in executed
    barrier = next(i for i, sql in enumerate(executed) if "xact_lock_shared" in sql)
    check = next(i for i, sql in enumerate(executed) if "pg_locks" in sql)
    assert barrier < check
