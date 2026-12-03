"""The executor over the Alpaca paper adapter and a fake paper account (hk 8212)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.config import settings
from app.services.brokers.alpaca.exceptions import AlpacaPaperRequestError
from app.services.level_plan_mock_executor import runner as runner_module
from app.services.level_plan_mock_executor.constants import GATE_ENV
from app.services.level_plan_mock_executor.core import order_style
from app.services.level_plan_mock_executor.journal import client_order_id
from app.services.level_plan_mock_executor.runner import Executor, RunAborted

from .alpaca_helpers import (
    EARLY,
    LATE,
    NIGHT,
    POST,
    PRE,
    REGULAR,
    AlpacaFake,
    AlpacaRecorder,
    D,
    make_adapter,
    us_payload,
    us_plan,
)

pytestmark = pytest.mark.unit

VENUE = "alpaca_paper"


class Env:
    def __init__(self, *payloads, now=PRE, arm=None, **fake):
        self.fake = AlpacaFake(now=now, **fake)
        self.recorder = AlpacaRecorder()
        self.payloads = list(payloads)
        self.adapter = make_adapter(self.fake, lambda: self.fake.now)
        self.arm = arm

    async def read_plans(self):
        return self.payloads[-1] if self.payloads else None

    def executor(self, *, confirm=True, arm="env") -> Executor:
        return Executor(
            adapter=self.adapter,
            recorder=self.recorder,
            read_plans=self.read_plans,
            confirm=confirm,
            dry_run=not confirm,
            clock=lambda: self.fake.now,
            arm=self.arm if arm == "env" else arm,
        )

    async def run(self, **kwargs) -> dict:
        return await self.executor(**kwargs).run()

    def cid(self, leg, seq=0, *, plan_id=11, version=4, arm=None, account=None):
        # Alpaca client ids are bound to the paper account's journal reference
        ref = self.adapter.account_ref if account is None else account
        return client_order_id(VENUE, plan_id, version, leg, seq, arm, ref)


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setenv(GATE_ENV, "true")
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)


def decisions(report, kind):
    return [d for d in report["decisions"] if d["decision"] == kind]


def test_order_style_hash_vectors():
    # SHA-256 first bytes for UTF-8 us|AAPL|4 and us|AAPL|5 are c4 and f9.
    assert order_style("us", "AAPL", 4) == "passive"
    assert order_style("us", "AAPL", 5) == "marketable"


@pytest.mark.asyncio
async def test_marketable_waits_above_cap_then_enters_at_cap():
    env = Env(us_payload(us_plan(version=5)), ask="101.01")
    skipped = await env.run()
    assert any(d["reason"] == "ask_above_cap" for d in decisions(skipped, "hold"))
    assert not env.recorder.rows
    assert not env.fake.submitted

    env.fake.ask = D("101")
    await env.run()
    cid = env.cid("entry", version=5)
    buy = next(order for order in env.fake.submitted if order.client_order_id == cid)
    assert (buy.limit_price, buy.qty) == (D("101"), D("2"))
    assert env.recorder.rows[cid].meta["order_style"] == "marketable"


@pytest.mark.asyncio
async def test_marketable_planned_resume_uses_current_ask_and_same_client_id():
    env = Env(us_payload(us_plan(version=5)), ask="100.25")
    env.fake.buying_power = D(0)
    await env.run()
    cid = env.cid("entry", version=5)
    row = env.recorder.rows[cid]
    assert row.status == "planned"
    assert D(row.meta["limit_price"]) == D("100.25")

    env.fake.ask = D("101.01")
    assert any(
        d["reason"] == "ask_above_cap" for d in decisions(await env.run(), "hold")
    )
    assert not env.fake.submitted
    assert row.status == "planned"

    env.fake.buying_power = D(100000)
    env.fake.ask = D("100.50")
    result = await env.run()
    assert result["errors"] == []
    buy = next(order for order in env.fake.submitted if order.side == "buy")
    assert (buy.client_order_id, buy.limit_price) == (cid, D("100.50"))
    assert D(row.meta["limit_price"]) == buy.limit_price
    assert row.opened_at is not None


@pytest.mark.asyncio
async def test_premarket_entry_is_an_extended_hours_limit_then_target_after_fill():
    env = Env(us_payload(us_plan()))
    report = await env.run()

    entry, target = env.cid("entry"), env.cid("target")
    assert [r.client_order_id for r in env.fake.submitted] == [entry, target]
    assert report["errors"] == [] and report["entries_started"] == 1

    buy, sell = env.fake.submitted
    assert (buy.side, buy.type, buy.time_in_force) == ("buy", "limit", "day")
    assert buy.extended_hours is True and buy.limit_price == D("100")
    assert buy.qty == D("2")  # whole shares
    # the target rests GTC and is not an extended-hours order: a DAY target would be
    # cancelled at the close and the one-target-per-episode rule never re-arms it
    assert (sell.side, sell.time_in_force, sell.extended_hours) == ("sell", "gtc", None)
    # the target sells exactly what the venue proved filled, at the plan target
    assert (sell.qty, sell.limit_price) == (D("2"), D("110.00"))

    e, t = env.recorder.rows[entry], env.recorder.rows[target]
    assert (e.status, e.meta["filled_qty"], e.venue) == ("filled", "2", VENUE)
    assert e.strategy_id == "level_plan.level-plan-v2-rule-1"
    assert (t.status, t.side) == ("accepted", "sell")
    assert e.account_ref == "alpaca_paper:test"


@pytest.mark.asyncio
async def test_regular_session_orders_carry_no_extended_hours_flag():
    env = Env(us_payload(us_plan("us_regular")), now=REGULAR)
    await env.run()
    assert env.fake.submitted and all(
        r.extended_hours is None for r in env.fake.submitted
    )


@pytest.mark.asyncio
async def test_after_hours_plan_sends_extended_hours_limits():
    env = Env(
        us_payload(us_plan("us_post", expiry=POST + timedelta(hours=2))), now=POST
    )
    await env.run()
    assert env.fake.submitted[0].extended_hours is True


@pytest.mark.asyncio
async def test_plan_quantity_is_floored_to_whole_shares():
    env = Env(us_payload(us_plan(quantity=D("2.9"))))
    await env.run()
    assert env.fake.submitted[0].qty == D("2")


@pytest.mark.asyncio
async def test_plan_below_one_whole_share_is_skipped_not_rounded_up():
    env = Env(us_payload(us_plan(quantity=D("0.6"))))
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "skip")[0]["reason"] == "below_venue_minimum"


@pytest.mark.asyncio
async def test_entry_notional_cap_is_the_shared_locked_limit():
    env = Env(us_payload(us_plan(quantity=D("11"))))  # 100 * 11 > 1000
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "hold")[0]["reason"] == "notional_cap"


@pytest.mark.asyncio
async def test_replay_never_sends_twice():
    env = Env(us_payload(us_plan()))
    await env.run()
    sent = [r.client_order_id for r in env.fake.submitted]
    again = await env.run()
    assert [r.client_order_id for r in env.fake.submitted] == sent
    assert again["entries_started"] == 0 and again["errors"] == []


@pytest.mark.asyncio
async def test_planned_leg_replays_under_the_same_id_after_a_gate_refusal(monkeypatch):
    env = Env(us_payload(us_plan()))
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", False)
    refused = await env.run()
    assert env.fake.submitted == []  # refused before any POST
    assert decisions(refused, "preflight_refused")[0]["reason"] == (
        "alpaca_paper_gates_off"
    )
    assert env.recorder.rows[env.cid("entry")].status == "planned"

    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)
    await env.run()
    assert [r.client_order_id for r in env.fake.submitted][0] == env.cid("entry")
    assert len(env.recorder.rows) == 2  # entry + target; no second entry row


@pytest.mark.asyncio
async def test_uncertain_send_is_not_resent_and_404_closes_it_once():
    env = Env(us_payload(us_plan()))
    env.fake.fail_submit = ValueError("timeout after write")
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "uncertain")

    # the next pass finds no such client order id (HTTP 404): rejected, zero fill
    again = await env.run()
    row = env.recorder.rows[env.cid("entry")]
    assert env.fake.submitted == [] and again["entries_started"] == 0
    assert (row.status, row.meta["no_order_proven"]) == ("rejected", True)


@pytest.mark.asyncio
async def test_uncertain_send_that_landed_is_bound_by_evidence_not_resent():
    env = Env(us_payload(us_plan()))
    env.fake.auto_fill = False  # the order rests
    original = env.fake.submit_order

    async def landed_then_failed(request):
        await original(request)
        raise ValueError("response lost")

    env.fake.submit_order = landed_then_failed
    await env.run()
    assert len(env.fake.submitted) == 1
    row = env.recorder.rows[env.cid("entry")]
    assert (row.status, row.broker_order_id) == ("accepted", "ord-1")


@pytest.mark.asyncio
async def test_rate_limit_aborts_the_run_and_leaves_the_leg_uncertain():
    env = Env(us_payload(us_plan()))
    env.fake.fail_submit = AlpacaPaperRequestError("HTTP 429", status_code=429)
    with pytest.raises(RunAborted, match="place_http_429"):
        await env.run()
    assert env.recorder.rows[env.cid("entry")].status == "uncertain"


@pytest.mark.asyncio
async def test_quote_outside_the_plan_session_never_starts_an_order():
    env = Env(us_payload(us_plan("us_pre")), now=REGULAR)  # plan is pre, quote regular
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "hold")[0]["reason"] == "quote_other_session"


@pytest.mark.asyncio
async def test_closed_market_never_starts_an_order():
    env = Env(us_payload(us_plan(expiry=NIGHT + timedelta(hours=9))), now=NIGHT)
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "hold")[0]["reason"] == "quote_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [EARLY, LATE])
async def test_outside_iex_feed_hours_no_entry_or_stop_can_start(now):
    # 07:00 ET (pre-market) and 18:00 ET (after-hours) are open sessions with no
    # IEX quote: nothing quote-driven may start, whatever the book "would" say.
    session = "us_pre" if now == EARLY else "us_post"
    env = Env(us_payload(us_plan(session, expiry=now + timedelta(hours=1))), now=now)
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "hold")[0]["reason"] == "quote_unavailable"


@pytest.mark.asyncio
async def test_a_rate_limit_in_preflight_aborts_before_the_next_candidate():
    msft = us_plan(symbol="MSFT", plan_id=12, version=2, scoring_rank=2)
    env = Env(us_payload(us_plan(), msft))

    async def limited():
        env.fake.account_calls += 1
        raise AlpacaPaperRequestError("HTTP 429", status_code=429)

    env.fake.account_calls = 0
    env.fake.get_account = limited
    with pytest.raises(RunAborted, match="preflight_http_429"):
        await env.run()
    assert env.fake.account_calls == 1  # the second candidate was never tried
    assert env.fake.submitted == []
    # the pre-claim row stays planned and resumes under the same id later
    assert env.recorder.rows[env.cid("entry")].status == "planned"


@pytest.mark.asyncio
async def test_a_rate_limit_in_reconcile_or_cancel_aborts_the_run():
    env = Env(us_payload(us_plan()))
    env.fake.auto_fill = False
    await env.run()  # entry rests
    entry = env.cid("entry")

    async def limited(*args, **kwargs):
        raise AlpacaPaperRequestError("HTTP 429", status_code=429)

    env.fake.get_order_by_client_order_id = limited
    with pytest.raises(RunAborted, match="http_429"):
        await env.run()
    assert env.recorder.rows[entry].status == "accepted"  # journal untouched

    env2 = Env(us_payload(us_plan("us_regular")), now=REGULAR)
    env2.fake.auto_fill = False
    await env2.run()
    env2.fake.now = REGULAR + timedelta(hours=7)  # expired: the entry is cancelled
    env2.fake.cancel_error = AlpacaPaperRequestError("HTTP 429", status_code=429)
    with pytest.raises(RunAborted, match="cancel_http_429"):
        await env2.run()


@pytest.mark.asyncio
async def test_a_rotated_account_never_reuses_the_old_accounts_planned_leg(monkeypatch):
    env = Env(us_payload(us_plan()))
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", False)
    await env.run()  # account A: refused pre-claim, the entry row stays planned
    old = env.cid("entry")
    assert env.recorder.rows[old].status == "planned"
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)

    env.adapter.account_ref = "alpaca_paper:other-account"  # the paper account rotated
    await env.run()
    new = env.cid("entry")
    assert new != old
    # B sends its own order under its own id; A's row is untouched
    assert [r.client_order_id for r in env.fake.submitted][0] == new
    assert env.recorder.rows[old].status == "planned"
    assert env.recorder.rows[old].account_ref == "alpaca_paper:test"
    assert env.recorder.rows[new].account_ref == "alpaca_paper:other-account"


@pytest.mark.asyncio
async def test_a_foreign_row_under_our_id_is_refused_not_claimed():
    env = Env(us_payload(us_plan()))
    other = Env(us_payload(us_plan()))
    other.recorder = env.recorder
    # craft a collision: a row journaled for another account under OUR client id
    from app.services.level_plan_mock_executor.journal import leg_intent

    intent = leg_intent(
        venue=VENUE,
        account_ref="alpaca_paper:other-account",
        plan=us_plan(),
        leg="entry",
        seq=0,
        side="buy",
        qty=D("2"),
        price=D("100"),
        recorded_at=PRE,
    )
    object.__setattr__(intent, "client_order_id", env.cid("entry"))
    await env.recorder.record(intent)
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "skip")[0]["reason"] == "journal_row_other_account"
    assert env.recorder.rows[env.cid("entry")].status == "planned"


@pytest.mark.asyncio
async def test_stale_quote_never_starts_an_order():
    env = Env(us_payload(us_plan()))
    env.fake.quote_time = PRE - timedelta(seconds=30)
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "hold")[0]["reason"] == "quote_stale"


@pytest.mark.asyncio
async def test_ask_above_the_buy_limit_waits():
    env = Env(us_payload(us_plan()), ask="100.5")
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "hold")[0]["reason"] == "ask_above_buy_limit"


@pytest.mark.asyncio
async def test_stop_cancels_the_target_then_sells_the_proven_position():
    env = Env(us_payload(us_plan()))
    await env.run()
    target = env.cid("target")
    assert env.recorder.rows[target].status == "accepted"

    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    await env.run()
    assert env.fake.cancels == [target]
    assert env.recorder.rows[target].status == "canceled"
    stop = env.fake.submitted[-1]
    assert (stop.side, stop.limit_price, stop.qty) == ("sell", D("94.00"), D("2"))
    assert stop.extended_hours is True
    assert env.recorder.rows[env.cid("stop")].status == "filled"


@pytest.mark.asyncio
async def test_expiry_cancels_a_working_entry_only():
    env = Env(us_payload(us_plan("us_regular")), now=REGULAR)
    env.fake.auto_fill = False  # the entry rests
    await env.run()
    entry = env.cid("entry")
    assert env.recorder.rows[entry].status == "accepted"
    env.fake.now = REGULAR + timedelta(hours=7)  # past the plan expiry, 18:00 ET
    await env.run()
    assert env.fake.cancels == [entry]
    assert env.recorder.rows[entry].status == "canceled"
    assert len(env.fake.submitted) == 1  # nothing new


@pytest.mark.asyncio
async def test_superseded_version_never_starts_and_cancels_a_working_entry():
    old = us_plan()
    env = Env(us_payload(old))
    env.fake.auto_fill = False  # the entry rests
    await env.run()
    entry = env.cid("entry")
    assert env.recorder.rows[entry].status == "accepted"

    newer = us_plan(plan_id=12, version=5)
    env.payloads.append(us_payload(old, newer, batch_id=4))
    # a symbol carries one plan per batch: only the newer one is listed
    env.payloads[-1]["plans"] = us_payload(newer, batch_id=4)["plans"]
    await env.run()
    assert entry in env.fake.cancels
    assert env.recorder.rows[entry].status == "canceled"
    # the old version starts nothing new; the newer version starts its own entry
    assert [r.client_order_id for r in env.fake.submitted] == [
        entry,
        env.cid("entry", plan_id=12, version=5),
    ]


@pytest.mark.asyncio
async def test_dry_run_reads_decides_and_writes_nothing():
    env = Env(us_payload(us_plan()))
    report = await env.run(confirm=False)
    assert env.fake.submitted == [] and env.recorder.rows == {}
    assert report["mode"] == "dry_run"
    assert decisions(report, "would_place")[0]["price"] == "100"


@pytest.mark.asyncio
async def test_arm_scopes_the_strategy_id_the_client_ids_and_the_journal_view(
    monkeypatch,
):
    batch = us_payload(us_plan())
    batch["scoring_run_id"] = us_plan().scoring_run_id

    async def ranks(payload):
        return {us_plan().symbol: 1}

    monkeypatch.setattr(runner_module, "read_price_ranks", ranks)
    env = Env(batch, arm="price_only")
    await env.run()
    entry = env.cid("entry", arm="price_only")
    row = env.recorder.rows[entry]
    assert row.strategy_id == "level_plan.v1.price_only"
    assert row.meta["arm"] == "price_only"
    assert entry != env.cid("entry")

    # the default arm does not see (or reuse) the other arm's legs
    default = Env(us_payload(us_plan()))
    default.recorder = env.recorder
    default.fake = env.fake
    default.adapter = env.adapter
    await default.run(arm=None)
    assert env.cid("entry") in env.recorder.rows
    assert env.recorder.rows[env.cid("entry")].strategy_id == (
        "level_plan.level-plan-v2-rule-1"
    )


@pytest.mark.asyncio
async def test_only_the_us_market_is_read_never_us_day(monkeypatch):
    seen = []

    async def fake_read(market):
        seen.append(market)

    monkeypatch.setattr(runner_module, "_read_plans", fake_read)
    await runner_module.read_us_plans()
    assert seen == ["us"]


@pytest.mark.asyncio
async def test_a_gtc_target_survives_the_session_rollover_without_a_resend():
    env = Env(us_payload(us_plan(expiry=PRE + timedelta(days=3))))
    await env.run()
    target = env.cid("target")
    assert env.recorder.rows[target].status == "accepted"
    sent = len(env.fake.submitted)

    env.fake.now = PRE + timedelta(days=1)  # next trading session; the order rests
    env.fake.bid, env.fake.ask = D("105"), D("105.5")
    report = await env.run()
    assert len(env.fake.submitted) == sent  # nothing re-sent, nothing cancelled
    assert env.fake.cancels == []
    assert env.recorder.rows[target].status == "accepted"
    assert decisions(report, "hold")[0]["reason"] == "target_working"


@pytest.mark.asyncio
async def test_a_target_is_sent_after_a_fill_even_when_the_session_just_closed():
    env = Env(us_payload(us_plan("us_regular")), now=REGULAR)
    env.fake.auto_fill = True
    original = env.fake.submit_order

    async def clock_moves_after_the_entry(request):
        order = await original(request)
        if request.side == "buy":
            env.fake.now = NIGHT  # 21:00 ET, market closed, before the target goes out
        return order

    env.fake.submit_order = clock_moves_after_the_entry
    await env.run()
    # the target is not quote-driven: it is sent (GTC, queued for the open)
    sells = [r for r in env.fake.submitted if r.side == "sell"]
    assert [(r.time_in_force, r.extended_hours) for r in sells] == [("gtc", None)]


@pytest.mark.asyncio
async def test_a_proven_pre_post_refusal_is_recorded_not_ambiguous_and_a_stop_retries():
    from app.services.mock_strategy.us_broker import PreDispatchRefusal

    env = Env(us_payload(us_plan()))
    await env.run()  # entry filled, target resting
    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    real = env.adapter.place_limit
    calls = {"n": 0}

    async def refuse_the_first_stop(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PreDispatchRefusal("session_changed_since_quote")
        return await real(**kwargs)

    env.adapter.place_limit = refuse_the_first_stop
    report = await env.run()
    first, second = env.cid("stop", 0), env.cid("stop", 1)
    row = env.recorder.rows[first]
    # recorded durably as a zero-fill no-order leg, never left sending/uncertain
    assert (row.status, row.meta["no_order_proven"]) == ("rejected", True)
    assert decisions(report, "pre_dispatch_refused")
    assert second not in env.recorder.rows  # cooldown: one attempt per run
    await env.run()  # the next run retries the latched stop under a fresh indexed id
    assert env.recorder.rows[second].status == "filled"
    assert [r.client_order_id for r in env.fake.submitted if r.side == "sell"][
        -1
    ] == second


@pytest.mark.asyncio
async def test_a_planned_stop_does_not_resume_on_a_stale_quote():
    env = Env(us_payload(us_plan()))
    await env.run()
    target = env.cid("target")
    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    # the stop is journaled but its preflight is refused (account read fails)
    original = env.fake.get_account

    async def limited():
        raise AlpacaPaperRequestError("HTTP 429", status_code=429)

    env.fake.get_account = limited
    with pytest.raises(RunAborted):
        await env.run()
    assert env.recorder.rows[env.cid("stop")].status == "planned"
    env.fake.get_account = original
    env.fake.quote_time = env.fake.now - timedelta(seconds=30)  # only a stale quote now
    sent = len(env.fake.submitted)
    await env.run()
    assert len(env.fake.submitted) == sent  # no stop POST on a 30 s old quote
    assert env.recorder.rows[env.cid("stop")].status == "planned"
    assert env.recorder.rows[target].status in {"canceled", "accepted"}


@pytest.mark.asyncio
async def test_proven_no_post_stop_refusals_never_exhaust_the_stop_budget():
    from app.services.mock_strategy.us_broker import PreDispatchRefusal

    env = Env(us_payload(us_plan()))
    await env.run()  # entry filled, target resting
    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    real = env.adapter.place_limit
    refusals = {"left": 15}  # far past any row cap, and past the three-send budget

    async def refuse(**kwargs):
        if kwargs["side"] == "sell" and refusals["left"] > 0:
            refusals["left"] -= 1
            raise PreDispatchRefusal("outside the IEX quote window")
        return await real(**kwargs)

    env.adapter.place_limit = refuse
    for _ in range(15):  # one refused attempt per run, none ever POSTed
        await env.run()
    stops = [r for r in env.recorder.rows.values() if r.meta.get("leg") == "stop"]
    assert len(stops) == 15 and all(r.meta["no_order_proven"] for r in stops)
    assert [r for r in env.fake.submitted if r.side == "sell"] == [
        r for r in env.fake.submitted if r.side == "sell" and r.time_in_force == "gtc"
    ]  # only the target was ever POSTed
    await env.run()  # a fresh authorized quote: the stop is still recoverable
    last = max(
        stops + [r for r in env.recorder.rows.values() if r.meta.get("leg") == "stop"],
        key=lambda r: r.meta["seq"],
    )
    assert last.status == "filled" and last.meta["seq"] == 15


@pytest.mark.asyncio
async def test_the_stop_trigger_is_journaled_before_the_target_is_cancelled():
    env = Env(us_payload(us_plan()))
    await env.run()
    target = env.cid("target")
    assert not env.recorder.rows[target].meta.get("stop_cancel")
    seen = {}
    real_cancel = env.adapter.cancel

    async def cancel(**kwargs):
        # at the moment the broker cancel is sent the trigger is already persisted
        seen["marker"] = env.recorder.rows[kwargs["client_order_id"]].meta.get(
            "stop_cancel"
        )
        return await real_cancel(**kwargs)

    env.adapter.cancel = cancel
    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    await env.run()
    assert seen["marker"] is True
    assert env.recorder.rows[target].status == "canceled"


@pytest.mark.asyncio
async def test_a_target_retired_on_a_stop_keeps_the_stop_latched_across_a_restart():
    env = Env(us_payload(us_plan()))
    real = env.adapter.send_preflight

    async def refuse_target(symbol, side, qty, price, client_order_id):
        if client_order_id == env.cid("target"):
            return (
                "account_check_failed"  # a pre-claim refusal: the target stays planned
            )
        return await real(symbol, side, qty, price, client_order_id)

    env.adapter.send_preflight = refuse_target
    await env.run()  # entry fills, the target stays planned
    target = env.cid("target")
    assert env.recorder.rows[target].status == "planned"

    # a below-stop bid retires the planned target, and the process dies before any
    # stop row is written (the stop itself is refused too)
    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    await env.run()
    assert env.recorder.rows[target].status == "rejected"
    assert env.recorder.rows[target].meta["retired_reason"] == "stop"
    for key in [k for k, r in env.recorder.rows.items() if r.meta.get("leg") == "stop"]:
        del env.recorder.rows[key]

    # restart with the bid recovered above the stop: still latched, the proven
    # position is sold instead of being left without any exit
    env.adapter.send_preflight = real
    env.fake.bid, env.fake.ask = D("101"), D("101.5")
    await env.run()
    sells = [r for r in env.fake.submitted if r.side == "sell"]
    assert sells and sells[-1].qty == D("2")
    assert env.recorder.rows[env.cid("stop")].status == "filled"


@pytest.mark.asyncio
async def test_cli_both_reads_once_and_sends_one_entry_per_arm_then_replays(
    monkeypatch,
):
    from scripts import level_plan_mock_executor as cli

    common = us_plan()
    batch = us_payload(common)
    batch["scoring_run_id"] = common.scoring_run_id
    env = Env(batch)
    reads = []

    async def read_plans():
        reads.append(batch)
        return batch

    async def read_ranks(payload):
        assert payload is batch
        return {common.symbol: 1}

    async def build(**kwargs):
        return env.adapter

    monkeypatch.setattr(
        cli, "Executor", lambda **kwargs: Executor(clock=lambda: env.fake.now, **kwargs)
    )
    monkeypatch.setattr(cli, "build_alpaca_paper_adapter", build)
    monkeypatch.setattr(cli, "read_us_plans", read_plans)
    monkeypatch.setattr(cli, "MockStrategyRecorder", lambda: env.recorder)
    monkeypatch.setattr(runner_module, "read_price_ranks", read_ranks)

    report = await cli.run(venue=VENUE, confirm=True, arm="both")
    assert reads == [batch]
    assert report["errors"] == []
    assert [
        report["arms"][arm]["entries_started"] for arm in ("full_score", "price_only")
    ] == [1, 1]
    entries = [row for row in env.recorder.rows.values() if row.meta["leg"] == "entry"]
    assert len({row.client_order_id for row in entries}) == 2
    assert {row.strategy_id for row in entries} == {
        "level_plan.v1.full_score",
        "level_plan.v1.price_only",
    }
    assert {row.symbol for row in entries} == {common.symbol}
    assert len(env.fake.submitted) == 4  # both buys and their targets
    assert all(order.side == "buy" for order in env.fake.submitted[:2])

    replay = await cli.run(venue=VENUE, confirm=True, arm="both")
    assert replay["errors"] == []
    assert len(env.fake.submitted) == 4


@pytest.mark.asyncio
async def test_paired_dry_run_uses_each_arms_top_five_from_one_scoring_run(monkeypatch):
    plans = [us_plan(symbol=f"T{i}", scoring_rank=i, plan_id=i) for i in range(1, 7)]
    batch = us_payload(*plans)
    batch["scoring_run_id"] = plans[0].scoring_run_id
    env = Env(batch)

    async def read_ranks(payload):
        return {plan.symbol: 7 - plan.scoring_rank for plan in plans}

    monkeypatch.setattr(runner_module, "read_price_ranks", read_ranks)
    result = await runner_module.run_paired(
        env.executor(confirm=False, arm="full_score"),
        env.executor(confirm=False, arm="price_only"),
    )
    assert result["errors"] == []
    assert [
        decision["symbol"] for decision in result["arms"]["full_score"]["decisions"]
    ] == ["T1", "T2", "T3", "T4", "T5"]
    assert [
        decision["symbol"] for decision in result["arms"]["price_only"]["decisions"]
    ] == ["T6", "T5", "T4", "T3", "T2"]
    assert not env.recorder.rows and not env.fake.submitted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recovery",
    [
        "both_planned",
        "one_filled",
        "reranked_planned",
        "canceled_legacy",
        "filled_legacy",
        "missing_run",
        "missing_price_rank",
    ],
)
async def test_paired_recovery_runs_both_entries_before_a_new_target(
    monkeypatch, recovery
):
    common = us_plan()
    batch = us_payload(common)
    batch["scoring_run_id"] = common.scoring_run_id
    env = Env(batch)

    rank_by_symbol = {common.symbol: 1}
    scoring_available = True

    async def ranks(payload):
        return None if not scoring_available else rank_by_symbol

    monkeypatch.setattr(runner_module, "read_price_ranks", ranks)
    full_id = env.cid("entry", arm="full_score")
    price_id = env.cid("entry", arm="price_only")
    if recovery in {
        "both_planned",
        "reranked_planned",
        "missing_run",
        "missing_price_rank",
    }:
        env.fake.buying_power = D(0)
        await runner_module.run_paired(
            env.executor(arm="full_score"), env.executor(arm="price_only")
        )
        assert [env.recorder.rows[cid].status for cid in (full_id, price_id)] == [
            "planned",
            "planned",
        ]
        env.fake.buying_power = D(100000)
        if recovery == "reranked_planned":
            refreshed = us_plan(scoring_run_id="run-2")
            env.payloads.append({**us_payload(refreshed), "scoring_run_id": "run-2"})
            others = [
                us_plan(symbol=f"T{i}", plan_id=100 + i, scoring_run_id="run-2")
                for i in range(5)
            ]
            env.payloads[-1]["plans"].extend(us_payload(*others)["plans"])
            rank_by_symbol.update({plan.symbol: i + 1 for i, plan in enumerate(others)})
            rank_by_symbol[common.symbol] = 6
        if recovery == "missing_run":
            scoring_available = False
        if recovery == "missing_price_rank":
            rank_by_symbol.clear()
    else:
        # Persist the state of an interrupted pass immediately after one entry.
        await env.executor(arm="full_score")._work(common, {}, passes=1)
        assert env.recorder.rows[full_id].status == "filled"
        if recovery in {"canceled_legacy", "filled_legacy"}:
            from app.services.level_plan_mock_executor.journal import leg_intent

            legacy = await env.recorder.record(
                leg_intent(
                    venue=VENUE,
                    account_ref=env.adapter.account_ref,
                    plan=common,
                    leg="entry",
                    seq=0,
                    side="buy",
                    qty=D(2),
                    price=D(100),
                    recorded_at=env.fake.now,
                    bind_account=True,
                    arm="trial" if recovery == "filled_legacy" else None,
                )
            )
            await env.recorder.claim(legacy.client_order_id)
            if recovery == "filled_legacy":
                await env.recorder.update(
                    legacy.client_order_id,
                    status="filled",
                    entry_price=D(100),
                    opened_at=env.fake.now,
                    meta={"filled_qty": "2", "net_qty": "2"},
                )
                env.fake.positions[common.symbol] += D(2)
            else:
                await env.recorder.update(legacy.client_order_id, status="canceled")

    report = await runner_module.run_paired(
        env.executor(arm="full_score"), env.executor(arm="price_only")
    )
    if recovery in {"missing_run", "missing_price_rank"}:
        assert env.recorder.rows[price_id].status == "planned"
        assert any(
            decision.get("reason") == "scoring_rank_unavailable"
            for decision in report["arms"]["price_only"]["decisions"]
        )
        if recovery == "missing_run":
            assert env.recorder.rows[full_id].status == "planned"
            assert not env.fake.submitted
        return
    common_orders = [
        order for order in env.fake.submitted if order.symbol == common.symbol
    ]
    assert [order.client_order_id for order in common_orders[:2]] == [full_id, price_id]
    assert len(common_orders) == (5 if recovery == "filled_legacy" else 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_arm", [None, "trial"])
async def test_full_score_keeps_both_historical_positions_separate(legacy_arm):
    import hashlib

    from app.services.level_plan_mock_executor.journal import leg_intent

    common = us_plan()
    batch = us_payload(common)
    batch["scoring_run_id"] = common.scoring_run_id
    env = Env(batch)
    text = f"level-plan-mock|{VENUE}|11|4|entry|0|arm=full_score|account={env.adapter.account_ref}"
    labelled_id = "lpm-e0-" + hashlib.sha256(text.encode()).hexdigest()[:22]
    from dataclasses import replace

    for arm, cid in [
        (legacy_arm, env.cid("entry", arm=legacy_arm)),
        ("full_score", labelled_id),
    ]:
        intent = leg_intent(
            venue=VENUE,
            account_ref=env.adapter.account_ref,
            plan=common,
            leg="entry",
            seq=0,
            side="buy",
            qty=D(2),
            price=D(100),
            recorded_at=env.fake.now,
            arm=arm,
            bind_account=True,
        )
        await env.recorder.record(replace(intent, client_order_id=cid))
        await env.recorder.claim(cid)
        await env.recorder.update(
            cid,
            status="filled",
            entry_price=D(100),
            opened_at=env.fake.now,
            meta={"filled_qty": "2", "net_qty": "2"},
        )
    env.fake.positions[common.symbol] = D(4)
    result = await env.run(arm="full_score")
    assert result["errors"] == []
    assert result["entries_started"] == 0
    assert len(env.fake.submitted) == 2
    assert all(order.side == "sell" for order in env.fake.submitted)
    assert len({order.client_order_id for order in env.fake.submitted}) == 2


@pytest.mark.asyncio
async def test_terminal_peer_does_not_delay_target_past_unrelated_abort(monkeypatch):
    from app.services.level_plan_mock_executor.journal import leg_intent

    common = us_plan()
    other = us_plan(symbol="OTHER", plan_id=15, scoring_rank=None)
    batch = {**us_payload(common, other), "scoring_run_id": common.scoring_run_id}
    env = Env(batch)

    async def ranks(payload):
        return {common.symbol: 1, other.symbol: 2}

    monkeypatch.setattr(runner_module, "read_price_ranks", ranks)
    await env.executor(arm="full_score")._work(common, {}, passes=1)
    peer = await env.recorder.record(
        leg_intent(
            venue=VENUE,
            account_ref=env.adapter.account_ref,
            plan=common,
            leg="entry",
            seq=0,
            side="buy",
            qty=D(2),
            price=D(100),
            recorded_at=env.fake.now,
            bind_account=True,
            arm="price_only",
        )
    )
    await env.recorder.claim(peer.client_order_id)
    await env.recorder.update(peer.client_order_id, status="rejected")
    original_quote = env.adapter.quote

    async def quote(symbol):
        if symbol == other.symbol:
            raise AlpacaPaperRequestError("HTTP 429", status_code=429)
        return await original_quote(symbol)

    monkeypatch.setattr(env.adapter, "quote", quote)
    with pytest.raises(RunAborted):
        await runner_module.run_paired(
            env.executor(arm="full_score"), env.executor(arm="price_only")
        )
    assert [order.side for order in env.fake.submitted] == ["buy", "sell"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["full_score", "price_only"])
async def test_rollout_adopts_legacy_planned_entry_for_the_entire_report(
    monkeypatch, arm
):
    from dataclasses import replace

    from app.services.level_plan_mock_executor.journal import leg_intent
    from scripts.level_plan_arm_report import summarize

    common = us_plan()
    batch = {**us_payload(common), "scoring_run_id": common.scoring_run_id}
    env = Env(batch)
    legacy_strategy = f"level_plan.{common.rule_version}.{arm}"
    intent = leg_intent(
        venue=VENUE,
        account_ref=env.adapter.account_ref,
        plan=common,
        leg="entry",
        seq=0,
        side="buy",
        qty=D(2),
        price=D(100),
        recorded_at=env.fake.now,
        arm=arm,
        bind_account=True,
    )
    await env.recorder.record(replace(intent, strategy_id=legacy_strategy))

    async def ranks(payload):
        return {common.symbol: 1}

    monkeypatch.setattr(runner_module, "read_price_ranks", ranks)
    env.fake.buying_power = D(0)
    await env.run(arm=arm)
    assert not env.recorder.rows[intent.client_order_id].meta.get("comparison_adopted")
    env.fake.buying_power = D(100000)
    await env.run(arm=arm)
    start, end = env.fake.now, env.fake.now + timedelta(hours=1)

    def metrics():
        return summarize(env.recorder.rows.values(), venue=VENUE, start=start, end=end)[
            "arms"
        ][arm]

    assert env.recorder.rows[intent.client_order_id].strategy_id == legacy_strategy
    assert metrics()["entries"] == 1
    assert metrics()["open_positions"] == 1
    env.fake.fill(env.cid("target", arm=arm))
    await env.run(arm=arm)
    assert metrics()["closed_round_trips"] == 1
    assert metrics()["open_positions"] == 0
    assert D(metrics()["net_pnl"]) == D("19.79")
