"""hk 8352 — ``scripts.kis_live_final_fill``: the operational caller of the recorder.

Fake-backed: the journal read, the KIS inquiry, the ledger and the session are
replaced; the recorder (``record_final_fill``), the pure inquiry proof and the
selection run for real. The SQL of the journal read runs in CI.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.kis_live_final_fill import (
    NoFinalFill,
    OrderKey,
    kis_inquiry_reader,
    record_final_fill,
)
from scripts import kis_live_final_fill as cli
from scripts.kis_live_final_fill import (
    InquiryOnlyClient,
    JournalState,
    Report,
    run,
)
from scripts.kis_live_final_fill import select_orders as _select_orders
from tests.services.execution_intent_gateway.support import NOW, intent_snapshot

pytestmark = pytest.mark.unit

SYMBOL = "005930"
REF = "a" * 64  # the live account this process is configured for
OTHER_REF = "b" * 64  # another account
SENT_AT = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)  # 10:00 KST, 2026-12-02
INSERT = "INSERT INTO review.kis_live_final_fill_evidence"


def child(key: str = "lps:a", **overrides: Any) -> ChildSnapshot:
    values: dict[str, Any] = {
        "child_id": 1,
        "idempotency_key": key,
        "request_digest": "d",
        "action": "submit",
        "target_idempotency_key": None,
        "quantity": 10,
        "limit_price_krw": 70_000,
        "state": ChildState.ACCEPTED,
        "refusal_reason": None,
        "broker_order_id": "0000777",
        "result": None,
        "created_at": SENT_AT,
    }
    values.update(overrides)
    return ChildSnapshot(**values)


def select_orders(
    intents: Sequence[Any],
    *,
    settled: Any,
    evidenced: Any,
    account_ref: str | None = REF,
) -> Any:
    return _select_orders(
        intents, settled=settled, evidenced=evidenced, account_ref=account_ref
    )


def live_intent(
    *children: ChildSnapshot, side: str = "buy", plan_account_ref: str | None = REF
) -> Any:
    return (
        intent_snapshot(
            account="kis_live",
            schema_version=3,
            symbol=SYMBOL,
            side=side,
            venue="krx",
            plan_account_ref=plan_account_ref,
        ),
        tuple(children or (child(),)),
    )


def inquiry_row(**overrides: Any) -> dict[str, Any]:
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


class Log:
    """Everything every fake session was asked to do."""

    def __init__(self) -> None:
        self.sessions: list[FakeSession] = []
        self.commits = 0
        self.rollbacks = 0

    @property
    def inserts(self) -> list[tuple[str, Any]]:
        return [
            (sql, params)
            for session in self.sessions
            for sql, params in session.executed
            if INSERT in sql
        ]


class _Empty:
    def all(self) -> Sequence[Any]:
        return []


class FakeSession:
    def __init__(self, log: Log) -> None:
        self.log = log
        self.executed: list[tuple[str, Any]] = []

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.executed.append((str(statement), params))
        return _Empty()

    async def commit(self) -> None:
        self.log.commits += 1

    async def rollback(self) -> None:
        self.log.rollbacks += 1


def factory(log: Log) -> Any:
    def make() -> FakeSession:
        session = FakeSession(log)
        log.sessions.append(session)
        return session

    return make


def loader(
    intents: Sequence[Any],
    *,
    settled: Sequence[str] = (),
    evidenced: Sequence[str] = (),
) -> Any:
    async def load(session: Any, *, since: datetime) -> JournalState:
        return JournalState(intents, set(settled), set(evidenced))

    return load


def inquiry_of(rows: Sequence[dict[str, Any]], *, complete: bool = True) -> Any:
    calls: list[OrderKey] = []

    async def read(key: OrderKey) -> tuple[Sequence[dict[str, Any]], bool]:
        calls.append(key)
        return rows, complete

    read.calls = calls  # type: ignore[attr-defined]
    return read


def ledger_of(total: int) -> Any:
    async def read(session: Any, key: OrderKey) -> int:
        return total

    return read


async def go(
    *,
    commit: bool,
    intents: Sequence[Any] | None = None,
    inquiry: Any = None,
    ledger: Any = None,
    settled: Sequence[str] = (),
    evidenced: Sequence[str] = (),
    log: Log | None = None,
    account_ref: str | None = REF,
) -> tuple[Report, Log]:
    log = log if log is not None else Log()
    report = await run(
        commit=commit,
        session_factory=factory(log),
        inquiry=inquiry or inquiry_of([inquiry_row()]),
        now=NOW,
        ledger=ledger or ledger_of(4),
        account_ref=lambda: account_ref,
        load=loader(
            [live_intent()] if intents is None else intents,
            settled=settled,
            evidenced=evidenced,
        ),
    )
    return report, log


# --- selecting the orders ---------------------------------------------------------


def test_an_accepted_live_order_is_asked_for_with_its_exact_identity() -> None:
    candidates, skipped = select_orders([live_intent()], settled=set(), evidenced=set())
    assert skipped == []
    ((candidate),) = candidates
    assert candidate.key == OrderKey(
        root_key="lps:a",
        order_no="0000777",
        order_day=date(2026, 12, 2),
        symbol=SYMBOL,
        side="buy",
        ordered_qty=10,
        account_ref=REF,
    )


def test_the_order_day_is_the_kst_day_the_child_was_sent() -> None:
    late = child(created_at=datetime(2026, 12, 1, 16, 0, tzinfo=UTC))  # 01:00 KST
    ((candidate),) = select_orders([live_intent(late)], settled=set(), evidenced=set())[
        0
    ]
    assert candidate.key.order_day == date(2026, 12, 2)


def test_a_settled_root_is_left_alone_and_a_never_sent_child_is_no_order() -> None:
    assert select_orders([live_intent()], settled={"lps:a"}, evidenced={"lps:a"}) == (
        [],
        [],
    )
    for state in (ChildState.REFUSED, ChildState.NOT_SENT):
        never = child(state=state, broker_order_id=None)
        assert select_orders([live_intent(never)], settled=set(), evidenced=set()) == (
            [],
            [],
        )


def test_a_root_that_cannot_be_asked_for_is_listed_not_guessed() -> None:
    uncertain = child(state=ChildState.UNCERTAIN, broker_order_id=None)
    candidates, skipped = select_orders(
        [live_intent(uncertain)], settled=set(), evidenced=set()
    )
    assert candidates == []
    assert [(s.root_key, s.reason) for s in skipped] == [("lps:a", "no_order_number")]

    blank = child(broker_order_id="  ")
    assert (
        select_orders([live_intent(blank)], settled=set(), evidenced=set())[1][0].reason
        == "no_order_number"
    )

    # A fact exists but the ledger has since moved: the table is append-only, so the
    # recorder would write nothing. It is reported, never retried.
    candidates, skipped = select_orders(
        [live_intent()], settled=set(), evidenced={"lps:a"}
    )
    assert candidates == []
    assert skipped[0].reason == "evidence_exists_unsettled"

    amended = [
        child(),
        child("lps:a:amend", action="amend", target_idempotency_key="lps:a"),
    ]
    assert (
        select_orders([live_intent(*amended)], settled=set(), evidenced=set())[1][
            0
        ].reason
        == "lineage_has_amend"
    )


def test_a_cancel_belongs_to_the_root_it_targets_and_asks_nothing_itself() -> None:
    cancel = child(
        "lps:a:cancel",
        action="cancel",
        target_idempotency_key="lps:a",
        quantity=None,
        limit_price_krw=None,
        broker_order_id=None,
    )
    candidates, skipped = select_orders(
        [live_intent(child(), cancel)], settled=set(), evidenced=set()
    )
    assert skipped == [] and [c.key.root_key for c in candidates] == ["lps:a"]


# --- dry run ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dry_run_proves_the_order_and_writes_nothing() -> None:
    report, log = await go(commit=False)

    (result,) = report.results
    assert (result.status, result.final_filled_qty) == ("would_record", 4)
    assert report.exit_code == 0 and report.mode == "dry-run"
    assert log.inserts == []
    assert log.commits == 0
    # Every transaction it opened was read-only from its first statement.
    for session in log.sessions:
        assert session.executed[0][0] == "SET TRANSACTION READ ONLY"


@pytest.mark.asyncio
async def test_a_dry_run_prints_what_the_same_commit_records() -> None:
    preview, _ = await go(commit=False)
    committed, log = await go(commit=True)
    assert preview.results[0].final_filled_qty == committed.results[0].final_filled_qty
    ((sql, params),) = log.inserts
    assert params["final"] == params["ledger"] == 4
    assert (params["root_key"], params["order_no"]) == ("lps:a", "777")


@pytest.mark.asyncio
async def test_the_recorder_itself_skips_the_insert_on_dry_run() -> None:
    log = Log()
    session = FakeSession(log)
    key = select_orders([live_intent()], settled=set(), evidenced=set())[0][0].key
    final = await record_final_fill(
        session,
        key,
        inquiry=inquiry_of([inquiry_row()]),
        now=NOW,
        ledger=ledger_of(4),
        dry_run=True,
    )
    assert final.final_filled_qty == 4 and session.executed == []
    # The same refusals still apply on a dry run.
    with pytest.raises(NoFinalFill) as refused:
        await record_final_fill(
            session,
            key,
            inquiry=inquiry_of([inquiry_row()]),
            now=NOW,
            ledger=ledger_of(0),
            dry_run=True,
        )
    assert refused.value.reason == "ledger_disagrees"
    await record_final_fill(
        session, key, inquiry=inquiry_of([inquiry_row()]), now=NOW, ledger=ledger_of(4)
    )
    assert [INSERT in sql for sql, _ in session.executed] == [True]


# --- commit -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_complete_inquiry_that_agrees_with_the_ledger_is_recorded() -> None:
    report, log = await go(commit=True)
    (result,) = report.results
    assert (result.status, result.final_filled_qty) == ("recorded", 4)
    assert report.exit_code == 0 and report.mode == "commit"
    assert len(log.inserts) == 1 and log.commits == 1


@pytest.mark.asyncio
async def test_a_zero_final_fill_is_recorded_as_zero() -> None:
    report, log = await go(
        commit=True,
        inquiry=inquiry_of([inquiry_row(tot_ccld_qty="0")]),
        ledger=ledger_of(0),
    )
    assert (report.results[0].status, report.results[0].final_filled_qty) == (
        "recorded",
        0,
    )
    assert log.inserts[0][1]["final"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize(
    ("rows", "complete", "reason"),
    [
        ([inquiry_row()], False, "inquiry_incomplete"),
        ([], True, "order_not_found"),
        (
            [
                inquiry_row(tot_ccld_qty="4", rmn_qty="6"),
                inquiry_row(tot_ccld_qty="6", rmn_qty="4"),
            ],
            True,
            "order_ambiguous",
        ),
        ([inquiry_row(ord_dt="20261201")], True, "order_mismatch"),
        ([inquiry_row(tot_ccld_qty="")], True, "quantity_unreadable"),
    ],
)
async def test_an_inquiry_that_does_not_prove_the_order_records_nothing(
    commit: bool, rows: list[dict[str, Any]], complete: bool, reason: str
) -> None:
    report, log = await go(commit=commit, inquiry=inquiry_of(rows, complete=complete))
    (result,) = report.results
    assert (result.status, result.reason) == ("unproven", reason)
    assert report.exit_code == 1
    assert log.inserts == [] and log.commits == 0


@pytest.mark.asyncio
async def test_a_failed_kis_read_is_an_incomplete_inquiry_not_a_zero_fill() -> None:
    class Down:
        async def inquire_daily_order_domestic(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("kis unreachable")

    report, log = await go(
        commit=True, inquiry=kis_inquiry_reader(InquiryOnlyClient(Down()))
    )
    (result,) = report.results
    assert (result.status, result.reason) == ("unproven", "inquiry_incomplete")
    assert report.exit_code == 1
    assert log.inserts == [] and log.commits == 0


@pytest.mark.asyncio
async def test_a_ledger_that_disagrees_records_nothing() -> None:
    report, log = await go(commit=True, ledger=ledger_of(3))
    assert (report.results[0].status, report.results[0].reason) == (
        "unproven",
        "ledger_disagrees",
    )
    assert report.exit_code == 1 and log.inserts == []


@pytest.mark.asyncio
async def test_an_unreadable_ledger_records_nothing() -> None:
    async def broken(session: Any, key: OrderKey) -> int:
        raise RuntimeError("db down")

    report, log = await go(commit=True, ledger=broken)
    assert report.results[0].reason == "ledger_unreadable"
    assert report.exit_code == 1 and log.inserts == []


@pytest.mark.asyncio
async def test_an_order_the_broker_still_shows_open_is_not_yet_and_not_a_failure() -> (
    None
):
    report, log = await go(commit=True, inquiry=inquiry_of([inquiry_row(rmn_qty="6")]))
    assert (report.results[0].status, report.results[0].reason) == (
        "not_yet",
        "order_still_open",
    )
    assert report.exit_code == 0 and log.inserts == []


@pytest.mark.asyncio
async def test_one_unproven_order_does_not_hold_back_a_proven_one() -> None:
    first = live_intent(child("lps:a", broker_order_id="0000777"))
    second = live_intent(child("lps:b", child_id=2, broker_order_id="0000888"))

    async def read(key: OrderKey) -> tuple[Sequence[dict[str, Any]], bool]:
        if key.root_key == "lps:a":
            return [inquiry_row()], True
        return (), False

    report, log = await go(commit=True, intents=[first, second], inquiry=read)

    assert [(r.root_key, r.status) for r in report.results] == [
        ("lps:a", "recorded"),
        ("lps:b", "unproven"),
    ]
    assert report.exit_code == 1
    assert len(log.inserts) == 1 and log.commits == 1


@pytest.mark.asyncio
async def test_a_skipped_root_makes_the_run_non_zero_and_is_never_asked() -> None:
    uncertain = live_intent(child(state=ChildState.UNCERTAIN, broker_order_id=None))
    inquiry = inquiry_of([inquiry_row()])
    report, log = await go(commit=True, intents=[uncertain], inquiry=inquiry)
    assert (report.results[0].status, report.results[0].reason) == (
        "skipped",
        "no_order_number",
    )
    assert report.exit_code == 1
    assert inquiry.calls == [] and log.inserts == []


@pytest.mark.asyncio
async def test_nothing_to_do_is_a_clean_run_that_never_opens_a_broker_client() -> None:
    report = await run(
        commit=True,
        session_factory=factory(Log()),
        inquiry=None,
        now=NOW,
        account_ref=lambda: REF,
        load=loader([live_intent()], settled={"lps:a"}),
    )
    assert report.results == () and report.exit_code == 0


@pytest.mark.asyncio
async def test_a_journal_that_cannot_be_read_fails_the_run_and_asks_nothing() -> None:
    async def broken(session: Any, *, since: datetime) -> JournalState:
        raise RuntimeError("db down")

    log = Log()
    inquiry = inquiry_of([inquiry_row()])
    report = await run(
        commit=True,
        session_factory=factory(log),
        inquiry=inquiry,
        now=NOW,
        account_ref=lambda: REF,
        load=broken,
    )
    assert report.failure == "journal_read_failed:RuntimeError"
    assert report.exit_code == 1 and report.results == ()
    assert inquiry.calls == [] and log.inserts == []


# --- the account the order was issued for (r4790467201) ---------------------------


def test_an_intent_of_another_account_is_skipped_never_asked() -> None:
    other = live_intent(plan_account_ref=OTHER_REF)
    candidates, skipped = select_orders([other], settled=set(), evidenced=set())
    assert candidates == []
    assert [(s.root_key, s.reason) for s in skipped] == [("lps:a", "account_mismatch")]
    # An intent that records no account cannot be bound to this one either.
    none = live_intent(plan_account_ref=None)
    assert select_orders([none], settled=set(), evidenced=set())[1][0].reason == (
        "account_mismatch"
    )


def test_a_configured_account_that_cannot_be_resolved_asks_for_nothing() -> None:
    candidates, skipped = select_orders(
        [live_intent()], settled=set(), evidenced=set(), account_ref=None
    )
    assert candidates == []
    assert skipped[0].reason == "account_unassigned"


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [True, False])
async def test_an_order_of_another_account_is_never_recorded(commit: bool) -> None:
    inquiry = inquiry_of([inquiry_row()])
    report, log = await go(
        commit=commit,
        intents=[live_intent(plan_account_ref=OTHER_REF)],
        inquiry=inquiry,
    )
    (result,) = report.results
    assert (result.status, result.reason) == ("skipped", "account_mismatch")
    assert report.exit_code == 1
    assert inquiry.calls == [] and log.inserts == [] and log.commits == 0


@pytest.mark.asyncio
async def test_a_client_configured_for_another_account_records_nothing() -> None:
    """The inquiry itself is bound to the intent's account: a client that now points
    at another account raises, which is an incomplete inquiry, not a fact."""

    class Rebound:
        """KISClient: it checks a bound reference against its configured account and
        reads an unbound inquiry from whatever account it is configured for now."""

        configured = OTHER_REF

        async def inquire_daily_order_domestic(self, *args: Any, **kwargs: Any) -> Any:
            bound = kwargs.get("p2_account_ref")
            if bound is not None and bound != self.configured:
                raise PermissionError("P2 daily order account binding changed")
            return [inquiry_row()]  # the other account's order of the same number

    report, log = await go(
        commit=True, inquiry=kis_inquiry_reader(InquiryOnlyClient(Rebound()))
    )
    (result,) = report.results
    assert (result.status, result.reason) == ("unproven", "inquiry_incomplete")
    assert report.exit_code == 1
    assert log.inserts == [] and log.commits == 0


# --- the broker surface -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_inquiry_view_exposes_the_daily_order_inquiry_and_nothing_else() -> (
    None
):
    seen: list[tuple[Any, dict[str, Any]]] = []

    class Client:
        async def inquire_daily_order_domestic(self, *args: Any, **kwargs: Any) -> Any:
            seen.append((args, kwargs))
            return [inquiry_row()]

        async def place_order(self) -> None:  # pragma: no cover
            raise AssertionError("an order was placed")

        async def cancel_korea_order(self) -> None:  # pragma: no cover
            raise AssertionError("an order was cancelled")

        async def modify_korea_order(self) -> None:  # pragma: no cover
            raise AssertionError("an order was modified")

    view = InquiryOnlyClient(Client())
    for name in ("place_order", "cancel_korea_order", "modify_korea_order", "x"):
        with pytest.raises(AttributeError):
            getattr(view, name)

    key = select_orders([live_intent()], settled=set(), evidenced=set())[0][0].key
    rows, complete = await kis_inquiry_reader(view)(key)
    assert complete is True and rows == [inquiry_row()]
    ((args, kwargs),) = seen
    assert args == ("20261202", "20261202")
    assert kwargs == {
        "stock_code": SYMBOL,
        "order_number": "0000777",
        "is_mock": False,
        "require_complete": True,
        "p2_account_ref": REF,
    }


def test_the_script_can_reach_no_order_surface() -> None:
    source = Path(cli.__file__).read_text()
    tree = ast.parse(source)
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    forbidden = {
        "place_order",
        "place_korea_order",
        "order_korea_stock",
        "modify_korea_order",
        "cancel_korea_order",
        "cancel_order",
        "submit",
        "amend",
        "handle",
    }
    assert called.isdisjoint(forbidden)
    modules = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    assert not any(
        part in module
        for module in modules
        for part in (
            "order_execution",
            "orders_",
            "kis_live_forwarder",
            "gateway.gateway",
            "domestic_orders",
            "live_authority",
        )
    ), modules
    # No gate is read: this tool is not an E1 sender.
    assert "EXECUTION_INTENT_GATEWAY" not in source
    assert "KIS_LIVE_ENABLED" not in source


# --- the command line -------------------------------------------------------------


def _stub_run(monkeypatch: pytest.MonkeyPatch, report: Report) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake(**kwargs: Any) -> Report:
        calls.append(kwargs)
        return report

    monkeypatch.setattr(cli, "run", fake)
    return calls


def _report(mode: str, *results: Any) -> Report:
    return Report(mode, NOW, 1, tuple(results))


def test_the_default_is_a_dry_run_and_commit_is_explicit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_run(monkeypatch, _report("dry-run"))
    assert cli.main([]) == 0
    assert cli.main(["--dry-run"]) == 0
    assert cli.main(["--commit", "--lookback-days", "3"]) == 0
    assert [(c["commit"], c["lookback_days"]) for c in calls] == [
        (False, 7),
        (False, 7),
        (True, 3),
    ]
    out = capsys.readouterr().out
    assert '"mode": "dry-run"' in out


@pytest.mark.parametrize(
    "argv",
    [["--commit", "--dry-run"], ["--lookback-days", "0"], ["--lookback-days", "31"]],
)
def test_bad_arguments_exit_2_and_run_nothing(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    calls = _stub_run(monkeypatch, _report("dry-run"))
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)
    assert exited.value.code == 2 and calls == []


def test_the_exit_code_and_the_printed_report_follow_the_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = cli.OrderResult(
        "lps:a", "i", SYMBOL, "buy", "2026-12-02", 10, "unproven", "inquiry_incomplete"
    )
    _stub_run(monkeypatch, _report("commit", bad))
    assert cli.main(["--commit"]) == 1
    out = capsys.readouterr().out
    body = json.loads(out[: out.rindex("}") + 1])
    assert body["counts"] == {"unproven": 1}
    assert "order_no" not in out and "0000777" not in out

    ok = replace(bad, status="recorded", reason=None, final_filled_qty=4)
    _stub_run(monkeypatch, _report("commit", ok))
    assert cli.main(["--commit"]) == 0


# --- hk 8353: recovery of an order outside the window (#2967 r4790467214) ----------


def window_loader(
    intents: Sequence[Any],
    *,
    outside: Sequence[tuple[str, str]] = (),
    asked: list[Any] | None = None,
) -> Any:
    async def load(
        session: Any, *, since: datetime, root_keys: Any = None
    ) -> JournalState:
        if asked is not None:
            asked.append(None if root_keys is None else set(root_keys))
        return JournalState(intents, set(), set(), tuple(outside))

    return load


@pytest.mark.asyncio
async def test_r4790467214_an_unsettled_order_outside_the_window_is_listed_not_forgotten() -> (
    None
):
    log = Log()
    inquiry = inquiry_of([inquiry_row()])
    report = await run(
        commit=True,
        session_factory=factory(log),
        inquiry=inquiry,
        now=NOW,
        ledger=ledger_of(4),
        account_ref=lambda: REF,
        load=window_loader([], outside=[("lps:old", "intent-old")]),
    )
    (result,) = report.results
    assert (result.root_key, result.status, result.reason) == (
        "lps:old",
        "skipped",
        "outside_lookback_window",
    )
    assert report.exit_code == 1
    assert inquiry.calls == [] and log.inserts == []


@pytest.mark.asyncio
async def test_r4790467214_a_root_key_asks_for_exactly_that_order_whatever_its_age() -> (
    None
):
    log = Log()
    asked: list[Any] = []
    old = live_intent(child("lps:old", broker_order_id="0000777"))
    other = live_intent(child("lps:other", child_id=2, broker_order_id="0000888"))
    inquiry = inquiry_of([inquiry_row()])
    report = await run(
        commit=True,
        session_factory=factory(log),
        inquiry=inquiry,
        now=NOW,
        ledger=ledger_of(4),
        account_ref=lambda: REF,
        root_keys=["lps:old"],
        load=window_loader([old, other], asked=asked),
    )
    assert asked == [{"lps:old"}]
    assert [(r.root_key, r.status) for r in report.results] == [("lps:old", "recorded")]
    assert [k.root_key for k in inquiry.calls] == ["lps:old"]
    assert len(log.inserts) == 1 and report.exit_code == 0


@pytest.mark.asyncio
async def test_r4790467214_a_named_root_gets_the_same_proof_as_any_other() -> None:
    log = Log()
    inquiry = inquiry_of([inquiry_row()], complete=False)
    report = await run(
        commit=True,
        session_factory=factory(log),
        inquiry=inquiry,
        now=NOW,
        ledger=ledger_of(4),
        account_ref=lambda: REF,
        root_keys=["lps:a"],
        load=window_loader([live_intent()]),
    )
    (result,) = report.results
    assert (result.status, result.reason) == ("unproven", "inquiry_incomplete")
    assert log.inserts == [] and report.exit_code == 1


@pytest.mark.asyncio
async def test_r4790467214_a_root_that_is_not_a_live_order_of_the_journal_is_said_so() -> (
    None
):
    log = Log()
    report = await run(
        commit=True,
        session_factory=factory(log),
        inquiry=inquiry_of([inquiry_row()]),
        now=NOW,
        ledger=ledger_of(4),
        account_ref=lambda: REF,
        root_keys=["lps:nope"],
        load=window_loader([]),
    )
    (result,) = report.results
    assert (result.root_key, result.status, result.reason) == (
        "lps:nope",
        "skipped",
        "root_not_found",
    )
    assert report.exit_code == 1 and log.inserts == []


def test_r4790467214_select_orders_only_considers_the_named_roots() -> None:
    first = live_intent(child("lps:a"))
    second = live_intent(child("lps:b", child_id=2, broker_order_id="0000888"))
    candidates, skipped = _select_orders(
        [first, second],
        settled=set(),
        evidenced=set(),
        account_ref=REF,
        only_roots={"lps:b"},
    )
    assert [c.key.root_key for c in candidates] == ["lps:b"] and skipped == []


def test_r4790467214_the_command_line_names_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_run(monkeypatch, _report("dry-run"))
    assert cli.main(["--root-key", "lps:a", "--root-key", "lps:b"]) == 0
    assert cli.main([]) == 0
    assert [c["root_keys"] for c in calls] == [["lps:a", "lps:b"], []]
