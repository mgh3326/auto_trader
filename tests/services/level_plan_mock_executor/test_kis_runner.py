"""KIS mock KR venue through the real executor (hk 8411).

The decision core stays unchanged; these tests drive it with the KR adapter over
a fake KRX book and a fake mock ledger, and assert the journal + send trace.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.services.level_plan_mock_executor import runner as runner_module
from app.services.level_plan_mock_executor.constants import GATE_ENV, VENUE_KIS_MOCK
from app.services.level_plan_mock_executor.core import order_style
from app.services.level_plan_mock_executor.journal import strategy_for
from app.services.level_plan_mock_executor.kis_adapter import (
    BALANCE_PROOF_BASIS,
    BalanceLine,
    BalanceView,
    DailyHistory,
    SymbolOrder,
)
from app.services.level_plan_mock_executor.runner import (
    Executor,
    RunAborted,
    run_paired,
)
from app.services.level_plans import trigger_rules
from tests.services.level_plan_mock_executor.helpers import (
    FakeRecorder,
    batch_payload,
    plan,
)
from tests.services.level_plan_mock_executor.test_kis_adapter import NOW, KisVenue

KST = ZoneInfo("Asia/Seoul")
pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

D = Decimal
SYMBOL = "005930"

KR_TRIGGER_PARAMS = {
    "price": "70000",
    "session": "krx_regular",
    "venue": "KRX",
    "max_quote_age_seconds": "5",
}


def kr_plan(**overrides):
    base = {
        "market": "kr",
        "symbol": SYMBOL,
        "account_type": "mock",
        "session": "krx_regular",
        "venue": "KRX",
        "trigger_kind": trigger_rules.BUY_TRIGGER_KIND,
        "trigger_params": dict(KR_TRIGGER_PARAMS),
        "price_method": trigger_rules.BUY_PRICE_METHOD,
        "price_lower": D("70000"),
        "price_upper": D("70500"),
        "quantity": D("3"),
        "target_price": D("75000"),
        "stop_price": D("66000"),
        "invalidation_price": D("65000"),
        "expiry": NOW + timedelta(hours=2),
        "mock_only": True,
        "scoring_rank": 1,
    }
    return plan(**{**base, **overrides})


def kr_batch(*plans, batch_id=9):
    return {
        "scoring_run_id": "run-1",
        **batch_payload(*plans, batch_id=batch_id, market="kr"),
    }


def executor(
    venue: KisVenue, recorder: FakeRecorder, batch, *, arm=None, now=NOW
) -> Executor:
    async def read_plans():
        return batch

    return Executor(
        adapter=venue.adapter(),
        recorder=recorder,
        read_plans=read_plans,
        confirm=True,
        dry_run=False,
        clock=lambda: now,
        arm=arm,
    )


def rows(recorder: FakeRecorder) -> list:
    return sorted(recorder.rows.values(), key=lambda row: row.client_order_id)


@pytest.fixture(autouse=True)
def _executor_gate(monkeypatch):
    monkeypatch.setenv(GATE_ENV, "true")


async def test_an_entry_fires_in_the_regular_session_and_the_journal_carries_attribution():
    venue, recorder = KisVenue(), FakeRecorder()
    report = await executor(venue, recorder, kr_batch(kr_plan())).run()

    (sent,) = [send for send in venue.sent if send["side"] == "buy"]
    assert sent["side"] == "buy"
    assert (sent["qty"], sent["price"]) == (D("3"), D("70000"))
    assert sent["strategy"] == "level_plan.level-plan-v2-rule-1"
    assert sent["pre_send_hook"] is not None
    journal = {row.meta["leg"]: row for row in rows(recorder)}
    assert journal["entry"].status == "filled"
    assert journal["entry"].strategy_id == "level_plan.level-plan-v2-rule-1"
    # the target follows the proven fill but does not fill at a 75,000 target
    assert journal["target"].status == "accepted"
    assert report["entries_started"] == 1


async def test_marketable_hash_enters_at_best_ask_only_when_within_cap():
    assert order_style("kr", SYMBOL, 5) == "marketable"
    venue, recorder = KisVenue(ask="70400"), FakeRecorder()
    report = await executor(venue, recorder, kr_batch(kr_plan(version=5))).run()

    (sent,) = [order for order in venue.sent if order["side"] == "buy"]
    assert sent["price"] == D("70400")
    assert recorder.rows[sent["client_order_id"]].meta["order_style"] == "marketable"
    assert report["entries_started"] == 1

    venue, recorder = KisVenue(ask="70550"), FakeRecorder()
    report = await executor(venue, recorder, kr_batch(kr_plan(version=5))).run()

    assert venue.sent == []
    assert recorder.rows == {}
    assert report["decisions"][0]["reason"] == "ask_above_cap"


async def test_even_hash_keeps_the_passive_kr_entry_gate():
    assert order_style("kr", SYMBOL, 4) == "passive"
    venue, recorder = KisVenue(ask="70400"), FakeRecorder()
    report = await executor(venue, recorder, kr_batch(kr_plan(version=4))).run()

    assert venue.sent == []
    assert recorder.rows == {}
    assert report["decisions"][0]["reason"] == "ask_above_buy_limit"


async def test_no_entry_outside_the_krx_session():
    venue, recorder = KisVenue(), FakeRecorder()
    closed = datetime(2026, 12, 4, 16, 0, tzinfo=UTC)  # 01:00 KST Saturday
    report = await executor(venue, recorder, kr_batch(kr_plan()), now=closed).run()

    assert venue.sent == []
    assert recorder.rows == {}
    assert report["decisions"][0]["decision"] == "hold"


async def test_a_stale_book_starts_no_entry():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.book_at = NOW - timedelta(seconds=30)
    report = await executor(venue, recorder, kr_batch(kr_plan())).run()

    assert venue.sent == []
    assert report["decisions"][0]["reason"] == "quote_stale"


async def test_a_missing_attribution_refusal_sends_nothing_and_closes_the_leg():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.place_result = {"success": False, "error_code": "attribution_required"}
    report = await executor(venue, recorder, kr_batch(kr_plan())).run()

    assert len(venue.sent) == 1  # the place call was refused before the POST
    entry = rows(recorder)[0]
    assert entry.status == "rejected"
    assert entry.meta["no_order_proven"] is True
    assert entry.meta["filled_qty"] == "0"
    assert report["decisions"][0]["decision"] == "pre_dispatch_refused"
    assert report["errors"] == []


async def test_the_report_counts_preflight_refusals_per_arm(monkeypatch):
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())

    async def ranks(_payload):
        return {SYMBOL: 1}

    monkeypatch.setattr(runner_module, "read_price_ranks", ranks)
    full = executor(venue, recorder, batch, arm="full_score")
    price = executor(venue, recorder, batch, arm="price_only")

    async def refuse(*_args, **_kwargs):
        return "no_authorizing_quote"

    monkeypatch.setattr(full.adapter, "send_preflight", refuse)
    report = await run_paired(full, price)

    assert report["arms"]["full_score"]["preflight_refusals"] == {
        "no_authorizing_quote": 1
    }
    assert report["arms"]["price_only"]["preflight_refusals"] == {}
    assert [s["side"] for s in venue.sent] == ["buy"]  # only the price arm sent


async def test_a_blocked_place_records_the_service_reason_on_the_rejected_leg():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.place_result = {
        "success": False,
        "pre_send_blocked": True,
        "reason_codes": ["ask_above_limit"],
        "_send_disposition": "not_created",
    }
    report = await executor(venue, recorder, kr_batch(kr_plan())).run()

    entry = rows(recorder)[0]
    assert entry.status == "rejected"
    assert entry.meta["refusal"] == "place_not_created"
    assert entry.meta["refusal_detail"] == "ask_above_limit"
    refused = report["decisions"][0]
    assert refused["decision"] == "pre_dispatch_refused"
    assert refused["refusal_detail"] == "ask_above_limit"
    assert report["preflight_refusals"] == {}  # the refusal came after the claim


async def test_the_target_waits_for_a_proven_fill():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())

    await executor(venue, recorder, batch).run()
    assert [sent["side"] for sent in venue.sent] == ["buy"]

    entry_cid = rows(recorder)[0].client_order_id
    venue.fill(entry_cid)
    await executor(venue, recorder, batch).run()

    assert [sent["side"] for sent in venue.sent] == ["buy", "sell"]
    target = venue.sent[1]
    assert (target["qty"], target["price"]) == (D("3"), D("75000"))
    kinds = {row.meta["leg"]: row for row in rows(recorder)}
    assert kinds["target"].status == "accepted"


async def test_a_stop_latches_and_sells_the_proven_position():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    venue.fill(rows(recorder)[0].client_order_id)

    venue.bid = D("65000")
    await executor(venue, recorder, batch).run()

    stop = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert len(stop) == 1
    assert stop[0]["price"] == D("65000")  # min(bid, stop), floored to the tick
    assert any(row.meta["leg"] == "stop" for row in rows(recorder))

    # the bid recovers: the latched stop keeps managing, no new entry starts
    venue.bid = D("69900")
    await executor(venue, recorder, batch).run()
    assert [sent["side"] for sent in venue.sent].count("buy") == 1
    assert len({sent["client_order_id"] for sent in venue.sent}) == len(venue.sent)


async def test_expiry_cancels_a_working_entry():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    # the episode's plan expires one minute after it started the entry
    batch = kr_batch(kr_plan(expiry=NOW + timedelta(minutes=1)))
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    assert entry.status == "accepted"

    await executor(venue, recorder, batch, now=NOW + timedelta(minutes=2)).run()

    assert venue.cancels == [venue.orders[entry.client_order_id]["broker_order_id"]]
    assert rows(recorder)[0].status == "canceled"


async def test_a_newer_plan_version_cancels_the_working_entry_and_starts_none():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    await executor(venue, recorder, kr_batch(kr_plan())).run()
    old = rows(recorder)[0]
    assert old.meta["plan_version"] == 4

    superseded = kr_plan(version=5, state="watch", trigger_params=None)
    await executor(venue, recorder, kr_batch(superseded)).run()

    assert old.client_order_id in venue.cancels or venue.cancels
    assert [sent["side"] for sent in venue.sent] == ["buy"]  # no second entry
    assert rows(recorder)[0].status == "canceled"


async def test_an_unknown_outcome_stays_uncertain_and_is_never_resent():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.place_result = {}  # the service answered nothing provable
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()

    entry = rows(recorder)[0]
    assert entry.status == "uncertain"
    assert len(venue.sent) == 1

    venue.place_result = None
    await executor(venue, recorder, batch).run()
    assert len(venue.sent) == 1, "an uncertain leg is never resent"
    assert rows(recorder)[0].status == "uncertain"


async def test_both_arms_run_from_one_batch(monkeypatch):
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())

    async def ranks(_payload):
        return {SYMBOL: 1}

    monkeypatch.setattr(runner_module, "read_price_ranks", ranks)
    full = executor(venue, recorder, batch, arm="full_score")
    price = executor(venue, recorder, batch, arm="price_only")
    report = await run_paired(full, price)

    assert report["arm_status"] == "paired"
    assert set(report["arms"]) == {"full_score", "price_only"}
    strategies = {sent["strategy"] for sent in venue.sent}
    assert strategies == {
        "level_plan.level-plan-v2-rule-1.full_score",
        "level_plan.level-plan-v2-rule-1.price_only",
    }
    assert len({sent["client_order_id"] for sent in venue.sent}) == 2
    assert {row.strategy_id for row in rows(recorder)} == strategies


async def test_a_refused_target_is_replaced_with_a_fresh_leg():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.refuse_next_place = [
        ("sell", {"success": False, "_send_disposition": "not_created"})
    ]
    batch = kr_batch(kr_plan())
    report = await executor(venue, recorder, batch).run()
    # the refused leg closes this pass; the next pass replaces it
    await executor(venue, recorder, batch).run()

    sells = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert len(sells) == 2
    assert sells[0]["client_order_id"].startswith("lpm-t0-")
    assert sells[1]["client_order_id"].startswith("lpm-t1-")
    legs = {row.meta["leg"]: row for row in rows(recorder)}
    assert legs["target"].status in {"rejected", "accepted"}
    assert report["errors"] == []


async def test_a_full_fill_opens_the_target_while_the_ledger_still_says_accepted():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry_cid = rows(recorder)[0].client_order_id
    # the reconciler's full fill may stay at `accepted`/`fill`, never `reconciled`
    venue.fill(entry_cid, settle=False)

    await executor(venue, recorder, batch).run()

    assert [sent["side"] for sent in venue.sent] == ["buy", "sell"]
    assert venue.sent[1]["price"] == D("75000")


def daily_order(symbol, order, *, filled, remaining, average="70000"):
    return {
        "odno": order.broker_order_id,
        "ord_dt": order.trade_day.strftime("%Y%m%d"),
        "pdno": symbol,
        "sll_buy_dvsn_cd": "02" if order.side == "buy" else "01",
        "ord_qty": str(order.quantity),
        "ord_unpr": str(order.price),
        "tot_ccld_qty": filled,
        "rmn_qty": remaining,
        "avg_prvs": average,
    }


async def test_order_bound_cumulative_fill_opens_target_for_the_whole_entry():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    # The ledger floor only sees the larger of the two execution notices (2+1).
    venue.fill(entry.client_order_id, D("2"))

    async def read_daily_order(symbol, order):
        assert (
            order.broker_order_id
            == venue.orders[entry.client_order_id]["broker_order_id"]
        )
        return [daily_order(symbol, order, filled="3", remaining="0", average="69900")]

    manager = executor(venue, recorder, batch)
    manager.adapter = venue.adapter(read_daily_order=read_daily_order)
    report = await manager.run()

    (target,) = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert target["qty"] == D("3")
    assert recorder.rows[entry.client_order_id].meta["filled_qty"] == "3"
    assert recorder.rows[entry.client_order_id].status == "filled"
    assert report["errors"] == []


async def test_a_prior_day_target_needs_a_matching_history_row():
    venue, recorder = KisVenue(), FakeRecorder()
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    target = next(row for row in rows(recorder) if row.meta["leg"] == "target")
    friday = NOW.astimezone(KST).date()
    order = venue.orders[target.client_order_id]
    order.update(trade_day=friday, lifecycle="stale")
    venue.now = NOW + timedelta(days=3)
    mismatch = {"ord_qty": "4"}  # a row that is not this order stays unproven

    async def read_daily_order(symbol, row):
        assert (symbol, row.broker_order_id, row.trade_day) == (
            SYMBOL,
            order["broker_order_id"],
            friday,
        )
        base = daily_order(symbol, row, filled="1", remaining="0", average="75000")
        return [base | mismatch]

    monday = executor(venue, recorder, batch, now=venue.now)
    monday.adapter = venue.adapter(read_daily_order=read_daily_order)
    report = await monday.run()
    assert [sent["qty"] for sent in venue.sent if sent["side"] == "sell"] == [D("3")]
    assert [error["error_class"] for error in report["errors"]] == [
        "KisMockFinalFillUnproven"
    ]

    mismatch = {}
    await monday.run()
    sells = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert [sent["qty"] for sent in sells] == [D("3"), D("2")]
    assert sells[1]["client_order_id"].startswith("lpm-t1-")
    assert venue.cancels == []


async def test_a_prior_day_target_with_an_open_remainder_is_expired_by_inference():
    venue, recorder = KisVenue(), FakeRecorder()
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    target = next(row for row in rows(recorder) if row.meta["leg"] == "target")
    order = venue.orders[target.client_order_id]
    order.update(trade_day=NOW.astimezone(KST).date(), lifecycle="stale")
    venue.now = NOW + timedelta(days=3)

    async def read_daily_order(symbol, row):
        # VTS shows the expired DAY order with a remainder and no cancel marker.
        return [daily_order(symbol, row, filled="1", remaining="2", average="75000")]

    monday = executor(venue, recorder, batch, now=venue.now)
    monday.adapter = venue.adapter(read_daily_order=read_daily_order)
    report = await monday.run()

    saved = recorder.rows[target.client_order_id]
    assert saved.status == "filled"
    assert saved.meta["filled_qty"] == "1"
    assert saved.meta["broker_status"] == "EXPIRED"
    assert saved.meta["evidence_basis"] == "prior_day_day_order_inference"
    assert report["errors"] == []
    # the target is re-sized from the 2 shares the expired order left unsold
    sells = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert [sent["qty"] for sent in sells] == [D("3"), D("2")]
    assert venue.cancels == []


async def test_a_prior_day_zero_fill_entry_is_expired_and_never_cancelled():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    venue.orders[entry.client_order_id].update(
        trade_day=NOW.astimezone(KST).date(), lifecycle="stale"
    )
    venue.now = NOW + timedelta(days=3)

    async def read_daily_order(symbol, row):
        return [daily_order(symbol, row, filled="0", remaining="3", average="0")]

    monday = executor(venue, recorder, batch, now=venue.now)
    monday.adapter = venue.adapter(read_daily_order=read_daily_order)
    report = await monday.run()
    await monday.run()

    saved = recorder.rows[entry.client_order_id]
    assert saved.status == "canceled"
    assert saved.meta["broker_status"] == "EXPIRED"
    assert saved.meta["evidence_basis"] == "prior_day_day_order_inference"
    assert report["errors"] == []
    assert venue.cancels == []


async def _expiring_entry():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan(expiry=NOW + timedelta(minutes=1)))
    await executor(venue, recorder, batch).run()
    return venue, recorder, batch, rows(recorder)[0]


async def _run_minutes(venue, recorder, batch, cancel, minutes=3, start=2):
    async def no_history(symbol, row):
        return []

    for minute in range(minutes):
        manager = executor(
            venue, recorder, batch, now=NOW + timedelta(minutes=start + minute)
        )
        manager.adapter = venue.adapter(read_daily_order=no_history)
        manager.adapter._cancel = cancel
        await manager.run()


async def test_an_accepted_same_day_cancel_is_sent_once_per_day():
    venue, recorder, batch, entry = await _expiring_entry()
    calls: list[str] = []

    async def accepted_without_effect(*, order_no, symbol):
        calls.append(order_no)  # the broker never settles the order
        return {"success": True}

    await _run_minutes(venue, recorder, batch, accepted_without_effect)
    assert len(calls) == 1, "one cancel per leg per KST day"
    assert recorder.rows[entry.client_order_id].meta["cancel_sent"].endswith(":0")


async def test_a_refused_cancel_is_retried_a_bounded_number_of_times_per_day():
    venue, recorder, batch, entry = await _expiring_entry()
    calls: list[str] = []

    async def refused(*, order_no, symbol):
        calls.append(order_no)
        return {"success": False, "error_code": "claim_followup_not_authorized"}

    await _run_minutes(venue, recorder, batch, refused, minutes=6)
    assert len(calls) == 3
    assert "cancel_sent" not in recorder.rows[entry.client_order_id].meta
    assert recorder.rows[entry.client_order_id].meta["cancel_failed"].endswith(":3")


async def test_a_cancel_that_raised_before_the_broker_does_not_spend_the_day():
    venue, recorder, batch, entry = await _expiring_entry()
    calls: list[str] = []

    async def transport_error(*, order_no, symbol):
        calls.append(order_no)
        raise RuntimeError("transport")

    for minute in (2, 3):
        manager = executor(venue, recorder, batch, now=NOW + timedelta(minutes=minute))
        manager.adapter = venue.adapter()
        manager.adapter._cancel = transport_error
        report = await manager.run()
        assert report["errors"]
    assert len(calls) == 2, "an exception journals no marker, so the cancel retries"
    meta = recorder.rows[entry.client_order_id].meta
    assert "cancel_sent" not in meta and "cancel_failed" not in meta


async def test_a_stop_triggered_cancel_is_never_suppressed():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    venue.bid = D("65000")  # at or below the stop: the working entry must go
    calls: list[str] = []

    async def refused(*, order_no, symbol):
        calls.append(order_no)
        return {"success": False}

    await _run_minutes(venue, recorder, batch, refused, minutes=5, start=0)
    assert len(calls) >= 5, "the stop sell waits on this cancel; keep retrying"


async def test_the_next_day_the_prior_day_order_is_never_cancelled():
    venue, recorder, batch, entry = await _expiring_entry()
    calls: list[str] = []

    async def accepted(*, order_no, symbol):
        calls.append(order_no)
        return {"success": True}

    venue.orders[entry.client_order_id]["trade_day"] = NOW.astimezone(KST).date()
    venue.now = NOW + timedelta(days=1)
    manager = executor(venue, recorder, batch, now=venue.now)
    manager.adapter = venue.adapter()
    manager.adapter._cancel = accepted
    await manager.run()
    assert calls == []


async def test_prior_day_partial_entry_opens_a_target_after_terminal_proof():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    venue.fill(entry.client_order_id, D("1"))
    friday = NOW.astimezone(KST).date()
    order = venue.orders[entry.client_order_id]
    order.update(trade_day=friday, lifecycle="stale")
    venue.now = NOW + timedelta(days=3)

    async def read_daily_order(symbol, row):
        assert (row.side, row.trade_day) == ("buy", friday)
        return [daily_order(symbol, row, filled="2", remaining="0", average="69900")]

    monday = executor(venue, recorder, batch, now=venue.now)
    monday.adapter = venue.adapter(read_daily_order=read_daily_order)
    await monday.run()

    (target,) = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert target["qty"] == D("2")
    assert recorder.rows[entry.client_order_id].meta["filled_qty"] == "2"
    assert recorder.rows[entry.client_order_id].status == "filled"
    assert venue.cancels == []


async def test_prior_day_unfilled_stop_can_submit_a_new_stop_after_terminal_proof():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    venue.fill(rows(recorder)[0].client_order_id)
    venue.bid = D("65000")
    await executor(venue, recorder, batch).run()
    stop = next(row for row in rows(recorder) if row.meta["leg"] == "stop")
    friday = NOW.astimezone(KST).date()
    order = venue.orders[stop.client_order_id]
    order.update(trade_day=friday, lifecycle="stale")
    venue.now = NOW + timedelta(days=3)

    async def read_daily_order(symbol, row):
        assert (row.broker_order_id, row.trade_day) == (
            order["broker_order_id"],
            friday,
        )
        return [daily_order(symbol, row, filled="0", remaining="0", average="0")]

    monday = executor(venue, recorder, batch, now=venue.now)
    monday.adapter = venue.adapter(read_daily_order=read_daily_order)
    await monday.run()

    sells = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert [sent["qty"] for sent in sells] == [D("3"), D("3")]
    assert sells[1]["client_order_id"].startswith("lpm-s1-")
    assert venue.cancels == []


async def test_stop_reports_missing_target_proof_then_uses_broker_cumulative_fill():
    venue, recorder = KisVenue(), FakeRecorder()
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    target = next(row for row in rows(recorder) if row.meta["leg"] == "target")
    order = venue.orders[target.client_order_id]
    venue.bid = D("65000")
    proof_available = False

    async def read_daily_order(symbol, row):
        assert order["cancel_confirmed"]
        if not proof_available:
            return []
        return [daily_order(symbol, row, filled="1", remaining="0", average="75000")]

    manager = executor(venue, recorder, batch)
    manager.adapter = venue.adapter(read_daily_order=read_daily_order)
    report = await manager.run()
    assert [sent["qty"] for sent in venue.sent if sent["side"] == "sell"] == [D("3")]
    assert venue.cancels == [order["broker_order_id"]]
    assert [error["error_class"] for error in report["errors"]] == [
        "KisMockFinalFillUnproven"
    ]

    proof_available = True
    await manager.run()
    sells = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert [sent["qty"] for sent in sells] == [D("3"), D("2")]
    assert sells[1]["client_order_id"].startswith("lpm-s0-")
    assert venue.cancels == [order["broker_order_id"]]


async def test_confirmed_cancel_without_final_entry_proof_keeps_stop_latched():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    order = venue.orders[entry.client_order_id]
    venue.fill(entry.client_order_id, D("1"))
    venue.bid = D("65000")
    venue.cancel_order(entry.client_order_id)

    final_proof = False

    async def read_daily_order(symbol, row):
        if not final_proof:
            return []
        return [daily_order(symbol, row, filled="1", remaining="0", average="70000")]

    manager = executor(venue, recorder, batch)
    manager.adapter = venue.adapter(read_daily_order=read_daily_order)
    report = await manager.run()

    assert report["errors"] == [
        {
            "symbol": SYMBOL,
            "plan_version": entry.meta["plan_version"],
            "client_order_id": entry.client_order_id,
            "error_class": "KisMockFinalFillUnproven",
        }
    ]
    assert recorder.rows[entry.client_order_id].status == "accepted"
    assert recorder.rows[entry.client_order_id].meta["stop_cancel"] is True
    assert venue.cancels == []
    assert [sent["side"] for sent in venue.sent] == ["buy"]
    assert order["cancel_confirmed"] is True

    final_proof = True
    await manager.run()
    (stop,) = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert stop["client_order_id"].startswith("lpm-s0-")
    assert stop["qty"] == D("1")
    assert venue.cancels == []


async def test_an_after_hours_book_starts_no_entry():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.book_at = datetime(2026, 12, 4, 15, 40, tzinfo=KST)  # KRX after close

    report = await executor(venue, recorder, kr_batch(kr_plan())).run()

    assert venue.sent == []
    assert report["decisions"][0]["reason"] == "quote_unavailable"


async def test_a_prior_day_output2_date_is_not_re_dated_to_today():
    venue, recorder = KisVenue(), FakeRecorder()
    prior = datetime(2026, 12, 3, 11, 0, tzinfo=KST)
    venue.book_at = prior
    venue.output2 = {"stck_bsop_date": prior.strftime("%Y%m%d")}

    report = await executor(venue, recorder, kr_batch(kr_plan())).run()

    assert venue.sent == []
    assert report["decisions"][0]["reason"] == "quote_stale"


async def test_a_manage_only_pass_cancels_without_placing(monkeypatch):
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan(expiry=NOW + timedelta(minutes=1)))
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    assert entry.status == "accepted"

    manager = executor(venue, recorder, batch, now=NOW + timedelta(minutes=2))
    manager.manage_only = True

    async def unexpected_quote(_symbol):
        pytest.fail("manage-only pass must not request a quote")

    monkeypatch.setattr(manager.adapter, "quote", unexpected_quote)
    await manager.run()

    assert venue.cancels == [venue.orders[entry.client_order_id]["broker_order_id"]]
    assert [sent["side"] for sent in venue.sent] == ["buy"]  # no new order


async def test_the_production_place_seam_is_mock_only_and_attributed(monkeypatch):
    import app.mcp_server.tooling.order_execution as order_execution
    from app.services.level_plan_mock_executor.kis_adapter import place_via_mock_service

    seen: list[dict] = []

    async def fake_place(**kwargs):
        seen.append(kwargs)
        return {"success": True, "order_no": "O1"}

    async def noop() -> None:
        return None

    monkeypatch.setattr(order_execution, "_place_order_impl", fake_place)
    result = await place_via_mock_service(
        symbol=SYMBOL,
        side="buy",
        qty=D("3"),
        price=D("70000"),
        client_order_id="lpm-e0-0123456789abcdef012345",
        strategy="level_plan.level-plan-v2-rule-1",
        reason="level_plan_mock:entry",
        pre_send_hook=noop,
    )

    (call,) = seen
    assert call["is_mock"] is True
    assert call["market"] == "kr"
    assert call["strategy"] == "level_plan.level-plan-v2-rule-1"
    assert call["client_order_id"] == call["rung"] == "lpm-e0-0123456789abcdef012345"
    assert call["dry_run"] is False
    assert result["_send_disposition"] == "not_created"  # no POST boundary crossed


def test_the_mock_plan_reader_is_scoped_to_the_mock_account():
    from app.services.level_plan_mock_executor import runner as plan_runner
    from app.services.level_plans import service

    sql = str(service._ACCOUNT_BATCH)
    assert "params ->> 'account' = :account" in sql
    assert "live_batch_predicate" not in sql
    assert (plan_runner.PLAN_MARKET_KR, plan_runner.PLAN_ACCOUNT_KIS_MOCK) == (
        "kr",
        "kis_mock",
    )


@pytest.mark.asyncio
async def test_the_mock_plan_reader_refuses_a_blank_account():
    from app.services.level_plans.service import read_account_v2

    with pytest.raises(ValueError, match="account required"):
        await read_account_v2(None, "kr", "")


def test_the_strategy_label_is_shared_between_journal_and_attribution():
    for arm, expected in (
        (None, "level_plan.level-plan-v2-rule-1"),
        ("price_only", "level_plan.level-plan-v2-rule-1.price_only"),
    ):
        assert strategy_for(VENUE_KIS_MOCK, kr_plan(), arm) == expected


@pytest.mark.parametrize("status", [200, 500])
async def test_a_retry_hook_requires_proven_no_order_before_checking_freshness(
    monkeypatch, status
):
    from app.mcp_server.tooling import order_execution
    from app.services.brokers.kis.pre_send import PreSendFreshnessError
    from app.services.level_plan_mock_executor.kis_adapter import place_via_mock_service

    hook_calls = 0

    async def freshness():
        nonlocal hook_calls
        hook_calls += 1
        if hook_calls > 1:
            raise PreSendFreshnessError(("quote_authorization_expired",))

    async def fake_place(*, pre_send_hook, send_outcome, **kwargs):
        await pre_send_hook()
        send_outcome.mark_dispatched()
        send_outcome.mark_http_response(status)
        send_outcome.mark_provider_rejected()
        await pre_send_hook()
        pytest.fail("stale quote authorized another POST")

    monkeypatch.setattr(order_execution, "_place_order_impl", fake_place)
    expected = (
        order_execution.OrderSendOutcomeUnknown
        if status == 500
        else PreSendFreshnessError
    )
    with pytest.raises(expected):
        await place_via_mock_service(
            symbol=SYMBOL,
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            strategy="level_plan.level-plan-v2-rule-1",
            reason="level_plan_mock:entry",
            pre_send_hook=freshness,
        )
    assert hook_calls == (1 if status == 500 else 2)


def _balance_executor(venue, recorder, batch, line, *, now):
    """Executor whose VTS history is empty and whose balance proves the fill."""

    async def empty_history(symbol, row):
        return []

    async def balance():
        return BalanceView(True, {SYMBOL: line} if line else {})

    async def symbol_orders(symbol, since):
        return [
            SymbolOrder(
                o["broker_order_id"],
                o["side"],
                "accepted",
                o.get("trade_day", NOW.astimezone(KST).date()),
            )
            for o in venue.orders.values()
            if o["side"] == "buy"
        ]

    manager = executor(venue, recorder, batch, now=now)
    manager.adapter = venue.adapter(read_daily_order=empty_history)
    manager.adapter._read_balance = balance
    manager.adapter._read_symbol_orders = symbol_orders
    return manager


async def test_an_empty_vts_history_still_settles_a_prior_day_fill_from_the_balance():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    friday = NOW.astimezone(KST).date()
    venue.orders[entry.client_order_id].update(trade_day=friday, lifecycle="stale")
    venue.now = NOW + timedelta(days=3)
    line = BalanceLine(D("3"), D("69800"), D("0"), D("3"))

    report = await _balance_executor(venue, recorder, batch, line, now=venue.now).run()

    saved = recorder.rows[entry.client_order_id]
    assert (saved.status, saved.meta["filled_qty"]) == ("filled", "3")
    assert saved.meta["evidence_basis"] == BALANCE_PROOF_BASIS
    assert report["errors"] == []
    (target,) = [sent for sent in venue.sent if sent["side"] == "sell"]
    assert target["qty"] == D("3")
    assert venue.cancels == []


async def test_an_empty_vts_history_settles_a_same_day_fill_from_the_balance():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    line = BalanceLine(D("3"), D("69800"), D("3"), D("0"))

    report = await _balance_executor(venue, recorder, batch, line, now=NOW).run()

    saved = recorder.rows[entry.client_order_id]
    assert (saved.status, saved.meta["filled_qty"]) == ("filled", "3")
    assert report["errors"] == []
    assert [s["qty"] for s in venue.sent if s["side"] == "sell"] == [D("3")]


async def test_an_unfilled_prior_day_entry_is_expired_when_the_balance_has_no_position():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    venue.orders[entry.client_order_id].update(
        trade_day=NOW.astimezone(KST).date(), lifecycle="stale"
    )
    venue.now = NOW + timedelta(days=3)

    report = await _balance_executor(venue, recorder, batch, None, now=venue.now).run()

    saved = recorder.rows[entry.client_order_id]
    assert (saved.status, saved.meta["filled_qty"]) == ("canceled", "0")
    assert saved.meta["broker_status"] == "EXPIRED"
    assert report["errors"] == []
    assert venue.cancels == []


# ----- SELL balance proof, stale close and the journaled read (hk 8682) -------


def _empty_history_executor(venue, recorder, batch, held, *, now):
    """Executor whose VTS history is empty; ``held`` is the account's position."""

    async def read_daily_order(symbol, row):
        return DailyHistory([], "70070000")

    async def balance():
        lines = {}
        if D(held):
            lines[SYMBOL] = BalanceLine(D(held), D("70000"), D("0"), D("0"))
        return BalanceView(True, lines)

    async def symbol_orders(symbol, since):
        return [
            SymbolOrder(o["broker_order_id"], o["side"], "accepted", o["trade_day"])
            for o in venue.orders.values()
            if o["trade_day"] >= since
        ]

    venue.now = now
    manager = executor(venue, recorder, batch, now=now)
    manager.adapter = venue.adapter(read_daily_order=read_daily_order)
    manager.adapter._read_balance = balance
    manager.adapter._read_symbol_orders = symbol_orders
    return manager


async def _bought_and_targeted():
    """Friday: a proven 3-share entry and its working target."""
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    venue.fill(rows(recorder)[0].client_order_id)
    await executor(venue, recorder, batch).run()
    for order in venue.orders.values():
        order["trade_day"] = NOW.astimezone(KST).date()
    legs = {row.meta["leg"]: row for row in rows(recorder)}
    return venue, recorder, batch, legs["target"]


def _sells(venue):
    return [sent for sent in venue.sent if sent["side"] == "sell"]


async def test_a_sell_target_fill_is_proven_from_the_balance_and_the_read_recorded():
    venue, recorder, batch, target = await _bought_and_targeted()

    report = await _empty_history_executor(
        venue, recorder, batch, "0", now=NOW + timedelta(minutes=1)
    ).run()

    saved = recorder.rows[target.client_order_id]
    assert (saved.status, saved.meta["filled_qty"]) == ("filled", "3")
    assert saved.meta["evidence_basis"] == BALANCE_PROOF_BASIS
    assert saved.meta["daily_reads"] == [
        {"msg_cd": "70070000", "rows": 0, "complete": True, "reason": "no_rows"}
    ]
    assert report["errors"] == []
    assert len(_sells(venue)) == 1


async def test_an_unchanged_daily_read_is_journaled_once():
    venue, recorder, batch, _ = await _bought_and_targeted()
    now = NOW + timedelta(minutes=1)
    await _empty_history_executor(venue, recorder, batch, "3", now=now).run()
    writes = recorder.writes
    await _empty_history_executor(venue, recorder, batch, "3", now=now).run()
    assert recorder.writes == writes


@pytest.mark.parametrize("held", ["3", "1"])
async def test_an_old_target_is_never_closed_as_unfilled_by_the_holding(held):
    """3 still held may be another strategy's 3 while the target sold ours."""
    venue, recorder, batch, target = await _bought_and_targeted()

    report = await _empty_history_executor(
        venue, recorder, batch, held, now=NOW + timedelta(days=4)
    ).run()

    saved = recorder.rows[target.client_order_id]
    assert (saved.status, saved.meta.get("filled_qty", "0")) == ("accepted", "0")
    assert [e["error_class"] for e in report["errors"]] == ["KisMockFinalFillUnproven"]
    assert len(_sells(venue)) == 1


async def test_an_old_uncertain_target_stays_uncertain_and_nothing_is_resent():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    venue.fill(rows(recorder)[0].client_order_id)
    venue.refuse_next_place = [("sell", {})]  # the target send answered nothing
    await executor(venue, recorder, batch).run()
    target = next(row for row in rows(recorder) if row.meta["leg"] == "target")
    assert target.status == "uncertain"
    assert target.meta["claimed_at"] == NOW.isoformat()
    for order in venue.orders.values():
        order["trade_day"] = NOW.astimezone(KST).date()

    manager = _empty_history_executor(
        venue, recorder, batch, "3", now=NOW + timedelta(days=4)
    )
    await manager.run()
    await manager.run()

    assert recorder.rows[target.client_order_id].status == "uncertain"
    sent_ids = [sent["client_order_id"] for sent in venue.sent]
    assert len(sent_ids) == len(set(sent_ids)) == 2


async def test_an_old_uncertain_entry_is_closed_and_never_resent():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.place_result = {}
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    entry = rows(recorder)[0]
    assert entry.status == "uncertain"
    venue.place_result = None

    manager = _empty_history_executor(
        venue, recorder, batch, "0", now=NOW + timedelta(days=4)
    )
    report = await manager.run()
    await manager.run()

    saved = recorder.rows[entry.client_order_id]
    assert (saved.status, saved.meta["evidence_basis"]) == (
        "canceled",
        "stale_no_evidence",
    )
    assert saved.meta["broker_status"] == "STALE_NO_EVIDENCE"
    assert [
        (d["leg"], d["reason"])
        for d in report["decisions"]
        if d["decision"] == "stale_closed"
    ] == [("entry", "stale_no_evidence")]
    assert len(venue.sent) == 1


def _raising_history(manager, *, status_code=None):
    async def read_daily_order(symbol, row):
        error = RuntimeError("daily order history incomplete")
        error.status_code = status_code  # type: ignore[attr-defined]
        raise error

    manager.adapter._read_daily_order = read_daily_order
    return manager


async def test_a_failed_same_day_history_read_still_lets_the_stop_cancel():
    venue, recorder, batch, target = await _bought_and_targeted()
    venue.bid = D("65000")
    order = venue.orders[target.client_order_id]

    manager = _raising_history(
        _empty_history_executor(
            venue, recorder, batch, "3", now=NOW + timedelta(minutes=1)
        )
    )
    report = await manager.run()

    assert venue.cancels == [order["broker_order_id"]]
    assert {
        (e.get("stage"), e["error_class"])
        for e in report["errors"]
        if e.get("stage") == "daily_read"
    } == {("daily_read", "RuntimeError")}
    # the remainder still waits for terminal evidence: no stop sell yet
    assert len(_sells(venue)) == 1
    assert recorder.rows[target.client_order_id].meta["daily_reads"] == [
        {"msg_cd": None, "rows": None, "complete": False, "reason": "read_failed"}
    ]


async def test_a_control_status_on_that_read_still_stops_the_run():
    venue, recorder, batch, _ = await _bought_and_targeted()
    venue.bid = D("65000")
    manager = _raising_history(
        _empty_history_executor(
            venue, recorder, batch, "3", now=NOW + timedelta(minutes=1)
        ),
        status_code=429,
    )

    with pytest.raises(RunAborted):
        await manager.run()

    assert venue.cancels == []


async def test_every_distinct_daily_read_stays_journaled():
    venue, recorder, batch, target = await _bought_and_targeted()
    now = NOW + timedelta(minutes=1)

    await _empty_history_executor(venue, recorder, batch, "3", now=now).run()
    await _raising_history(
        _empty_history_executor(venue, recorder, batch, "3", now=now)
    ).run()
    await _empty_history_executor(venue, recorder, batch, "3", now=now).run()

    reads = recorder.rows[target.client_order_id].meta["daily_reads"]
    assert [read["reason"] for read in reads] == ["no_rows", "read_failed"]
    assert reads[0]["msg_cd"] == "70070000"


async def test_a_failed_audit_write_never_replaces_the_order_outcome():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    update = recorder.update

    async def failing_update(cid, **kwargs):
        if "daily_reads" in (kwargs.get("meta") or {}):
            raise ConnectionError("journal unavailable")
        return await update(cid, **kwargs)

    recorder.update = failing_update
    record = {"msg_cd": "70070000", "rows": 0, "complete": True, "reason": "no_rows"}

    def run():
        manager = executor(venue, recorder, batch)
        manager.adapter.take_daily_read = lambda cid: dict(record)
        return manager.run()

    placed = await run()
    entry = rows(recorder)[0]
    assert entry.status == "accepted"  # placed, not marked uncertain
    assert [(e["stage"], e["error_class"]) for e in placed["errors"]] == [
        ("daily_read_record", "ConnectionError")
    ]

    venue.fill(entry.client_order_id)
    await run()
    assert recorder.rows[entry.client_order_id].status == "filled"
    assert recorder.rows[entry.client_order_id].meta["filled_qty"] != "0"


async def test_a_denied_balance_read_stops_the_run():
    venue, recorder, batch, _ = await _bought_and_targeted()
    manager = _empty_history_executor(
        venue, recorder, batch, "3", now=NOW + timedelta(minutes=1)
    )

    async def balance():
        request = httpx.Request("GET", "https://kis.invalid/balance")
        raise httpx.HTTPStatusError(
            "denied", request=request, response=httpx.Response(403, request=request)
        )

    manager.adapter._read_balance = balance
    with pytest.raises(RunAborted):
        await manager.run()


async def test_a_stuck_uncertain_target_is_named_in_the_run_report():
    venue, recorder = KisVenue(), FakeRecorder()
    venue.auto_fill = False
    batch = kr_batch(kr_plan())
    await executor(venue, recorder, batch).run()
    venue.fill(rows(recorder)[0].client_order_id)
    venue.refuse_next_place = [("sell", {})]  # the target send answered nothing
    await executor(venue, recorder, batch).run()
    target = next(row for row in rows(recorder) if row.meta["leg"] == "target")

    report = await _empty_history_executor(
        venue, recorder, batch, "3", now=NOW + timedelta(days=4)
    ).run()

    assert (target.client_order_id, "KisMockOrderNotFound") in {
        (e.get("client_order_id"), e["error_class"]) for e in report["errors"]
    }
