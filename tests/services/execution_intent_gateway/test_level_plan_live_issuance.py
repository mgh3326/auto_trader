"""hk 8274 — level plan issuance for ``kis_live`` (KRX regular session) and rule A.

Fake-backed. The table's append-only triggers and grants run in CI.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID

import pytest

from app.schemas.execution_intent import LevelPlanIntentV3, LiveKisLevelPlanIntentV3
from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.kis_live_final_fill import (
    REFUSAL_REASONS,
    LiveSettled,
    NoFinalFill,
    OrderKey,
    final_fill_from_inquiry,
    live_intent_unsettled,
    read_live_settlement,
    record_final_fill,
)
from app.services.execution_intent_gateway.level_plan_funding import CashUnknown
from app.services.execution_intent_gateway.level_plan_funding_io import (
    KisLiveCashReader,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    IssueRequest,
    LevelPlanRefused,
    build_level_plan_intent,
    check_row,
    issue_level_plan_intent,
    issue_level_plan_intents,
    reserved_for_account,
)
from app.services.execution_intent_gateway.plan_binding import (
    KisLiveLedgerSettlement,
)
from app.services.execution_intent_gateway.store import (
    IntentNotStorable,
    SqlAlchemyGatewayStore,
)
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    DAY,
    NOW,
    SYMBOL,
    FakeCash,
    FakeEvidence,
    FakeSource,
    LevelTable,
    MemoryWriter,
    fake_close,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import reduce_row
from tests.services.execution_intent_gateway.support import MemoryGatewayStore

pytestmark = pytest.mark.unit

#: The refusal codes this file exercises; the closed-vocabulary test imports it.
LIVE_REFUSALS = frozenset(
    {
        "account_not_supported",
        "account_type_not_live",
        "strategy_not_live",
        "strategy_unavailable",
        "kis_live_disabled",
        # hk 8459: a live NXT row no path could send
        "kis_live_nxt_disabled",
        "pilot_killed",
        "pilot_envelope_refused",
        "pilot_order_terms_refused",
    }
)

LIVE_ACCOUNT_REF = "acct_" + "b" * 32


def live_row(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "account_type": "live",
        "mock_only": False,
        "quantity": 50,
    }
    values.update(overrides)
    return plan_row(**values)


class FakeLive:
    """Registry stage and rule-A settlement: ``live`` and ``settled`` by root."""

    def __init__(self, *, live: bool = True, error: bool = False) -> None:
        self.live = live
        self.error = error
        self.settled_roots: dict[str, int] = {}
        self.strategy_reads: list[tuple[str, str]] = []

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        self.strategy_reads.append((strategy, market))
        if self.error:
            raise RuntimeError("registry down")
        return self.live

    async def nxt_eligible(self, symbol: str, *, now: Any) -> bool:
        return True

    def nxt_send_enabled(self) -> bool:
        return True

    async def pilot_killed(self, *, now: Any) -> bool:
        return False

    async def settled(self, roots: Sequence[str]) -> Mapping[str, LiveSettled]:
        return {
            root: LiveSettled(root, self.settled_roots[root])
            for root in roots
            if root in self.settled_roots
        }


class Harness:
    def __init__(self, *rows: Any, live: FakeLive | None = None) -> None:
        self.table = LevelTable(*(rows or (live_row(),)))
        self.store = MemoryGatewayStore(events=[])
        self.source = FakeSource(self.table, self.store)
        self.evidence = FakeEvidence()
        self.writer = MemoryWriter(self.store)
        self.cash = FakeCash()
        self.funding = make_funding(self.cash, account="kis_live")
        self.live = live if live is not None else FakeLive()
        self.cancels: list[Any] = []

    async def cancel(self, child: Any) -> Any:
        self.cancels.append(child)
        raise AssertionError("a live prior order is never cancelled here")

    async def issue(self, plan_id: int = 90001, **request: Any) -> Any:
        fields: dict[str, Any] = {
            "plan_id": plan_id,
            "position": 0,
            "account_ref": LIVE_ACCOUNT_REF,
            "account": "kis_live",
        }
        fields.update(request)
        return await issue_level_plan_intent(
            self.source,
            self.evidence,
            self.writer,
            request=IssueRequest(**fields),
            now=NOW,
            funding=self.funding,
            cancel=self.cancel,
            session_close=fake_close,
            live=self.live,
        )

    def prior(
        self,
        *,
        plan_id: int = 80001,
        version: int = 2,
        state: ChildState = ChildState.ACCEPTED,
        key: str = "lps:prior",
        order_no: str | None = "777",
    ) -> UUID:
        row = self.table.add(
            plan_id=plan_id,
            plan_version=version,
            account_type="live",
            mock_only=False,
            quantity=50,
        )
        # The newest version must stay the one being issued.
        self.table.rows[90001] = replace(
            self.table.rows[90001], plan_version=version + 1
        )
        intent = build_level_plan_intent(
            row=row,
            parsed=check_row(row, now=NOW, account="kis_live"),
            account_ref=LIVE_ACCOUNT_REF,
            position=0,
            prior_filled_quantity=0,
            issue_day=DAY,
            session_close=fake_close(DAY)[1],
            account="kis_live",
        )
        self.store.intents[intent.intent_id] = _snapshot(intent)
        child = ChildSnapshot(
            child_id=len(self.store.children) + 1,
            idempotency_key=key,
            request_digest="d",
            action="submit",
            target_idempotency_key=None,
            quantity=intent.max_quantity,
            limit_price_krw=intent.limit_price_krw,
            state=state,
            refusal_reason=None,
            broker_order_id=order_no,
            result=None,
            created_at=NOW,
        )
        self.store.children.append(child)
        self.store._intent_of_child[child.child_id] = intent.intent_id
        return intent.intent_id


def _snapshot(intent: Any) -> Any:
    from app.services.execution_intent_gateway.plan_binding import (
        snapshot_of_level_plan,
    )

    return snapshot_of_level_plan(intent)


# --- issuance --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_live_strategy_issues_a_kis_live_krx_intent() -> None:
    harness = Harness()
    result = await harness.issue()
    intent = result.intent
    assert isinstance(intent, LiveKisLevelPlanIntentV3)
    assert (intent.account, intent.venue) == ("kis_live", "krx")
    binding = intent.level_plan
    assert (binding.market, binding.venue, binding.session) == (
        "kr",
        "KRX",
        "krx_regular",
    )
    assert harness.live.strategy_reads == [("level_plan.level-plan-v1", "kr")]
    assert result.snapshot.account == "kis_live"


@pytest.mark.asyncio
async def test_a_non_live_strategy_is_refused_and_nothing_is_stored() -> None:
    harness = Harness(live=FakeLive(live=False))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "strategy_not_live"
    assert harness.writer.stored == [] and harness.cash.reads == 0


@pytest.mark.asyncio
async def test_an_unreadable_registry_or_no_live_facts_refuses() -> None:
    harness = Harness(live=FakeLive(error=True))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "strategy_unavailable"

    bare = Harness()
    with pytest.raises(LevelPlanRefused) as refused:
        await issue_level_plan_intent(
            bare.source,
            bare.evidence,
            bare.writer,
            request=IssueRequest(
                plan_id=90001,
                position=0,
                account_ref=LIVE_ACCOUNT_REF,
                account="kis_live",
            ),
            now=NOW,
            funding=bare.funding,
            session_close=fake_close,
        )
    assert refused.value.code == "strategy_unavailable"
    assert bare.writer.stored == []


@pytest.mark.asyncio
async def test_unknown_live_cash_is_refused() -> None:
    harness = Harness()
    harness.cash.error = "cash_field_missing"
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "cash_unknown"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_rows_and_accounts_must_match() -> None:
    with pytest.raises(LevelPlanRefused) as refused:
        await Harness(plan_row()).issue()
    assert refused.value.code == "account_type_not_live"
    with pytest.raises(LevelPlanRefused) as refused:
        await Harness().issue(account="kis_live_us")
    assert refused.value.code == "account_not_supported"


_NXT_AFTER = {"market": "kr_nxt", "venue": "NXT", "session": "nxt_after"}


@pytest.mark.asyncio
async def test_a_live_nxt_after_row_issues_an_nxt_intent_to_the_session_end() -> None:
    harness = Harness(live_row(symbol="005930", quantity=150, **_NXT_AFTER))
    result = await harness.issue()
    intent = result.intent
    assert (intent.account, intent.venue) == ("kis_live", "nxt")
    assert intent.level_plan.session == "nxt_after"
    # p2_order_quantity(10_000) of the plan's 150, until 20:00 KST (11:00 UTC).
    assert intent.max_quantity == 100
    assert intent.expires_at.isoformat() == "2026-12-02T11:00:00+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "code"),
    [
        # 123456 is not a P2 symbol.
        ({}, "pilot_envelope_refused"),
        # 50 shares are fewer than p2_order_quantity(10_000) = 100.
        ({"symbol": "005930"}, "pilot_order_terms_refused"),
        # NOW is 10:00 KST, after the NXT premarket ended.
        ({"symbol": "005930", "session": "nxt_pre"}, "session_closed"),
        ({"symbol": "005930", "session": "krx_regular"}, "session_not_supported"),
        ({"symbol": "005930", "venue": "KRX"}, "venue_not_supported"),
    ],
)
async def test_a_live_nxt_row_that_cannot_be_issued_stores_nothing(
    changes: dict[str, Any], code: str
) -> None:
    harness = Harness(live_row(**{**_NXT_AFTER, **changes}))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == code
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_a_krx_row_naming_the_nxt_venue_is_refused() -> None:
    harness = Harness(live_row(venue="NXT"))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "venue_not_supported"


@pytest.mark.asyncio
async def test_a_superseded_live_version_is_refused() -> None:
    harness = Harness(live_row())
    harness.table.add(account_type="live", mock_only=False, quantity=50)
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "plan_version_stale"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_existing_kis_mock_issuance_is_unchanged() -> None:
    harness = Harness(plan_row())
    harness.funding = make_funding(harness.cash)  # the mock account's own funding
    result = await harness.issue(account_ref=ACCOUNT, account="kis_mock")
    assert isinstance(result.intent, LevelPlanIntentV3)
    assert result.intent.account == "kis_mock"
    assert harness.live.strategy_reads == []


# --- prior live orders: rule A --------------------------------------------------


@pytest.mark.asyncio
async def test_a_prior_ack_with_an_empty_ledger_is_not_settled() -> None:
    harness = Harness()
    harness.prior()  # accepted, no recorded final fill
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "prior_intent_unsettled"
    assert harness.cancels == [] and harness.writer.stored == []


@pytest.mark.asyncio
@pytest.mark.parametrize("final", [0, 20])
async def test_a_recorded_final_fill_settles_and_reduces_the_remainder(
    final: int,
) -> None:
    harness = Harness()
    harness.prior()
    harness.live.settled_roots["lps:prior"] = final
    result = await harness.issue()
    assert result.prior_filled_quantity == final
    assert result.intent.max_quantity == 50 - final


@pytest.mark.asyncio
async def test_an_uncertain_child_resolves_only_from_evidence() -> None:
    harness = Harness()
    harness.prior(state=ChildState.UNCERTAIN, order_no=None)
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "prior_intent_unsettled"
    harness.live.settled_roots["lps:prior"] = 0
    result = await harness.issue()
    assert result.created is True


def _child(key: str, state: ChildState, action: str = "submit", target=None) -> Any:
    return ChildSnapshot(
        child_id=1,
        idempotency_key=key,
        request_digest="d",
        action=action,
        target_idempotency_key=target,
        quantity=None if action == "cancel" else 1,
        limit_price_krw=None if action == "cancel" else 1000,
        state=state,
        refusal_reason=None,
        broker_order_id=None,
        result=None,
        created_at=NOW,
    )


def test_live_intent_unsettled_rules() -> None:
    submit = _child("a", ChildState.ACCEPTED)
    cancel = _child("x", ChildState.UNCERTAIN, action="cancel", target="a")
    assert live_intent_unsettled([submit, cancel], {}) is True
    assert live_intent_unsettled([submit, cancel], {"a": object()}) is False
    sending = _child("b", ChildState.SENDING)
    assert live_intent_unsettled([sending], {}) is True
    assert live_intent_unsettled([sending], {"b": object()}) is False
    not_sent = replace(_child("c", ChildState.NOT_SENT))
    assert live_intent_unsettled([not_sent], {}) is False


@pytest.mark.asyncio
async def test_a_live_unsettled_buy_holds_its_full_notional() -> None:
    harness = Harness()
    harness.prior()
    book = await reserved_for_account(
        harness.source,
        harness.evidence,
        now=NOW,
        account="kis_live",
        live=harness.live,
    )
    assert book.total_krw >= 50 * 10_000
    harness.live.settled_roots["lps:prior"] = 0
    released = await reserved_for_account(
        harness.source,
        harness.evidence,
        now=NOW,
        account="kis_live",
        live=harness.live,
    )
    assert released.total_krw < book.total_krw


@pytest.mark.asyncio
async def test_a_live_reduce_takes_the_proven_sellable_and_settled_sells() -> None:
    from datetime import timedelta

    from app.services.execution_intent_gateway.level_plan_issuer import (
        build_reduce_intent,
        check_reduce_row,
    )

    row = reduce_row(account_type="live", mock_only=False, quantity=80)
    harness = Harness(row)
    # An earlier day's take-profit of the same version sold 30, proven by rule A.
    prior = build_reduce_intent(
        row=row,
        parsed=check_reduce_row(row, now=NOW, account="kis_live"),
        account_ref=LIVE_ACCOUNT_REF,
        position=120,
        sellable=80,
        prior_filled_quantity=0,
        issue_day=DAY - timedelta(days=1),
        session_close=fake_close(DAY)[1],
        delivery="pre_submit",
        leg="target",
        account="kis_live",
    )
    harness.store.intents[prior.intent_id] = _snapshot(prior)
    child = _child("lps:sold", ChildState.ACCEPTED)
    harness.store.children.append(child)
    harness.store._intent_of_child[child.child_id] = prior.intent_id
    request = {
        "plan_id": row.plan_id,
        "position": 90,
        "delivery": "pre_submit",
        "leg": "target",
        "sellable": 70,
    }
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(**request)
    assert refused.value.code == "prior_intent_unsettled"

    harness.live.settled_roots["lps:sold"] = 30
    result = await harness.issue(**request)
    assert isinstance(result.intent, LiveKisLevelPlanIntentV3)
    assert result.intent.side == "sell"
    assert result.prior_filled_quantity == 30
    # min(planned 80 - sold 30, broker sellable 70)
    assert result.intent.max_quantity == 50


# --- the recorder -----------------------------------------------------------------

KEY = OrderKey(
    root_key="lps:a",
    order_no="0000777",
    order_day=date(2026, 12, 2),
    symbol=SYMBOL,
    side="buy",
    ordered_qty=10,
)


def _inq(**overrides: Any) -> dict[str, Any]:
    row = {
        "odno": "0000777",
        "orgn_odno": "",
        "ord_dt": "20261202",
        "pdno": SYMBOL,
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "10",
        "tot_ccld_qty": "4",
        "rmn_qty": "0",
    }
    row.update(overrides)
    return row


def test_final_fill_reads_the_exact_order_including_zero() -> None:
    assert final_fill_from_inquiry(KEY, [_inq()], complete=True).final_filled_qty == 4
    zero = final_fill_from_inquiry(KEY, [_inq(tot_ccld_qty="0")], complete=True)
    assert zero.final_filled_qty == 0
    # The same reading on two pages is one reading.
    assert (
        final_fill_from_inquiry(KEY, [_inq(), _inq()], complete=True).inquiry_rows == 2
    )


@pytest.mark.parametrize(
    ("rows", "complete", "reason"),
    [
        ([_inq()], False, "inquiry_incomplete"),
        ([], True, "order_not_found"),
        ([_inq(odno="778")], True, "order_not_found"),
        # Two cumulative snapshots of one order are never summed (r4782703286).
        (
            [_inq(tot_ccld_qty="4", rmn_qty="6"), _inq(tot_ccld_qty="6", rmn_qty="4")],
            True,
            "order_ambiguous",
        ),
        ([_inq(rmn_qty="6")], True, "order_still_open"),
        ([_inq(ord_dt="20261201")], True, "order_mismatch"),
        ([_inq(sll_buy_dvsn_cd="01")], True, "order_mismatch"),
        ([_inq(ord_qty="11")], True, "order_mismatch"),
        ([_inq(tot_ccld_qty="")], True, "quantity_unreadable"),
        (
            [_inq(), _inq(odno="900", orgn_odno="777", rmn_qty="3")],
            True,
            "order_still_open",
        ),
    ],
)
def test_final_fill_refuses_what_it_cannot_prove(rows, complete, reason) -> None:
    with pytest.raises(NoFinalFill) as refused:
        final_fill_from_inquiry(KEY, rows, complete=complete)
    assert refused.value.reason == reason
    assert reason in REFUSAL_REASONS


class RecordingSession:
    def __init__(self, rows: Sequence[Any] = ()) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._rows = rows

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.executed.append((str(statement), params))
        rows = self._rows

        class _Result:
            def all(self_inner) -> Sequence[Any]:
                return rows

        return _Result()


def _ledger(value: int):
    async def read(session: Any, key: OrderKey) -> int:
        return value

    return read


@pytest.mark.asyncio
async def test_the_recorder_writes_only_when_broker_and_ledger_agree() -> None:
    async def inquiry(key: OrderKey):
        return [_inq()], True

    session = RecordingSession()
    with pytest.raises(NoFinalFill) as refused:
        await record_final_fill(
            session, KEY, inquiry=inquiry, now=NOW, ledger=_ledger(0)
        )
    assert refused.value.reason == "ledger_disagrees"
    assert session.executed == []

    final = await record_final_fill(
        session, KEY, inquiry=inquiry, now=NOW, ledger=_ledger(4)
    )
    assert final.final_filled_qty == 4
    ((sql, params),) = session.executed
    assert "INSERT INTO review.kis_live_final_fill_evidence" in sql
    assert params["final"] == params["ledger"] == 4
    assert params["order_no"] == "777"


@pytest.mark.asyncio
async def test_a_cancel_ack_with_an_empty_ledger_is_never_zero() -> None:
    # The broker read failed: nothing is known, nothing is written.
    async def failed(key: OrderKey):
        return (), False

    session = RecordingSession()
    with pytest.raises(NoFinalFill) as refused:
        await record_final_fill(
            session, KEY, inquiry=failed, now=NOW, ledger=_ledger(0)
        )
    assert refused.value.reason == "inquiry_incomplete"
    assert session.executed == []


class _Row:
    def __init__(self, **values: Any) -> None:
        self.__dict__.update(values)


def _evidence_row(final: int, order_no: str = "777") -> _Row:
    return _Row(
        root_key="lps:a",
        order_no=order_no,
        order_day=date(2026, 12, 2),
        symbol=SYMBOL,
        side="buy",
        ordered_qty=10,
        final_filled_qty=final,
    )


@pytest.mark.asyncio
async def test_settlement_rechecks_the_ledger() -> None:
    session = RecordingSession([_evidence_row(4)])
    settled = await read_live_settlement(session, ["lps:a"], ledger=_ledger(4))
    assert settled["lps:a"].final_filled_qty == 4
    moved = await read_live_settlement(session, ["lps:a"], ledger=_ledger(5))
    assert moved == {}
    doubled = RecordingSession([_evidence_row(4), _evidence_row(4, "778")])
    assert await read_live_settlement(doubled, ["lps:a"], ledger=_ledger(4)) == {}
    assert await read_live_settlement(RecordingSession(), [], ledger=_ledger(0)) == {}


@pytest.mark.asyncio
async def test_the_gateway_settlement_reads_only_the_recorded_fact() -> None:
    terminal = await KisLiveLedgerSettlement().terminal(RecordingSession(), ["lps:a"])
    assert terminal == {"lps:a": False}


# --- live cash ----------------------------------------------------------------------


class _Client:
    def __init__(self, summary: Any = None, error: bool = False) -> None:
        self.summary = summary
        self.error = error
        self.calls: list[bool] = []

    async def inquire_domestic_cash_balance(self, *, is_mock: bool) -> Any:
        self.calls.append(is_mock)
        if self.error:
            raise RuntimeError("down")
        return self.summary


@pytest.mark.asyncio
async def test_the_live_cash_reader_is_strict() -> None:
    client = _Client({"raw": {"stck_cash_ord_psbl_amt": "1234567.9"}})
    read = await KisLiveCashReader(client=client, clock=lambda: NOW).read()
    assert read.orderable_krw == 1_234_567 and client.calls == [False]
    for bad in (
        _Client(error=True),
        _Client({"raw": {}}),
        _Client({"raw": {"stck_cash_ord_psbl_amt": "x"}}),
    ):
        with pytest.raises(CashUnknown):
            await KisLiveCashReader(client=bad, clock=lambda: NOW).read()


# --- hk 8353: one call funds one account (#2966 r4789722452) ------------------------


def _live_and_mock_requests(harness: Harness) -> list[IssueRequest]:
    mock_row = harness.table.add(symbol="000660", plan_id=90002)
    return [
        IssueRequest(
            plan_id=90001,
            position=0,
            account_ref=LIVE_ACCOUNT_REF,
            account="kis_live",
        ),
        IssueRequest(
            plan_id=mock_row.plan_id,
            position=0,
            account_ref=ACCOUNT,
            account="kis_mock",
        ),
    ]


async def _issue_batch(harness: Harness, requests: list[IssueRequest]) -> Any:
    return await issue_level_plan_intents(
        harness.source,
        harness.evidence,
        harness.writer,
        requests=requests,
        now=NOW,
        funding=harness.funding,
        cancel=harness.cancel,
        session_close=fake_close,
        live=harness.live,
    )


@pytest.mark.asyncio
async def test_r4789722452_a_batch_never_funds_another_accounts_request() -> None:
    harness = Harness()
    live_entry, mock_entry = await _issue_batch(
        harness, _live_and_mock_requests(harness)
    )
    # The live request is funded from the live cash; the mock request is refused
    # whole (it would have been funded from, and reserved under, the live account).
    assert live_entry.result is not None and live_entry.refusal is None
    assert mock_entry.result is None and mock_entry.refusal is not None
    assert mock_entry.refusal.code == "account_not_supported"
    assert mock_entry.refusal.detail == {
        "account": "kis_mock",
        "funded_account": "kis_live",
    }
    assert [i.account for i in harness.writer.stored] == ["kis_live"]
    assert harness.cash.reads == 1


@pytest.mark.asyncio
async def test_r4789722452_a_live_request_is_never_funded_from_mock_funding() -> None:
    harness = Harness()
    harness.funding = make_funding(harness.cash)  # the mock account's funding
    live_entry, mock_entry = await _issue_batch(
        harness, _live_and_mock_requests(harness)
    )
    assert live_entry.refusal is not None
    assert live_entry.refusal.code == "account_not_supported"
    assert mock_entry.result is not None
    assert [i.account for i in harness.writer.stored] == ["kis_mock"]
    assert harness.live.strategy_reads == []


@pytest.mark.asyncio
async def test_r4789722452_two_account_references_in_one_call_refuse_every_request() -> (
    None
):
    harness = Harness()
    other = harness.table.add(symbol="000660", plan_id=90002, account_type="live")
    requests = [
        IssueRequest(
            plan_id=90001,
            position=0,
            account_ref=LIVE_ACCOUNT_REF,
            account="kis_live",
        ),
        IssueRequest(
            plan_id=other.plan_id,
            position=0,
            account_ref="acct_" + "c" * 32,
            account="kis_live",
        ),
    ]
    entries = await _issue_batch(harness, requests)
    assert [e.refusal.code for e in entries if e.refusal] == [
        "account_unassigned",
        "account_unassigned",
    ]
    assert harness.writer.stored == [] and harness.cash.reads == 0
    assert harness.live.strategy_reads == []


# --- hk 8353: the E1 live gate off is a closed answer (#2967 r4790496095) -----------


@pytest.mark.asyncio
async def test_r4790496095_a_live_intent_the_store_will_not_hold_is_refused_closed() -> (
    None
):
    harness = Harness()

    async def gate_off(intent: Any, *, now: Any) -> None:
        raise IntentNotStorable("kis_live_disabled")

    harness.writer.store_intent = gate_off  # type: ignore[method-assign]
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "kis_live_disabled"


@pytest.mark.asyncio
async def test_r4790496095_the_real_store_with_the_gate_off_gives_that_answer() -> None:
    harness = Harness()
    on = await harness.issue()  # an intent built for kis_live
    assert isinstance(on.intent, LiveKisLevelPlanIntentV3)
    # The real store refuses before it opens a session while the gate is not "true".
    store = SqlAlchemyGatewayStore(lambda: None, environment={})  # type: ignore[arg-type,return-value]
    harness2 = Harness()
    harness2.writer.store_intent = store.store_intent  # type: ignore[method-assign]
    with pytest.raises(LevelPlanRefused) as refused:
        await harness2.issue()
    assert refused.value.code == "kis_live_disabled"
    assert harness2.writer.stored == []


@pytest.mark.asyncio
async def test_r4790496095_other_store_refusals_stay_closed_too() -> None:
    harness = Harness()

    async def not_live(intent: Any, *, now: Any) -> None:
        raise IntentNotStorable("strategy_not_live")

    harness.writer.store_intent = not_live  # type: ignore[method-assign]
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "strategy_not_live"

    async def window(intent: Any, *, now: Any) -> None:
        raise IntentNotStorable("intent expiry is outside the allowed window")

    harness.writer.store_intent = window  # type: ignore[method-assign]
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "intent_invalid"
