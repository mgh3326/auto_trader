"""The executor over the Alpaca paper adapter and a fake paper account (hk 8212)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.config import settings
from app.services.brokers.alpaca.exceptions import AlpacaPaperRequestError
from app.services.level_plan_mock_executor import runner as runner_module
from app.services.level_plan_mock_executor.constants import GATE_ENV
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
async def test_arm_scopes_the_strategy_id_the_client_ids_and_the_journal_view():
    env = Env(us_payload(us_plan()), arm="price_only")
    await env.run()
    entry = env.cid("entry", arm="price_only")
    row = env.recorder.rows[entry]
    assert row.strategy_id == "level_plan.level-plan-v2-rule-1.price_only"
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


def other_executor_row(**over):
    from types import SimpleNamespace

    base = {
        "strategy_id": "rob1474.us.relative_volatility_20.h5.v1",
        "venue": VENUE,
        "account_ref": "alpaca_paper:test",
        "episode_id": "ep-1",
        "symbol": "AAPL",
        "side": "short",
        "qty": D("2"),
        "client_order_id": "r1474-short-1",
        "broker_order_id": "ord-x",
        "status": "filled",
        "meta": {},
    }
    return SimpleNamespace(**{**base, **over})


@pytest.mark.asyncio
async def test_a_buy_never_covers_a_filled_rob1474_short_in_the_shared_journal():
    # sequential runs under the account lock: the short is filled and journaled, no
    # order is resting, and the account position is never read (ESC 742990 B)
    env = Env(us_payload(us_plan()))
    short = other_executor_row()
    env.recorder.rows[short.client_order_id] = short
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "preflight_refused")[0]["reason"] == (
        "opposite_journal_exposure"
    )
    assert env.recorder.rows[env.cid("entry")].status == "planned"
    assert env.fake.position_reads == 0

    short.status = "closed"  # the cover finished: the entry resumes under the same id
    await env.run()
    assert [r.client_order_id for r in env.fake.submitted][0] == env.cid("entry")


@pytest.mark.asyncio
async def test_an_unresolved_foreign_sell_blocks_a_buy_but_our_own_sells_do_not():
    env = Env(us_payload(us_plan()))
    env.recorder.rows["r1474-x"] = other_executor_row(
        side="sell", status="uncertain", client_order_id="r1474-x"
    )
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "preflight_refused")[0]["reason"] == (
        "opposite_journal_unresolved"
    )
    env.recorder.rows["r1474-x"].status = "closed"
    await env.run()  # entry fills, our own target/stop rows (side sell) never block
    assert env.recorder.rows[env.cid("entry")].status == "filled"
    assert env.recorder.rows[env.cid("target")].side == "sell"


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
async def test_a_buy_never_covers_a_short_that_survives_a_ticker_change():
    # ROB-1474 keeps the OLD ticker on the short entry and journals the verified
    # replacement on its cover leg; the buy of the NEW ticker must still see the short
    env = Env(us_payload(us_plan(symbol="AAPL")))
    short = other_executor_row(symbol="FB", client_order_id="r1474-short-fb")
    cover = other_executor_row(
        symbol="FB",
        side="cover",
        status="planned",
        client_order_id="r1474-cover-fb",
        meta={"symbol_change": {"from": "FB", "to": "AAPL"}},
    )
    env.recorder.rows[short.client_order_id] = short
    env.recorder.rows[cover.client_order_id] = cover
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "preflight_refused")[0]["reason"] == (
        "opposite_journal_exposure"
    )
    short.status = "closed"
    await env.run()
    assert env.fake.submitted  # once the short is closed the entry goes out


@pytest.mark.asyncio
async def test_a_stop_at_the_iex_cutoff_stays_planned_instead_of_burning_an_attempt():
    from datetime import UTC, datetime

    env = Env(
        us_payload(us_plan("us_post", expiry=POST + timedelta(hours=3))), now=POST
    )
    await env.run()  # entry fills at 16:30 ET, target rests
    env.fake.bid, env.fake.ask = D("94"), D("94.5")
    # 17:00:00 ET: a quote stamped 16:59:59 is still fresh, but the IEX window closed
    env.fake.now = datetime(2026, 12, 3, 22, 0, 0, tzinfo=UTC)
    env.fake.quote_time = env.fake.now - timedelta(seconds=1)
    sent = len(env.fake.submitted)
    report = await env.run()
    assert len(env.fake.submitted) == sent
    stops = [r for r in env.recorder.rows.values() if r.meta.get("leg") == "stop"]
    assert [r.status for r in stops] == ["planned"]  # never claimed: no attempt spent
    reasons = {d.get("reason") for d in decisions(report, "preflight_refused")}
    assert "outside_iex_quote_window" in reasons


@pytest.mark.asyncio
async def test_a_renamed_short_is_found_by_asset_identity_before_any_exit_row_exists():
    # ROB-1474 verifies a ticker change only when an episode is due, so for sessions
    # the journal holds just the OLD-ticker short; the broker's stable asset id ties
    # it to the NEW ticker being bought
    env = Env(us_payload(us_plan(symbol="AAPL")))
    env.fake.asset_ids["FB"] = "a-AAPL"  # FB was renamed to AAPL: one asset
    short = other_executor_row(symbol="FB", client_order_id="r1474-short-fb")
    env.recorder.rows[short.client_order_id] = short
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "preflight_refused")[0]["reason"] == (
        "opposite_journal_exposure"
    )
    short.status = "closed"
    await env.run()
    assert env.fake.submitted


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["404", "retired"])
async def test_an_unresolvable_open_short_ticker_holds_the_buy(failure):
    env = Env(us_payload(us_plan(symbol="AAPL")))
    if failure == "404":
        env.fake.asset_errors["FB"] = AlpacaPaperRequestError(
            "HTTP 404", status_code=404
        )
    else:
        env.fake.inactive.add("FB")
    short = other_executor_row(symbol="FB", client_order_id="r1474-short-fb")
    env.recorder.rows[short.client_order_id] = short
    report = await env.run()
    assert env.fake.submitted == []
    assert decisions(report, "preflight_refused")[0]["reason"] == (
        "opposite_journal_unresolved_ticker"
    )


@pytest.mark.asyncio
async def test_an_unrelated_open_short_does_not_block_a_buy():
    env = Env(us_payload(us_plan(symbol="AAPL")))
    short = other_executor_row(symbol="NVDA", client_order_id="r1474-short-nvda")
    env.recorder.rows[short.client_order_id] = short  # a different asset, active
    await env.run()
    assert [r.client_order_id for r in env.fake.submitted][0] == env.cid("entry")


@pytest.mark.asyncio
async def test_a_rate_limit_resolving_the_short_ticker_aborts_the_run():
    env = Env(us_payload(us_plan(symbol="AAPL")))
    env.fake.asset_errors["FB"] = AlpacaPaperRequestError("HTTP 429", status_code=429)
    short = other_executor_row(symbol="FB", client_order_id="r1474-short-fb")
    env.recorder.rows[short.client_order_id] = short
    with pytest.raises(RunAborted, match="429"):
        await env.run()
    assert env.fake.submitted == []
