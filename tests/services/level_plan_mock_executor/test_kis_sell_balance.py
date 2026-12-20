"""KIS mock sell legs: the pre-send balance, the proof on it and the cleanup (hk 9179).

Synthetic data only: a fake KRX book, mock ledger, balance and journal.
"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.services.level_plan_mock_executor import kis_adapter as kis_module
from app.services.level_plan_mock_executor.constants import GATE_ENV, VENUE_KIS_MOCK
from app.services.level_plan_mock_executor.kis_adapter import (
    BALANCE_PROOF_BASIS,
    PRE_SEND_AT_KEY,
    PRE_SEND_COMPLETE_KEY,
    PRE_SEND_HOLD_KEY,
    PRIOR_DAY_INFERENCE_BASIS,
    SIGNAL_ONLY,
    BalanceView,
    KisMockFinalFillUnproven,
    SymbolOrder,
    read_mock_order,
)
from app.services.level_plan_mock_executor.runner import RunAborted
from scripts import kis_mock_sell_leg_resolve as lever
from tests.services.level_plan_mock_executor.helpers import FakeRecorder
from tests.services.level_plan_mock_executor.test_kis_adapter import (
    _SELL,
    ENTRY_NO,
    MONDAY,
    NOW,
    TARGET_NO,
    THURSDAY,
    KisVenue,
    _balance_adapter,
    _journal_row,
    _line,
    _sell_adapter,
    _sell_ledger,
    _sell_venue,
)
from tests.services.level_plan_mock_executor.test_kis_runner import (
    executor,
    kr_batch,
    kr_plan,
    rows,
)

KST = ZoneInfo("Asia/Seoul")
D = Decimal
SYMBOL = "005930"
TODAY = NOW.astimezone(KST).date()  # Friday, session open
PREVIOUS = THURSDAY.astimezone(KST).date()

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _executor_gate(monkeypatch):
    monkeypatch.setenv(GATE_ENV, "true")


# ----- the send ---------------------------------------------------------------


def _balance(held="3", *, complete=True):
    async def read():
        lines = {SYMBOL: _line(held_qty=D(held))} if D(held) else {}
        return BalanceView(complete, lines)

    return read


def _sender(venue, recorder, balance):
    """One executor whose entry fills at once and whose target is then sent."""
    manager = executor(venue, recorder, kr_batch(kr_plan()))
    manager.adapter._read_balance = balance
    return manager


def _sells(venue):
    return [send for send in venue.sent if send["side"] == "sell"]


def _target(recorder):
    (row,) = [row for row in rows(recorder) if row.meta["leg"] == "target"]
    return row


@pytest.mark.asyncio
async def test_a_sell_journals_the_holding_before_the_broker_call():
    venue, recorder = KisVenue(), FakeRecorder()
    events: list[str] = []
    at_post: dict[str, object] = {}
    real_place = venue.place

    async def place(**kwargs):
        if kwargs["side"] == "sell":
            events.append("post")
            at_post.update(recorder.rows[kwargs["client_order_id"]].meta)
        return await real_place(**kwargs)

    venue.place = place
    read = _balance("3")

    async def balance():
        events.append("balance")
        return await read()

    await _sender(venue, recorder, balance).run()

    assert events == ["balance", "post"]
    assert at_post[PRE_SEND_HOLD_KEY] == "3"
    assert at_post[PRE_SEND_COMPLETE_KEY] == "true"
    assert datetime.fromisoformat(at_post[PRE_SEND_AT_KEY]) == NOW
    assert _target(recorder).meta[PRE_SEND_HOLD_KEY] == "3"
    # the entry buy is not gated on a balance and records none
    (entry,) = [r for r in rows(recorder) if r.meta["leg"] == "entry"]
    assert PRE_SEND_HOLD_KEY not in entry.meta


@pytest.mark.asyncio
async def test_a_symbol_without_a_balance_line_is_recorded_as_zero_holding():
    venue, recorder = KisVenue(), FakeRecorder()
    await _sender(venue, recorder, _balance("0")).run()
    assert _target(recorder).meta[PRE_SEND_HOLD_KEY] == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("incomplete", "pre_send_balance_incomplete"),
        ("error", "preflight_unreadable:ConnectionError"),
    ],
)
async def test_a_sell_is_not_sent_without_a_complete_balance(failure, reason):
    venue, recorder = KisVenue(), FakeRecorder()

    async def broken():
        if failure == "error":
            raise ConnectionError("balance down")
        return BalanceView(False, {})

    report = await _sender(venue, recorder, broken).run()

    assert _sells(venue) == []
    target = _target(recorder)
    assert target.status == "planned"  # never claimed: free to be sent later
    assert PRE_SEND_HOLD_KEY not in target.meta
    assert report["preflight_refusals"] == {reason: 1}

    await _sender(venue, recorder, _balance("3")).run()
    assert len(_sells(venue)) == 1
    assert _target(recorder).meta[PRE_SEND_HOLD_KEY] == "3"


@pytest.mark.asyncio
async def test_a_throttled_balance_read_aborts_the_run():
    venue, recorder = KisVenue(), FakeRecorder()

    async def throttled():
        request = httpx.Request("GET", "https://kis.invalid")
        raise httpx.HTTPStatusError(
            "throttled", request=request, response=httpx.Response(429)
        )

    with pytest.raises(RunAborted):
        await _sender(venue, recorder, throttled).run()
    assert _sells(venue) == []
    assert _target(recorder).status == "planned"


@pytest.mark.asyncio
async def test_the_production_adapter_has_the_balance_reader_a_sell_needs(
    monkeypatch,
):
    monkeypatch.setattr(kis_module, "require_kis_mock_enabled", lambda: None)
    monkeypatch.setattr(kis_module, "mock_account_ref", lambda: "acct-test")
    adapter = await kis_module.build_kis_mock_adapter(confirm=True, read_only=False)
    assert adapter._read_balance is not None


# ----- the proof on the recorded holding ---------------------------------------


def _recorded(hold, *, day=THURSDAY, status="accepted", **extra):
    row = _journal_row("cid", "sell", status, order_no=TARGET_NO, sent=day)
    row.meta.update(
        {
            PRE_SEND_HOLD_KEY: hold,
            PRE_SEND_COMPLETE_KEY: "true",
            PRE_SEND_AT_KEY: day.isoformat(),
            **extra,
        }
    )
    return row


def _today_venue():
    venue = _sell_venue()
    venue.orders["cid"]["trade_day"] = TODAY
    return venue


def _today_ledger():
    return [
        SymbolOrder(ENTRY_NO, "buy", "accepted", TODAY),
        SymbolOrder(TARGET_NO, "sell", "accepted", TODAY),
    ]


def _lines(held, **columns):
    return {} if held is None else {SYMBOL: _line(held_qty=D(held), **columns)}


def _adapter(
    *, today=True, record=None, held="7", orders=None, complete=True, **columns
):
    day = NOW if today else THURSDAY
    venue = _today_venue() if today else _sell_venue()
    record = _recorded("10", day=day) if record is None else record
    column = "today_sell_qty" if today else "prior_sell_qty"
    columns = {column: D("3")} if not columns else columns
    entry = _journal_row(
        "buy0", "buy", "filled", order_no=ENTRY_NO, filled="3", sent=day
    )
    return _sell_adapter(
        venue,
        journal=[entry, record],
        lines=_lines(held, **columns),
        orders=(_today_ledger() if today else _sell_ledger())
        if orders is None
        else orders,
        complete=complete,
    )


async def _filled(adapter):
    """Filled quantity the evidence proves, or ``None`` when it proves nothing."""
    try:
        evidence = await adapter.evidence(**_SELL)
    except KisMockFinalFillUnproven:
        return None
    if evidence.basis != BALANCE_PROOF_BASIS:
        assert not evidence.terminal and not evidence.filled_qty
        return None
    return evidence.filled_qty


@pytest.mark.asyncio
async def test_a_sell_fill_is_proven_next_to_shares_the_executor_never_owned():
    # 7 of the recorded 10 are still held: the position rule alone (proven 3,
    # held 7) could never prove this; the drop and the sold column agree on 3.
    evidence = await _adapter().evidence(**_SELL)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        "FILLED",
        True,
        D("3"),
    )
    assert evidence.price == D("75000")  # conservative: the order limit
    assert evidence.basis == BALANCE_PROOF_BASIS


@pytest.mark.asyncio
async def test_a_partial_sell_today_stays_working():
    adapter = _adapter(held="9", today_sell_qty=D("1"))
    evidence = await adapter.evidence(**_SELL)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        "PARTIALLY_FILLED",
        False,
        D("1"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "sold", "status", "filled"),
    [
        ("8", "2", "EXPIRED", "2"),
        ("10", "0", "EXPIRED", "0"),
        ("7", "3", "FILLED", "3"),
    ],
)
async def test_a_previous_session_sell_uses_the_previous_day_sold_column(
    held, sold, status, filled
):
    adapter = _adapter(today=False, held=held, prior_sell_qty=D(sold))
    evidence = await adapter.evidence(**_SELL)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        status,
        True,
        D(filled),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("today", [True, False])
async def test_a_zero_holding_needs_the_recorded_holding_to_be_the_order(today):
    day = NOW if today else THURSDAY
    exact = _adapter(today=today, record=_recorded("3", day=day), held=None)
    assert await _filled(exact) == D("3")
    larger = _adapter(today=today, record=_recorded("5", day=day), held=None)
    assert await _filled(larger) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "columns",
    [
        {"today_sell_qty": D("2")},  # disagrees with the drop
        {"today_sell_qty": None},  # column missing
        {"prior_sell_qty": D("3")},  # only the other day's column
    ],
)
async def test_the_drop_must_match_the_sold_column(columns):
    assert await _filled(_adapter(**columns)) is None


@pytest.mark.asyncio
async def test_a_drop_above_the_order_quantity_is_not_a_fill():
    assert await _filled(_adapter(held="6", today_sell_qty=D("4"))) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_order",
    [
        SymbolOrder("0000000009", "sell", "accepted", TODAY),
        SymbolOrder("", "sell", SIGNAL_ONLY, TODAY, "someone-else"),
        SymbolOrder("0000000009", "buy", "accepted", TODAY + timedelta(days=3)),
    ],
    ids=["second_sell_today", "sell_in_flight", "later_day_order"],
)
async def test_another_order_makes_the_recorded_proof_unproven(extra_order):
    adapter = _adapter(orders=[*_today_ledger(), extra_order])
    assert await _filled(adapter) is None


@pytest.mark.asyncio
async def test_a_rejected_second_sell_does_not_count():
    rejected = SymbolOrder("0000000009", "sell", "rejected", TODAY)
    adapter = _adapter(orders=[*_today_ledger(), rejected])
    assert await _filled(adapter) == D("3")


@pytest.mark.asyncio
async def test_an_incomplete_balance_proves_nothing():
    assert await _filled(_adapter(complete=False)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        {PRE_SEND_COMPLETE_KEY: "false"},
        {PRE_SEND_HOLD_KEY: "x"},
        {PRE_SEND_AT_KEY: THURSDAY.isoformat()},  # recorded on another day
    ],
    ids=["incomplete", "bad_quantity", "other_day"],
)
async def test_an_unusable_record_never_falls_back_to_the_position_rule(broken):
    # A zero holding with 3 proven shares is enough for the position rule.
    record = _recorded("3", day=NOW, **broken)
    adapter = _adapter(record=record, held=None)
    assert await _filled(adapter) is None


@pytest.mark.asyncio
async def test_a_leg_without_a_record_keeps_the_position_rule():
    # the control of the test above: the same fixtures, no record, proven 3
    record = _journal_row("cid", "sell", "accepted", order_no=TARGET_NO, sent=NOW)
    assert await _filled(_adapter(record=record, held=None)) == D("3")


@pytest.mark.asyncio
async def test_today_is_judged_only_after_the_session_opens():
    adapter = _adapter()
    adapter._clock = lambda: datetime(2026, 12, 3, 23, 0, tzinfo=UTC)  # 08:00 KST
    assert await _filled(adapter) is None


# ----- the cleanup lever -------------------------------------------------------


def _row(cid, side, status, *, leg=None, qty="3", price=None, **options):
    row = _journal_row(
        cid,
        side,
        status,
        leg=leg,
        order_no=options.pop("order_no", TARGET_NO if side == "sell" else ENTRY_NO),
        filled=options.pop("filled", "3" if side == "buy" else "0"),
        sent=options.pop("sent", THURSDAY),
    )
    row.venue, row.account_ref = VENUE_KIS_MOCK, "acct-test"
    row.qty = D(qty)
    row.meta["limit_price"] = price or ("75000" if side == "sell" else "70000")
    row.meta.update(options)
    return row


def _with_baseline(adapter, baseline):
    """``adapter`` with the order ledger's holding before the POST."""
    read_order = adapter._read_order

    async def read(client_order_id):
        row = await read_order(client_order_id)
        if row is None:
            return None
        return replace(row, baseline_qty=None if baseline is None else D(baseline))

    adapter._read_order = read
    return adapter


def _stuck(
    *,
    held,
    orders=None,
    complete=True,
    rows_=None,
    venue=None,
    baseline="3",
    **columns,
):
    """A stuck Thursday target after a proven 3-share entry.

    ``baseline`` is the order ledger's holding before the POST.
    """
    venue = venue or _sell_venue()
    adapter = _balance_adapter(
        venue,
        lines=_lines(held, **columns),
        complete=complete,
        orders=_sell_ledger() if orders is None else orders,
    )
    _with_baseline(adapter, baseline)
    recorder = FakeRecorder()
    for row in rows_ or [
        _row("buy0", "buy", "filled"),
        _row("cid", "sell", "uncertain"),
    ]:
        recorder.rows[row.client_order_id] = row
    return venue, adapter, recorder


def _only(report):
    (leg,) = report["legs"]
    return leg


@pytest.mark.asyncio
async def test_the_preview_prints_the_evidence_and_writes_nothing():
    venue, adapter, recorder = _stuck(held=None)
    report = await lever.resolve(adapter, recorder, commit=False)

    leg = _only(report)
    assert report["mode"] == "preview"
    assert (leg["outcome"], leg["filled_qty"], leg["price"]) == ("FILLED", "3", "75000")
    assert leg["evidence_basis"] == BALANCE_PROOF_BASIS
    assert leg["facts"]["held_now"] == "0"
    assert leg["facts"]["proven_position_without_this_leg"] == "3"
    assert recorder.writes == 0 and recorder.lock_depth == 0
    assert recorder.rows["cid"].status == "uncertain"
    assert venue.sent == [] and venue.cancels == []


@pytest.mark.asyncio
async def test_commit_journals_a_full_fill_through_the_recorder():
    venue, adapter, recorder = _stuck(held=None)
    report = await lever.resolve(adapter, recorder, commit=True)

    assert _only(report)["written"] is True
    row = recorder.rows["cid"]
    assert (row.status, row.broker_order_id, row.exit_price) == (
        "filled",
        TARGET_NO,
        D("75000"),
    )
    assert row.meta["filled_qty"] == "3"
    assert row.meta["evidence_basis"] == BALANCE_PROOF_BASIS
    assert row.meta["terminal"] is True
    assert recorder.writes == 1
    assert venue.sent == [] and venue.cancels == []
    again = await lever.resolve(adapter, recorder, commit=True)
    assert again["legs"] == [] and recorder.writes == 1


@pytest.mark.asyncio
async def test_recovery_preserves_the_first_journal_observation_of_a_stop_fill():
    _, adapter, recorder = _stuck(held=None)
    row = recorder.rows["cid"]
    earlier = "2026-12-03T01:15:00+00:00"
    row.meta.update(leg="stop", filled_qty="1", fill_observed_at=earlier)
    report = await lever.resolve(adapter, recorder, commit=True)
    assert _only(report)["written"] is True
    assert row.meta["first_stop_fill_observed_at"] == earlier
    assert row.meta["fill_observed_at"] != earlier


@pytest.mark.asyncio
async def test_an_unchanged_holding_after_the_order_day_expires_unfilled():
    _, adapter, recorder = _stuck(held="3", prior_sell_qty=D("0"))
    report = await lever.resolve(adapter, recorder, commit=True)

    leg = _only(report)
    assert (leg["outcome"], leg["filled_qty"]) == ("EXPIRED", "0")
    row = recorder.rows["cid"]
    assert row.status == "canceled"
    assert row.meta["evidence_basis"] == PRIOR_DAY_INFERENCE_BASIS


@pytest.mark.asyncio
async def test_an_older_order_rests_on_the_holding_before_the_send():
    venue = _sell_venue()
    venue.now = MONDAY  # Thursday is two sessions back
    _, adapter, recorder = _stuck(held="3", venue=venue)
    leg = _only(await lever.resolve(adapter, recorder, commit=False))
    assert (leg["outcome"], leg["filled_qty"]) == ("EXPIRED", "0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "baseline", "reason"),
    [
        # 3 shares the executor never saw: the sell took 6 to 3, not 3 to 3.
        ("3", "6", "holding_differs_from_pre_send"),
        ("3", None, "no_holding_before_the_send"),
        # 6 were held and none are now: 3 left some other way.
        (None, "6", "zero_holding_does_not_match_the_order"),
    ],
)
async def test_unseen_shares_never_make_a_filled_sell_look_unfilled(
    held, baseline, reason
):
    venue = _sell_venue()
    venue.now = MONDAY
    _, adapter, recorder = _stuck(held=held, venue=venue, baseline=baseline)
    leg = _only(await lever.resolve(adapter, recorder, commit=True))

    assert leg["refusal"] == reason
    assert recorder.writes == 0
    assert recorder.rows["cid"].status == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"), [(Decimal("6.00000000"), Decimal("6")), (None, None)]
)
async def test_the_ledger_row_carries_the_holding_read_before_the_post(
    monkeypatch, stored, expected
):
    from app.core import db

    row = SimpleNamespace(
        order_no=TARGET_NO,
        status="accepted",
        lifecycle_state="accepted",
        side="sell",
        quantity=3,
        price=75000,
        trade_date=THURSDAY,
        last_reconcile_detail=None,
        holdings_baseline_qty=stored,
    )

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, _statement):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: row))

    monkeypatch.setattr(db, "AsyncSessionLocal", _Session)
    assert (await read_mock_order("cid")).baseline_qty == expected


@pytest.mark.asyncio
async def test_a_read_that_aborts_on_a_later_leg_writes_nothing():
    other = _row("cid2", "sell", "sending", order_no="0000000009")
    other.symbol = "000660"
    _, adapter, recorder = _stuck(
        held=None,
        rows_=[_row("buy0", "buy", "filled"), _row("cid", "sell", "uncertain"), other],
    )
    read_order = adapter._read_order

    async def throttled(client_order_id):
        if client_order_id == "cid2":
            raise RunAborted("429")
        return await read_order(client_order_id)

    adapter._read_order = throttled
    with pytest.raises(RunAborted):
        await lever.resolve(adapter, recorder, commit=True)
    assert recorder.writes == 0


@pytest.mark.asyncio
async def test_a_failed_write_is_reported_with_the_rest_of_the_report():
    _, adapter, recorder = _stuck(held=None)

    async def refused_update(*_args, **_kwargs):
        raise ValueError("terminal row")

    recorder.update = refused_update
    report = await lever.resolve(adapter, recorder, commit=True)

    leg = _only(report)
    assert (leg["written"], leg["write_error"]) == (False, "ValueError")
    assert report["write_errors"] == 1


@pytest.mark.asyncio
async def test_a_recorded_holding_proves_the_fill_the_journal_alone_cannot():
    rows_ = [
        _row("buy0", "buy", "filled", qty="5", filled="5"),
        _row(
            "cid",
            "sell",
            "uncertain",
            **{
                PRE_SEND_HOLD_KEY: "3",
                PRE_SEND_COMPLETE_KEY: "true",
                PRE_SEND_AT_KEY: THURSDAY.isoformat(),
            },
        ),
    ]
    _, adapter, recorder = _stuck(held=None, rows_=rows_)
    leg = _only(await lever.resolve(adapter, recorder, commit=False))
    assert (leg["outcome"], leg["filled_qty"]) == ("FILLED", "3")


def _second_sell():
    return [*_sell_ledger(), SymbolOrder("0000000009", "sell", "accepted", PREVIOUS)]


def _foreign_buy():
    return [*_sell_ledger(), SymbolOrder("0000000009", "buy", "accepted", PREVIOUS)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"held": None, "complete": False}, "balance_unreadable_or_incomplete"),
        ({"held": None, "orders": _second_sell()}, "other_sell_orders"),
        ({"held": "1"}, "holding_does_not_decide"),  # a partial fill
        ({"held": "8"}, "holding_does_not_decide"),  # shares of other strategies
        (
            {"held": "3", "orders": _foreign_buy(), "prior_sell_qty": D("0")},
            "orders_outside_this_executor",
        ),
        ({"held": "3", "prior_sell_qty": D("1")}, "sold_column_does_not_show_zero"),
        ({"held": "3", "prior_sell_qty": None}, "sold_column_does_not_show_zero"),
    ],
)
async def test_an_ambiguous_leg_is_refused_and_not_written(options, reason):
    _, adapter, recorder = _stuck(**options)
    report = await lever.resolve(adapter, recorder, commit=True)

    assert _only(report)["refusal"] == reason
    assert report["refused"] == 1 and report["resolvable"] == 0
    assert recorder.writes == 0
    assert recorder.rows["cid"].status == "uncertain"


@pytest.mark.asyncio
async def test_a_zero_holding_larger_than_the_order_is_refused():
    rows_ = [
        _row("buy0", "buy", "filled", qty="5", filled="5"),
        _row("cid", "sell", "uncertain"),
    ]
    _, adapter, recorder = _stuck(held=None, rows_=rows_)
    leg = _only(await lever.resolve(adapter, recorder, commit=False))
    assert leg["refusal"] == "zero_holding_does_not_match_the_order"


@pytest.mark.asyncio
async def test_two_unresolved_sells_of_one_symbol_refuse_each_other():
    other = _row("cid2", "sell", "sending", order_no="0000000009")
    _, adapter, recorder = _stuck(
        held=None,
        rows_=[_row("buy0", "buy", "filled"), _row("cid", "sell", "uncertain"), other],
    )
    report = await lever.resolve(adapter, recorder, commit=True)
    assert {leg["client_order_id"]: leg["refusal"] for leg in report["legs"]} == {
        "cid": "other_leg_unsettled",
        "cid2": "no_ledger_order",
    }
    assert recorder.writes == 0


@pytest.mark.asyncio
async def test_todays_order_and_an_unopened_session_are_left_alone():
    venue = _today_venue()
    _, adapter, recorder = _stuck(held=None, venue=venue, orders=_today_ledger())
    leg = _only(await lever.resolve(adapter, recorder, commit=True))
    assert leg["refusal"] == "order_day_not_closed"

    venue = _sell_venue()
    venue.now = datetime(2026, 12, 3, 23, 0, tzinfo=UTC)  # Friday 08:00 KST
    _, adapter, recorder = _stuck(held=None, venue=venue)
    leg = _only(await lever.resolve(adapter, recorder, commit=True))
    assert leg["refusal"] == "krx_session_not_opened"
    assert recorder.writes == 0


@pytest.mark.asyncio
async def test_named_legs_only_judge_unresolved_sells():
    _, adapter, recorder = _stuck(held=None)
    report = await lever.resolve(
        adapter, recorder, commit=True, legs=["buy0", "missing"]
    )
    assert [(leg["client_order_id"], leg["refusal"]) for leg in report["legs"]] == [
        ("buy0", "not_a_journaled_sell"),
        ("missing", "leg_not_found"),
    ]
    assert recorder.writes == 0


@pytest.mark.asyncio
async def test_the_report_is_printable_json():
    _, adapter, recorder = _stuck(held="8")
    report = await lever.resolve(adapter, recorder, commit=False)
    assert json.loads(json.dumps(report))["refused"] == 1


def test_the_lever_refuses_with_the_executor_gate_off(monkeypatch, capsys):
    monkeypatch.delenv(GATE_ENV, raising=False)

    async def forbidden(**_):
        raise AssertionError("no adapter before the gate")

    monkeypatch.setattr(lever, "build_kis_mock_adapter", forbidden)
    assert lever.main(["--commit"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


@pytest.mark.asyncio
async def test_the_lever_builds_an_adapter_that_cannot_order(monkeypatch):
    built: dict[str, object] = {}

    async def build(*, confirm, read_only):
        built.update(confirm=confirm, read_only=read_only)

        async def close():
            built["closed"] = True

        return SimpleNamespace(aclose=close)

    async def resolve(adapter, recorder, *, commit, legs):
        return {"mode": "preview", "refused": 0}

    monkeypatch.setattr(lever, "build_kis_mock_adapter", build)
    monkeypatch.setattr(lever, "resolve", resolve)
    monkeypatch.setattr(lever, "MockStrategyRecorder", FakeRecorder)
    await lever.run(commit=False)
    assert built == {"confirm": False, "read_only": True, "closed": True}


def test_the_lever_writes_through_the_recorder_alone():
    tree = ast.parse(Path(lever.__file__).read_text())
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    } | {
        name.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for name in node.names
    }
    assert {m for m in imported if m.startswith("app.")} == {
        "app.services.level_plan_mock_executor.constants",
        "app.services.level_plan_mock_executor.journal",
        "app.services.level_plan_mock_executor.kis_adapter",
        "app.services.mock_strategy.recorder",
    }
    assert not any(m.startswith("sqlalchemy") for m in imported)
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert called.isdisjoint({"place_limit", "cancel", "record", "claim"})


# ----- two readings before the send ------------------------------------------


def _record(hold):
    return {
        PRE_SEND_HOLD_KEY: hold,
        PRE_SEND_COMPLETE_KEY: "true",
        PRE_SEND_AT_KEY: THURSDAY.isoformat(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [None, "3"])  # would read filled, then unfilled
async def test_a_ledger_baseline_that_contradicts_the_record_proves_nothing(held):
    rows_ = [
        _row("buy0", "buy", "filled"),
        _row("cid", "sell", "uncertain", **_record("3")),
    ]
    _, adapter, recorder = _stuck(
        held=held, rows_=rows_, baseline="6", prior_sell_qty=D("0")
    )
    leg = _only(await lever.resolve(adapter, recorder, commit=True))

    assert leg["refusal"] == "holdings_before_send_disagree"
    assert recorder.writes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("baseline", "filled"), [("6", None), ("3", D("3")), (None, D("3"))]
)
async def test_the_runtime_proof_also_needs_the_two_readings_to_agree(baseline, filled):
    adapter = _adapter(record=_recorded("3", day=NOW), held=None)
    assert await _filled(_with_baseline(adapter, baseline)) == filled


# ----- a later buy -----------------------------------------------------------

_LATER_NO = "0000000007"


def _later_buy(filled, sent):
    """An entry of another plan version of the same symbol."""
    return _row(
        "buy1",
        "buy",
        "filled" if filled != "0" else "canceled",
        order_no=_LATER_NO,
        filled=filled,
        sent=sent,
        plan_version=2,
    )


def _after_later_buy(filled, *, held, sent=NOW, now=MONDAY, **columns):
    venue = _sell_venue()
    venue.now = now
    order = SymbolOrder(_LATER_NO, "buy", "accepted", sent.astimezone(KST).date())
    return _stuck(
        held=held,
        baseline=held,
        venue=venue,
        orders=[*_sell_ledger(), order],
        rows_=[
            _row("buy0", "buy", "filled"),
            _row("cid", "sell", "uncertain"),
            _later_buy(filled, sent),
        ],
        **columns,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [NOW, THURSDAY])  # a later day, the sell's day
async def test_another_episodes_buy_can_hide_an_older_sells_fill(sent):
    # 3 proven and 5 held before the sell for 3; it filled 2 and a buy of 2
    # refilled them, so the holding and the proven position both read 5.
    _, adapter, recorder = _after_later_buy("2", held="5", sent=sent)
    leg = _only(await lever.resolve(adapter, recorder, commit=True))

    assert leg["refusal"] == "a_later_buy_could_hide_the_fill"
    assert recorder.writes == 0


@pytest.mark.asyncio
async def test_a_later_buy_that_filled_nothing_hides_nothing():
    _, adapter, recorder = _after_later_buy("0", held="3")
    leg = _only(await lever.resolve(adapter, recorder, commit=False))
    assert (leg["outcome"], leg["filled_qty"]) == ("EXPIRED", "0")


@pytest.mark.asyncio
async def test_the_previous_session_sold_column_settles_it_despite_a_later_buy():
    _, adapter, recorder = _after_later_buy(
        "2", held="5", now=NOW, prior_sell_qty=D("0")
    )
    leg = _only(await lever.resolve(adapter, recorder, commit=False))
    assert (leg["outcome"], leg["filled_qty"]) == ("EXPIRED", "0")


# ----- a stop that was not sent ----------------------------------------------


def _stop_rows(recorder):
    return [row for row in rows(recorder) if row.meta["leg"] == "stop"]


async def _deferred_stop(venue, recorder):
    """A stop saved at 65,000 and not sent: the balance read was incomplete."""
    venue.auto_fill = False
    await _sender(venue, recorder, _balance("0")).run()
    venue.fill(rows(recorder)[0].client_order_id)
    venue.bid = D("65000")
    await _sender(venue, recorder, _balance(complete=False)).run()
    (stop,) = _stop_rows(recorder)
    assert (stop.status, stop.meta["limit_price"]) == ("planned", "65000")
    assert _sells(venue) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("bid", "price"), [("62000", "62000"), ("69900", "65000")])
async def test_a_deferred_stop_is_never_sent_above_the_current_bid(bid, price):
    venue, recorder = KisVenue(), FakeRecorder()
    await _deferred_stop(venue, recorder)
    venue.bid = D(bid)

    await _sender(venue, recorder, _balance("3")).run()

    (sent,) = _sells(venue)
    (stop,) = _stop_rows(recorder)
    assert sent["price"] == D(price)
    assert stop.meta["limit_price"] == price
    assert stop.meta[PRE_SEND_HOLD_KEY] == "3"


@pytest.mark.asyncio
async def test_a_deferred_stop_waits_for_a_fresh_quote():
    venue, recorder = KisVenue(), FakeRecorder()
    await _deferred_stop(venue, recorder)
    venue.book_at = NOW - timedelta(seconds=30)

    await _sender(venue, recorder, _balance("3")).run()

    assert _sells(venue) == []
    (stop,) = _stop_rows(recorder)
    assert stop.status == "planned"


def _slow_balance_sender(venue, recorder, *, bid):
    """A run whose balance read before the sell takes 10 s while the bid moves."""

    async def read():
        venue.now += timedelta(seconds=10)
        venue.bid = D(bid)
        return BalanceView(True, {SYMBOL: _line(held_qty=D("3"))})

    manager = _sender(venue, recorder, read)
    manager._clock = venue.clock  # one clock for the decision and the book
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])  # a first stop, a resumed one
async def test_a_stop_is_priced_from_a_quote_read_after_the_balance_read(deferred):
    venue, recorder = KisVenue(), FakeRecorder()
    if deferred:
        await _deferred_stop(venue, recorder)
    else:
        venue.auto_fill = False
        await _sender(venue, recorder, _balance("0")).run()
        venue.fill(rows(recorder)[0].client_order_id)
    venue.bid = D("64000")  # what the run decides on

    report = await _slow_balance_sender(venue, recorder, bid="61000").run()

    (sent,) = _sells(venue)
    (stop,) = _stop_rows(recorder)
    assert sent["price"] == D("61000")
    assert stop.meta["limit_price"] == "61000"
    assert report["preflight_refusals"] == {}


@pytest.mark.asyncio
async def test_a_stop_waits_when_the_quote_is_stale_after_the_balance_read():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    await _sender(venue, recorder, _balance("0")).run()
    venue.fill(rows(recorder)[0].client_order_id)
    venue.bid = D("64000")
    venue.book_at = venue.now - timedelta(seconds=1)  # the book stops updating

    report = await _slow_balance_sender(venue, recorder, bid="64000").run()

    assert _sells(venue) == []
    (stop,) = _stop_rows(recorder)
    assert stop.status == "planned"
    assert report["preflight_refusals"] == {"stop_waiting_for_fresh_quote": 1}


# ----- closing the lever -----------------------------------------------------


def _lever_with(monkeypatch, *, resolve_error=None):
    async def build(*, confirm, read_only):
        async def close():
            raise RuntimeError("socket")

        return SimpleNamespace(aclose=close)

    async def resolve(adapter, recorder, *, commit, legs):
        if resolve_error is not None:
            raise resolve_error
        return {"mode": "commit", "legs": [], "refused": 0, "write_errors": 0}

    monkeypatch.setattr(lever, "build_kis_mock_adapter", build)
    monkeypatch.setattr(lever, "resolve", resolve)
    monkeypatch.setattr(lever, "MockStrategyRecorder", FakeRecorder)


def test_a_failed_close_keeps_the_report_of_what_was_written(monkeypatch, capsys):
    _lever_with(monkeypatch)
    assert lever.main(["--commit"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["mode"], report["cleanup_error"]) == ("commit", "RuntimeError")


def test_a_failed_resolve_stays_the_reported_error(monkeypatch):
    _lever_with(monkeypatch, resolve_error=RunAborted("429"))
    with pytest.raises(RunAborted):
        lever.main(["--commit"])
