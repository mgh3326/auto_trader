"""Executor runs against a fake venue and an in-memory journal (hk 8211)."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
from app.services.level_plan_mock_executor import runner as runner_module
from app.services.level_plan_mock_executor.constants import GATE_ENV, LOCKED_LIMITS
from app.services.level_plan_mock_executor.journal import client_order_id
from app.services.level_plan_mock_executor.runner import Executor, RunAborted

from .helpers import (
    NOW,
    D,
    FakeAdapter,
    FakeRecorder,
    FakeVenue,
    batch_payload,
    plan,
)
from .test_adapter import make as make_binance_adapter

pytestmark = pytest.mark.unit


class Env:
    def __init__(self, *payloads, venue=None, recorder=None):
        self.now = NOW
        self.venue = venue or FakeVenue()
        self.recorder = recorder or FakeRecorder()
        self.payloads = list(payloads)
        self.adapter = FakeAdapter(self.venue, lambda: self.now)
        self.reads = 0

    async def read_plans(self):
        self.reads += 1
        return self.payloads[-1] if self.payloads else None

    def executor(self, *, confirm=True) -> Executor:
        return Executor(
            adapter=self.adapter,
            recorder=self.recorder,
            read_plans=self.read_plans,
            confirm=confirm,
            dry_run=not confirm,
            clock=lambda: self.now,
        )

    async def run(self, *, confirm=True) -> dict:
        return await self.executor(confirm=confirm).run()

    def cid(self, leg, seq=0, *, plan_id=11, version=4):
        return client_order_id("binance_spot_demo", plan_id, version, leg, seq)


@pytest.fixture(autouse=True)
def _gate(monkeypatch):
    monkeypatch.setenv(GATE_ENV, "true")


def decisions(report, kind):
    return [d for d in report["decisions"] if d["decision"] == kind]


@pytest.mark.asyncio
async def test_entry_then_target_after_proven_fill():
    env = Env(batch_payload(plan()))
    report = await env.run()

    entry, target = env.cid("entry"), env.cid("target")
    assert env.venue.sent == [entry, target]
    assert report["errors"] == []
    assert report["entries_started"] == 1

    e, t = env.recorder.rows[entry], env.recorder.rows[target]
    assert (e.side, e.status, e.meta["filled_qty"]) == ("buy", "filled", "2")
    assert (t.side, t.status) == ("sell", "accepted")
    # the target sells what the venue proved received (fee-net), at the plan target
    assert t.qty == D("1.998")
    assert env.venue.orders[target]["price"] == D("110")
    # every leg is journaled with its plan lineage
    for row in (e, t):
        assert row.strategy_id == "level_plan.level-plan-v2-rule-1"
        assert row.meta["plan_id"] == 11
        assert row.meta["plan_version"] == 4
        assert row.meta["batch_id"] == 3
        assert row.meta["scoring_run_id"] == "run-1"
        assert row.account_ref == "fp-test"
    assert env.recorder.lock_depth == 0


@pytest.mark.asyncio
async def test_binance_yields_to_e1_after_committing_its_claim(monkeypatch):
    env = Env(batch_payload(plan()))
    adapter, _, _ = make_binance_adapter()
    for name in ("rules", "quote", "free_balance", "place_limit", "evidence"):
        monkeypatch.setattr(adapter, name, getattr(env.adapter, name))
    env.adapter = adapter
    entry = env.cid("entry")

    @asynccontextmanager
    async def session():
        yield None

    async def old_lookup(_ledger, **kwargs):
        return None  # Before the Python CAS, the E1 root is not there yet.

    async def competing_after_claim(_ledger, symbol):
        assert symbol == "ETHUSDT"
        assert env.recorder.rows[entry].status == "sending"
        return True  # The competing E1 claim has now committed.

    monkeypatch.setattr("app.core.db.AsyncSessionLocal", session)
    monkeypatch.setattr(BinanceDemoLedgerService, "resolve_instrument_id", old_lookup)
    monkeypatch.setattr(
        BinanceDemoLedgerService,
        "has_e1_entry_exposure",
        competing_after_claim,
        raising=False,
    )

    report = await env.run()
    assert env.venue.sent == []
    assert env.recorder.rows[entry].status == "rejected"
    assert env.recorder.rows[entry].meta["no_order_proven"] is True
    (refusal,) = decisions(report, "pre_dispatch_refused")
    assert refusal["refusal"] == "binance_demo_e1_entry_exposure"


@pytest.mark.asyncio
async def test_binance_cutover_blocks_claim_and_planned_rows_but_allows_exit(
    monkeypatch,
):
    flag = "EXECUTION_INTENT_GATEWAY_BINANCE_DEMO_BUYS_ENABLED"
    monkeypatch.setenv(flag, "True")
    env = Env(batch_payload(plan()))
    env.venue.auto_fill = False
    entry, target = env.cid("entry"), env.cid("target")
    await env.run()
    assert env.venue.sent == [entry]
    assert env.recorder.rows[entry].status == "accepted"

    monkeypatch.setenv(flag, "true")
    env.venue.fill(entry)
    next_plan = plan(plan_id=12, version=5, symbol="BTCUSDT")
    env.payloads.append(batch_payload(plan(), next_plan))
    report = await env.run()
    assert env.venue.sent == [entry, target]
    assert env.recorder.rows[entry].status == "filled"
    assert set(env.recorder.rows) == {entry, target}
    assert any(
        row["symbol"] == "BTCUSDT" and row["reason"] == "binance_demo_e1_buys_enabled"
        for row in decisions(report, "hold")
    )


@pytest.mark.asyncio
async def test_entry_never_priced_above_plan_upper_bound():
    env = Env(batch_payload(plan(price_lower=D("100.004"), price_upper=D("100.006"))))
    await env.run()
    # tick 0.01 rounds the limit down, never above the plan's own bounds
    assert env.venue.orders[env.cid("entry")]["price"] == D("100")


@pytest.mark.asyncio
async def test_replayed_run_and_restart_never_send_twice():
    env = Env(batch_payload(plan()))
    await env.run()
    first = list(env.venue.sent)
    writes = env.recorder.writes

    await env.run()  # replay
    assert env.venue.sent == first

    # restart: a brand-new adapter and executor over the same journal and venue
    env.adapter = FakeAdapter(env.venue, lambda: env.now)
    await env.run()
    assert env.venue.sent == first
    assert env.recorder.writes == writes


@pytest.mark.asyncio
async def test_bounded_journal_keeps_runner_decisions_with_old_terminal_and_live_episodes():
    from app.services.level_plan_mock_executor.journal import episode_id

    class FixtureRecorder(FakeRecorder):
        bounded = False

        async def list_level_plan_executor_orders(
            self, *, venue, account_ref, asof=None
        ):
            rows = await self.list_orders(venue=venue, account_ref=account_ref)
            if not self.bounded:
                return rows
            cutoff = asof - timedelta(days=14)
            open_episode_ids = {
                row.episode_id
                for row in rows
                if row.status
                in {"planned", "sending", "uncertain", "accepted", "partially_filled"}
            }
            return [
                row
                for row in rows
                if row.status
                in {"planned", "sending", "uncertain", "accepted", "partially_filled"}
                or row.episode_id in open_episode_ids
                or row.closed_at >= cutoff
            ]

    def journal_row(
        version, *, status, leg="entry", days_old=0, filled="0", net=None
    ):
        origin = plan(plan_id=version + 10, version=version)
        meta = {
            "executor": "level_plan_mock",
            "plan_id": origin.plan_id,
            "plan_version": version,
            "leg": leg,
            "seq": 0,
            "limit_price": "100",
            "filled_qty": filled,
            "plan": origin.snapshot(),
            "recorded_at": (NOW - timedelta(days=days_old)).isoformat(),
        }
        if net is not None:
            meta["net_qty"] = net
        return SimpleNamespace(
            strategy_id="level_plan.level-plan-v2-rule-1",
            venue="binance_spot_demo",
            account_ref="fp-test",
            episode_id=episode_id(origin),
            symbol=origin.symbol,
            side="buy" if leg == "entry" else "sell",
            qty=D("2"),
            client_order_id=f"fixture-v{version}-{leg}",
            broker_order_id=None,
            status=status,
            opened_at=None,
            closed_at=NOW - timedelta(days=days_old),
            entry_price=None,
            exit_price=None,
            meta=meta,
        )

    async def decisions_for(bounded):
        recorder = FixtureRecorder()
        recorder.bounded = bounded
        recorder.rows = {
            "old": journal_row(1, status="rejected", days_old=30),
            "live": journal_row(3, status="accepted", leg="target", days_old=1),
            "live-entry": journal_row(
                3,
                status="filled",
                days_old=20,
                filled="2",
                net="2",
            ),
        }
        env = Env(batch_payload(plan(plan_id=99, version=4)), recorder=recorder)
        report = await env.executor(confirm=False).run()
        return report["decisions"]

    assert await decisions_for(bounded=True) == await decisions_for(bounded=False)


@pytest.mark.asyncio
async def test_scoring_payload_is_cached_by_market_and_run_id(monkeypatch):
    from app.services.level_plans import readers

    runner_module._SCORING_RUN_PAYLOADS.clear()
    calls = 0

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    async def scoring_run(_session, *, market, run_id):
        nonlocal calls
        calls += 1
        assert (market, run_id) == ("binance", "cached-run")
        return {"payload": {"buy": []}}

    monkeypatch.setattr(readers, "scoring_run", scoring_run)
    monkeypatch.setattr("app.core.db.AsyncSessionLocal", Session)
    payload = {"market": "binance", "scoring_run_id": "cached-run"}

    assert await runner_module.read_price_ranks(payload) == {}
    assert await runner_module.read_price_ranks(payload) == {}
    assert calls == 1


@pytest.mark.asyncio
async def test_restated_plan_with_new_plan_id_never_enters_twice():
    env = Env(batch_payload(plan(plan_id=11)))
    await env.run()
    sent = list(env.venue.sent)
    # the next batch restates the same execution fields: new row, same version
    env.payloads.append(batch_payload(plan(plan_id=99, batch_id=4), batch_id=4))
    await env.run()
    assert env.venue.sent == sent
    assert not [
        c for c in env.recorder.rows if c != env.cid("entry") and c != env.cid("target")
    ]


@pytest.mark.asyncio
async def test_crash_between_record_and_claim_resumes_with_the_same_id():
    env = Env(batch_payload(plan()))
    original = env.recorder.claim
    calls = 0

    async def crash_once(cid):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("process died before the CAS")
        return await original(cid)

    env.recorder.claim = crash_once
    report = await env.run()
    assert env.venue.sent == []
    assert report["errors"][0]["error_class"] == "RuntimeError"
    assert env.recorder.rows[env.cid("entry")].status == "planned"

    report = await env.run()
    assert env.venue.sent[0] == env.cid("entry")
    assert env.venue.sent.count(env.cid("entry")) == 1
    assert report["errors"] == []


@pytest.mark.asyncio
async def test_uncertain_send_is_not_resent():
    env = Env(batch_payload(plan()))
    env.venue.fail_next_place = httpx.ConnectError("reset after the POST")
    report = await env.run()
    entry = env.cid("entry")
    assert env.venue.sent == []
    assert env.recorder.rows[entry].status == "uncertain"
    assert decisions(report, "uncertain")

    env.venue.hide_orders = True  # venue answers -2013, absence is unproven
    for _ in range(3):
        await env.run()
    assert env.venue.sent == []
    assert env.recorder.rows[entry].status == "uncertain"
    assert not env.recorder.rows[entry].meta.get("no_order_proven")


@pytest.mark.asyncio
async def test_uncertain_send_that_landed_is_bound_by_evidence_not_resent():
    env = Env(batch_payload(plan()))
    entry = env.cid("entry")
    original = env.adapter.place_limit

    async def lands_then_errors(**kw):
        await original(**kw)
        raise httpx.ReadTimeout("response lost")

    env.adapter.place_limit = lands_then_errors
    report = await env.run()
    # the leg went uncertain, then the same run's evidence lookup bound it
    assert decisions(report, "uncertain")
    row = env.recorder.rows[entry]
    assert row.status == "filled" and row.broker_order_id == "1001"
    assert env.venue.sent == [entry, env.cid("target")]
    assert env.venue.sent.count(entry) == 1


@pytest.mark.asyncio
async def test_confirmed_absence_closes_the_leg_without_a_resend():
    env = Env(batch_payload(plan()))
    entry = env.cid("entry")
    env.venue.fail_next_place = httpx.ConnectError("never reached the venue")
    await env.run()
    env.venue.hide_orders = True
    env.adapter.absent = True
    await env.run()
    assert env.recorder.rows[entry].status == "rejected"
    env.adapter.absent = False
    await env.run()
    # one entry per plan version: the rejected leg is not replaced
    assert env.venue.sent == []


@pytest.mark.asyncio
async def test_stop_cancels_target_then_sells_remaining_position():
    env = Env(batch_payload(plan()))
    env.venue.auto_fill = True
    await env.run()
    target = env.cid("target")
    assert env.recorder.rows[target].status == "accepted"

    env.venue.ask, env.venue.bid = D("94.5"), D("94")
    report = await env.run()
    stop = env.cid("stop", 0)
    assert env.venue.cancels == [target]
    assert env.venue.sent[-1] == stop
    assert env.recorder.rows[target].status == "canceled"
    order = env.venue.orders[stop]
    assert (order["side"], order["price"], order["qty"]) == (
        "sell",
        D("94"),
        D("1.998"),
    )
    assert env.recorder.rows[stop].status == "filled"
    assert report["errors"] == []

    # the episode is flat and latched: further runs do nothing
    sent = list(env.venue.sent)
    env.venue.bid = D("120")
    await env.run()
    assert env.venue.sent == sent


@pytest.mark.asyncio
async def test_stop_cancels_a_working_entry_and_sells_the_partial_fill():
    env = Env(batch_payload(plan()))
    env.venue.auto_fill = False
    await env.run()
    entry = env.cid("entry")
    env.venue.fill(entry, D("0.5"))
    env.venue.ask, env.venue.bid = D("94.5"), D("94")
    await env.run()
    assert env.venue.cancels == [entry]
    assert env.recorder.rows[entry].status == "filled"
    stop = env.venue.orders[env.cid("stop", 0)]
    assert stop["qty"] == D("0.499")  # 0.5 less commission, floored to the step
    assert env.cid("target") not in env.venue.orders


@pytest.mark.asyncio
async def test_expiry_cancels_a_working_entry():
    env = Env(batch_payload(plan()))
    env.venue.auto_fill = False
    await env.run()
    entry = env.cid("entry")
    assert env.recorder.rows[entry].status == "accepted"
    env.now = NOW + timedelta(hours=7)
    await env.run()
    assert env.venue.cancels == [entry]
    assert env.recorder.rows[entry].status == "canceled"
    assert env.cid("target") not in env.venue.orders


@pytest.mark.asyncio
async def test_newer_plan_version_supersedes_entry_but_exits_continue():
    env = Env(batch_payload(plan()))
    await env.run()  # v4: filled entry, resting target
    target = env.cid("target")
    assert env.recorder.rows[target].status == "accepted"

    env.venue.ask, env.venue.bid = D("99"), D("98.8")
    env.payloads.append(
        batch_payload(plan(plan_id=21, version=5, batch_id=4), batch_id=4)
    )
    await env.run()
    # v5 enters; v4's target keeps resting and is not cancelled
    assert env.cid("entry", plan_id=21, version=5) in env.venue.sent
    assert env.venue.cancels == []
    assert env.recorder.rows[target].status == "accepted"


@pytest.mark.asyncio
async def test_superseded_version_gets_no_new_entry():
    env = Env(batch_payload(plan(plan_id=21, version=5)))
    env.recorder = FakeRecorder()
    await env.run()
    sent = list(env.venue.sent)
    assert env.cid("entry", plan_id=21, version=5) in sent
    # a journal-less v4 would have been the older version; it is not in the batch
    assert env.cid("entry") not in sent


@pytest.mark.asyncio
async def test_new_version_cancels_a_working_old_entry_and_blocks_its_target():
    env = Env(batch_payload(plan()))
    env.venue.auto_fill = False
    await env.run()
    old_entry = env.cid("entry")
    env.payloads.append(
        batch_payload(plan(plan_id=21, version=5, batch_id=4), batch_id=4)
    )
    await env.run()
    assert old_entry in env.venue.cancels
    assert env.recorder.rows[old_entry].status == "canceled"


@pytest.mark.asyncio
async def test_per_run_new_entry_cap():
    plans = [
        plan(plan_id=100 + i, symbol=f"C{i}USDT", scoring_rank=i) for i in range(8)
    ]
    env = Env(batch_payload(*plans))
    report = await env.run()
    entries = [c for c in env.venue.sent if "-e0-" in c]
    assert len(entries) == LOCKED_LIMITS["max_new_entries_per_run"] == 5
    assert report["entries_started"] == 5
    # ranked first: C0..C4 won the budget
    assert {env.venue.orders[c]["symbol"] for c in entries} == {
        f"C{i}USDT" for i in range(5)
    }
    assert any(
        d["reason"] == "entry_budget_exhausted" for d in decisions(report, "hold")
    )


@pytest.mark.asyncio
async def test_preflight_refusal_leaves_the_leg_planned_then_resumes():
    env = Env(batch_payload(plan()))
    env.venue.balances["USDT"] = D("1")
    report = await env.run()
    entry = env.cid("entry")
    assert env.venue.sent == []
    assert env.recorder.rows[entry].status == "planned"
    assert (
        decisions(report, "preflight_refused")[0]["reason"]
        == "insufficient_quote_balance"
    )

    env.venue.balances["USDT"] = D("100000")
    await env.run()
    assert env.venue.sent[0] == entry and env.venue.sent.count(entry) == 1


@pytest.mark.asyncio
async def test_dry_run_writes_nothing_and_prints_decisions():
    env = Env(batch_payload(plan()))
    report = await env.run(confirm=False)
    assert env.recorder.writes == 0 and env.recorder.rows == {}
    assert env.venue.sent == [] and env.venue.cancels == []
    assert env.recorder.lock_depth == 0
    (placed,) = decisions(report, "would_place")
    assert (
        placed["leg"] == "entry" and placed["price"] == "100" and placed["qty"] == "2"
    )
    assert report["mode"] == "dry_run"


@pytest.mark.asyncio
async def test_dry_run_on_an_open_episode_does_not_cancel_or_send():
    env = Env(batch_payload(plan()))
    await env.run()
    sent, writes = list(env.venue.sent), env.recorder.writes
    env.venue.ask, env.venue.bid = D("94.5"), D("94")
    report = await env.run(confirm=False)
    assert env.venue.sent == sent and env.venue.cancels == []
    assert env.recorder.writes == writes
    assert [d["decision"] for d in report["decisions"]] == ["cancel"]
    assert report["decisions"][0]["executed"] is False


@pytest.mark.asyncio
async def test_gate_off_refuses_before_any_read(monkeypatch):
    monkeypatch.delenv(GATE_ENV)
    env = Env(batch_payload(plan()))
    with pytest.raises(ValueError, match=GATE_ENV):
        await env.run()
    assert env.reads == 0 and env.adapter.quote_calls == 0


def test_executor_needs_exactly_one_mode():
    env = Env()
    for confirm, dry in ((True, True), (False, False)):
        with pytest.raises(ValueError):
            Executor(
                adapter=env.adapter,
                recorder=env.recorder,
                read_plans=env.read_plans,
                confirm=confirm,
                dry_run=dry,
            )


@pytest.mark.asyncio
async def test_rate_limit_aborts_the_run_after_marking_the_leg_uncertain():
    env = Env(batch_payload(plan()))
    response = httpx.Response(429, request=httpx.Request("POST", "https://x"))
    env.venue.fail_next_place = httpx.HTTPStatusError(
        "limited", request=response.request, response=response
    )
    with pytest.raises(RunAborted):
        await env.run()
    assert env.recorder.rows[env.cid("entry")].status == "uncertain"


def test_plan_views_reads_a_v2_payload():
    (view,) = runner_module.plan_views(batch_payload(plan()))
    assert (view.plan_id, view.version, view.symbol) == (11, 4, "ETHUSDT")
    assert view.price_lower == D("100") and view.target_price == D("110")
    assert runner_module.plan_views(None) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_status", ["filled", "planned", "planned_with_untagged_fill"]
)
async def test_binance_cli_manages_legacy_tagged_position_without_reentering(
    monkeypatch,
    initial_status,
):
    from app.services.level_plan_mock_executor.journal import leg_intent
    from scripts import level_plan_mock_executor as cli

    common = plan()
    env = Env(batch_payload(common))
    intent = leg_intent(
        venue="binance_spot_demo",
        account_ref=env.adapter.account_ref,
        plan=common,
        leg="entry",
        seq=0,
        side="buy",
        qty=D(2),
        price=D(100),
        recorded_at=NOW,
        arm="old_arm",
    )
    await env.recorder.record(intent)
    if initial_status == "filled":
        await env.recorder.claim(intent.client_order_id)
        await env.recorder.update(
            intent.client_order_id,
            status="filled",
            opened_at=NOW,
            entry_price=D(100),
            meta={"filled_qty": "2", "net_qty": "2"},
        )
        env.venue.balances["ETH"] = D(2)

    if initial_status == "planned_with_untagged_fill":
        from dataclasses import replace

        await env.recorder.record(
            replace(
                intent,
                client_order_id=env.cid("entry"),
                meta={k: v for k, v in intent.meta.items() if k != "arm"},
            )
        )
        await env.recorder.claim(env.cid("entry"))
        await env.recorder.update(
            env.cid("entry"),
            status="filled",
            opened_at=NOW,
            entry_price=D(100),
            meta={"filled_qty": "2", "net_qty": "2"},
        )
        env.venue.balances["ETH"] = D(2)

    async def build(**kwargs):
        return env.adapter

    monkeypatch.setattr(
        cli, "Executor", lambda **kwargs: Executor(clock=lambda: NOW, **kwargs)
    )
    monkeypatch.setattr(cli, "build_binance_spot_adapter", build)
    monkeypatch.setattr(cli, "read_binance_plans", env.read_plans)
    monkeypatch.setattr(cli, "MockStrategyRecorder", lambda: env.recorder)
    result = await cli.run(confirm=True)
    expected_target = client_order_id(
        "binance_spot_demo", 11, 4, "target", 0, "old_arm"
    )
    if initial_status == "planned":
        assert result["entries_started"] == 1
        assert env.venue.sent == [env.cid("entry"), env.cid("target")]
    elif initial_status == "planned_with_untagged_fill":
        assert result["entries_started"] == 0
        assert env.venue.sent == [env.cid("target")]
        assert env.recorder.rows[intent.client_order_id].status == "planned"
    else:
        assert result["entries_started"] == 0
        assert env.venue.sent == [expected_target]


@pytest.mark.asyncio
async def test_level_plan_mock_loop_runs_once_body_twice_and_rereads_gate(
    monkeypatch,
):
    from scripts import level_plan_mock_executor as cli

    monkeypatch.setenv(GATE_ENV, "true")
    stop = asyncio.Event()
    calls = []

    async def once(**kwargs):
        calls.append(kwargs)
        assert os.environ[GATE_ENV] == "true"
        if len(calls) == 2:
            monkeypatch.setenv(GATE_ENV, "false")
        return {"errors": []}

    async def next_tick(_stop, _interval):
        return False

    monkeypatch.setattr(cli, "run", once)
    monkeypatch.setattr(cli, "_wait_for_next_boundary", next_tick)
    result = await cli.run_loop(
        confirm=True,
        venue="binance_spot_demo",
        arm="both",
        interval=60,
        stop=stop,
    )
    assert result == 0
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_level_plan_mock_loop_retries_after_transient_db_error(
    monkeypatch, capsys
):
    from scripts import level_plan_mock_executor as cli

    monkeypatch.setenv(GATE_ENV, "true")
    stop = asyncio.Event()
    calls = 0

    async def once(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient database connection failure")
        monkeypatch.setenv(GATE_ENV, "false")
        return {"errors": []}

    async def next_tick(_stop, _interval):
        return False

    monkeypatch.setattr(cli, "run", once)
    monkeypatch.setattr(cli, "_wait_for_next_boundary", next_tick)
    await cli.run_loop(
        confirm=True,
        venue="binance_spot_demo",
        arm="both",
        interval=60,
        stop=stop,
    )
    assert calls == 2
    assert '"error": "OSError"' in capsys.readouterr().err


@pytest.mark.asyncio
async def test_level_plan_mock_loop_propagates_run_aborted(monkeypatch):
    from scripts import level_plan_mock_executor as cli

    monkeypatch.setenv(GATE_ENV, "true")
    stop = asyncio.Event()

    async def aborted(**_kwargs):
        raise RunAborted("rate limited")

    monkeypatch.setattr(cli, "run", aborted)
    with pytest.raises(RunAborted):
        await cli.run_loop(
            confirm=True,
            venue="binance_spot_demo",
            arm="both",
            interval=60,
            stop=stop,
        )


def test_level_plan_mock_loop_run_aborted_exits_two(monkeypatch):
    from scripts import level_plan_mock_executor as cli

    monkeypatch.setenv(GATE_ENV, "true")

    async def aborted(**_kwargs):
        raise RunAborted("rate limited")

    monkeypatch.setattr(cli, "run", aborted)
    assert cli.main(["--venue", "binance_spot_demo", "--loop"]) == 2


@pytest.mark.asyncio
async def test_level_plan_mock_loop_sigterm_waits_for_iteration_boundary(monkeypatch):
    from scripts import level_plan_mock_executor as cli

    monkeypatch.setenv(GATE_ENV, "true")
    stop = asyncio.Event()
    completed = False
    calls = 0

    async def once(**_kwargs):
        nonlocal completed, calls
        calls += 1
        stop.set()  # SIGTERM arrives while this iteration is in flight.
        await asyncio.sleep(0)
        completed = True
        return {"errors": []}

    async def next_tick(_stop, _interval):
        return stop.is_set()

    monkeypatch.setattr(cli, "run", once)
    monkeypatch.setattr(cli, "_wait_for_next_boundary", next_tick)
    assert (
        await cli.run_loop(
            confirm=True,
            venue="binance_spot_demo",
            arm="both",
            interval=60,
            stop=stop,
        )
        == 0
    )
    assert completed
    assert calls == 1


@pytest.mark.asyncio
async def test_level_plan_mock_loop_skips_alpaca_outside_et_window(monkeypatch):
    from scripts import level_plan_mock_executor as cli

    monkeypatch.setenv(GATE_ENV, "true")
    stop = asyncio.Event()
    monkeypatch.setattr(cli, "_alpaca_is_open", lambda: False)

    async def unexpected_run(**_kwargs):
        pytest.fail("outside-window Alpaca loop must not call the once body")

    async def next_tick(_stop, _interval):
        stop.set()
        return True

    monkeypatch.setattr(cli, "run", unexpected_run)
    monkeypatch.setattr(cli, "_wait_for_next_boundary", next_tick)
    assert (
        await cli.run_loop(
            confirm=True,
            venue="alpaca_paper",
            arm="both",
            interval=60,
            stop=stop,
        )
        == 0
    )
