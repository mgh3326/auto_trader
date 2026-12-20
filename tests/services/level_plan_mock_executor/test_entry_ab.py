"""The paired entry A/B over a fake paper venue, scripted quotes and bars (hk 8466)."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.brokers.alpaca.exceptions import AlpacaPaperRequestError
from app.services.brokers.alpaca.schemas import Order
from app.services.level_plan_mock_executor import entry_ab
from app.services.level_plan_mock_executor.constants import (
    BAR_RETEST,
    ENTRY_STYLES,
    FULL_SCORE,
    GATE_ENV,
    RECOVERY_CROSS,
)
from app.services.level_plan_mock_executor.entry_ab_runner import (
    EntryStyleBook,
    run_entry_ab,
)
from app.services.level_plan_mock_executor.journal import client_order_id, leg_intent
from app.services.level_plan_mock_executor.runner import Executor, RunAborted
from app.services.level_plans import trigger_rules
from scripts import level_plan_arm_report as arm_report

from .alpaca_helpers import (
    AlpacaFake,
    AlpacaRecorder,
    D,
    make_adapter,
    us_payload,
    us_plan,
)

pytestmark = pytest.mark.unit

VENUE = "alpaca_paper"
DAY = "2026-12-03"  # a Thursday; regular session 14:30-21:00Z
EXPIRY = datetime(2026, 12, 10, tzinfo=UTC)
A, B = RECOVERY_CROSS, BAR_RETEST


def at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 3, hour, minute, second, tzinfo=UTC)


def spy(**overrides):
    base = {"symbol": "SPY", "expiry": EXPIRY}
    return us_plan("us_regular", **{**base, **overrides})


def bar(
    start: datetime, close: str, *, high: str | None = None, low: str | None = None
):
    return {
        "t": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "o": float(close),
        "h": float(high or close),
        "l": float(low or close),
        "c": float(close),
        "v": 100,
        "n": 3,
        "vw": float(close),
    }


class Env:
    """One paper account and journal; every pass is a fresh process."""

    def __init__(self, *plans, now=at(16, 0), lines=None, **fake):
        self.fake = AlpacaFake(now=now, **fake)
        self.recorder = AlpacaRecorder()
        self.plans = list(plans) or [spy()]
        self.adapter = make_adapter(self.fake, lambda: self.fake.now)
        self.lines = lines or {}

    async def read_plans(self):
        return us_payload(*self.plans)

    def books(self, *, confirm=True) -> list[EntryStyleBook]:
        return [
            EntryStyleBook(
                style=style,
                adapter=self.adapter,
                recorder=self.recorder,
                read_plans=self.read_plans,
                confirm=confirm,
                dry_run=not confirm,
                clock=lambda: self.fake.now,
            )
            for style in ENTRY_STYLES
        ]

    async def run(self, *, confirm=True, lines=None) -> dict:
        return await run_entry_ab(
            self.books(confirm=confirm), lines=self.lines if lines is None else lines
        )

    async def at(self, when: datetime, *, bid=None, ask=None, **kwargs) -> dict:
        self.fake.now = when
        if bid is not None:
            self.fake.bid = D(bid)
        if ask is not None:
            self.fake.ask = D(ask)
        return await self.run(**kwargs)

    async def every_minute(self, first: datetime, last: datetime) -> None:
        when = first
        while when <= last:
            await self.at(when)
            when += timedelta(minutes=1)

    def cid(self, style, leg="entry", seq=0, *, plan_id=11, version=4):
        return client_order_id(
            VENUE, plan_id, version, leg, seq, style, self.adapter.account_ref
        )

    def row(self, style, leg="entry", seq=0, **ids):
        return self.recorder.rows[self.cid(style, leg, seq, **ids)]

    def watch(self, style, date=DAY, **ids) -> dict:
        return self.row(style, **ids).meta["entry_ab"]["watches"][date]

    def sent(self, side="buy") -> list:
        return [order for order in self.fake.submitted if order.side == side]

    def sent_ids(self, side="buy") -> list[str]:
        return [order.client_order_id for order in self.sent(side)]

    def seed_sell(self, cid: str, price: str, *, symbol="SPY", type="limit") -> None:
        """A resting sell this executor did not just place."""
        order = Order(
            id=f"seed-{cid}",
            client_order_id=cid,
            symbol=symbol,
            qty=D("1"),
            filled_qty=D("0"),
            side="sell",
            type=type,
            time_in_force="gtc",
            status="new",
            limit_price=D(price),
            submitted_at=self.fake.now,
        )
        self.fake.orders[cid] = order
        self.fake.by_id[order.id] = cid


def holds(report: dict, style: str) -> list[str]:
    return [
        d["reason"]
        for d in report["entry_styles"][style]["decisions"]
        if d["decision"] == "hold"
    ]


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setenv(GATE_ENV, "true")
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)


# ----- A: recovery cross --------------------------------------------------


@pytest.mark.asyncio
async def test_a_fires_on_the_first_fresh_cross_with_one_capped_limit():
    env = Env(ask="99.9", bid="99.8")
    await env.run()  # baseline below the line (default: the plan's buy_max 101)
    assert env.sent() == []

    await env.at(at(16, 1), ask="101.5", bid="101.4")

    (order,) = env.sent()
    assert order.client_order_id == env.cid(A)
    assert (order.symbol, order.limit_price, order.qty) == ("SPY", D("101"), D("2"))
    assert (order.time_in_force, order.extended_hours) == ("day", None)
    row = env.row(A)
    assert row.meta["order_style"] == A and row.meta["arm"] == A
    assert row.meta["recovery_line"] == "101"
    assert row.meta["recovery_line_source"] == "plan_buy_max_price"
    assert row.strategy_id == "level_plan.level-plan-v2-rule-1.recovery_cross"
    assert env.watch(A)["signals"][0]["reason"] == "ask_crossed_recovery_line"

    # a second cross never starts a second entry for this plan version
    await env.at(at(16, 2), ask="99", bid="98.9")
    again = await env.at(at(16, 3), ask="101.5", bid="101.4")
    assert env.sent_ids() == [env.cid(A)]
    assert "style_entry_used" in holds(again, A)


@pytest.mark.asyncio
async def test_a_explicit_line_is_stored_and_the_limit_never_exceeds_the_cap():
    env = Env(ask="99.9", bid="99.8", lines={"SPY": D("100.2")})
    await env.run()
    await env.at(at(16, 1), ask="100.5", bid="100.4")

    (order,) = env.sent()
    assert order.limit_price == D("100.5")  # the ask, under buy_max 101
    assert env.row(A).meta["recovery_line"] == "100.2"
    assert env.row(A).meta["recovery_line_source"] == "explicit"
    assert env.row(B).meta["recovery_line"] == "100.2"  # both styles, one line
    # the fill is proven, so the shared exit rules place the plan target
    (target,) = env.sent("sell")
    assert target.client_order_id == env.cid(A, "target")
    assert (target.limit_price, target.time_in_force) == (D("110"), "gtc")


@pytest.mark.asyncio
async def test_an_ask_already_above_the_line_is_not_a_cross():
    env = Env(ask="101.5", bid="101.4")
    await env.run()
    await env.at(at(16, 1), ask="102", bid="101.9")
    assert env.sent() == []


@pytest.mark.asyncio
async def test_a_changed_recovery_line_for_the_same_plan_version_is_refused():
    env = Env(ask="99.9", bid="99.8", lines={"SPY": D("100.2")})
    await env.run()
    writes = env.recorder.writes

    report = await env.at(at(16, 1), ask="100.8", lines={"SPY": D("100.4")})

    assert env.sent() == [] and env.recorder.writes == writes
    assert "recovery_line_conflict" in holds(report, A)
    assert "recovery_line_conflict" in holds(report, B)
    # without a new input the stored line keeps working
    await env.at(at(16, 2), ask="99.9", lines={})
    await env.at(at(16, 3), ask="100.8", bid="100.7", lines={})
    assert env.sent_ids() == [env.cid(A)]


# ----- B: closed bar above, then retest -----------------------------------


@pytest.mark.asyncio
async def test_b_fires_only_after_a_closed_bar_above_the_line_and_a_retest():
    env = Env(now=at(16, 3), ask="101.6", bid="101.5")
    env.fake.bars["SPY"] = [bar(at(15, 55), "100"), bar(at(16, 0), "101.4")]
    await env.run()  # the 16:00 bar is still forming
    await env.at(at(16, 4))
    assert env.sent() == []
    assert env.watch(B)["closes_above"] == []

    await env.at(at(16, 5, 10), ask="101.3", bid="101.2")

    (order,) = env.sent()
    assert order.client_order_id == env.cid(B)
    assert order.limit_price == D("100")  # the plan buy limit
    signal = env.watch(B)["signals"][0]
    assert signal["reason"] == "retest_bid_held_line"
    assert signal["bar_end"] == at(16, 5).isoformat()
    assert env.row(A).status == "planned"  # the ask never crossed from below


@pytest.mark.asyncio
async def test_b_needs_the_retest_inside_the_next_bar():
    env = Env(now=at(16, 3), ask="101", bid="100.9")
    env.fake.bars["SPY"] = [bar(at(16, 0), "101.4"), bar(at(16, 5), "100.9")]
    await env.run()
    # the bid stays below the line through the whole next bar, then recovers late
    await env.every_minute(at(16, 4), at(16, 9, 59))
    await env.at(at(16, 10, 10), ask="101.5", bid="101.4")
    assert env.cid(B) not in env.sent_ids()

    await env.at(at(21, 0, 30))
    assert env.watch(B)["not_fired"] == "no_retest"
    assert env.cid(B) not in env.sent_ids()


@pytest.mark.parametrize(
    ("stamp", "fires"),
    [
        (at(16, 4, 59), False),  # before the qualifying bar closed
        (at(16, 5), True),
        (at(16, 9, 59), True),
        (at(16, 10), False),  # the next bar is over
    ],
)
def test_the_retest_quote_must_be_stamped_inside_the_next_bar(stamp, fires):
    watch = entry_ab.open_watch(DAY, at(14, 30), at(21, 0), at(16, 0))
    quote = trigger_rules.Quote(
        session="us_regular",
        venue="US",
        observed_at=stamp,
        best_bid=D("101"),  # at the line counts
        best_ask=D("101.1"),
    )
    signal = entry_ab.observe(
        B,
        watch,
        plan=spy(),
        line=D("101"),
        now=at(16, 10, 6),
        quote=quote,
        bars=[entry_ab.Bar(at(16, 0), D("101.4"), D("101.4"), D("101.4"))],
    )
    assert (signal is not None) is fires


@pytest.mark.asyncio
async def test_a_bar_asked_for_while_forming_never_counts_as_closed():
    env = Env(now=at(16, 3), ask="101.3", bid="101.2")
    env.fake.bars["SPY"] = [bar(at(16, 0), "101.4")]  # still forming
    await env.run()
    read = env.adapter.quote

    async def slow_quote(symbol):
        env.fake.now = at(16, 5, 6)  # the quote read outlives the bar
        return await read(symbol)

    env.adapter.quote = slow_quote
    env.fake.now = at(16, 4, 59)
    await run_entry_ab(env.books()[1:], lines={})  # B asks for bars, then waits
    assert env.sent() == []
    assert env.watch(B)["closes_above"] == []

    env.adapter.quote = read
    env.fake.bars["SPY"] = [bar(at(16, 0), "100")]  # it closed below the line
    await env.at(at(16, 6))

    assert env.sent() == []
    assert env.watch(B)["closes_above"] == []


# ----- no send: stale, replayed, closed, restarted ------------------------


@pytest.mark.asyncio
async def test_a_stale_quote_sends_nothing_and_is_the_recorded_reason():
    env = Env(now=at(16, 3), ask="99.9", bid="99.8")
    env.fake.bars["SPY"] = [bar(at(16, 0), "101.4")]
    for when, ask, bid in [
        (at(16, 3), "99.9", "99.8"),
        (at(16, 4), "101.5", "101.4"),
        (at(16, 5, 10), "101.5", "101.4"),
        (at(16, 6, 10), "101.5", "101.4"),
    ]:
        env.fake.quote_time = when - timedelta(seconds=30)
        report = await env.at(when, ask=ask, bid=bid)
        assert "quote_stale" in holds(report, A)
    assert env.sent() == []

    env.fake.quote_time = None
    await env.at(at(21, 0, 30))
    assert env.watch(A)["not_fired"] == "quote_stale"
    assert env.watch(B)["not_fired"] == "quote_stale"
    assert env.sent() == []


@pytest.mark.asyncio
async def test_a_signal_before_the_first_run_is_replay_only_and_never_sent():
    env = Env(now=at(16, 0, 30), ask="101.3", bid="101.2")
    env.fake.bars["SPY"] = [
        bar(at(15, 50), "101.4", high="101.5", low="100"),
        bar(at(15, 55), "101.4"),
    ]
    # inside the 15:55 bar's retest window, above the line: still nothing is sent
    await env.run()
    await env.at(at(16, 1, 30))

    assert env.sent() == []
    assert env.watch(A)["replay_only"] == [
        {"signal_at": at(15, 55).isoformat(), "basis": "bar_cross_before_watch"}
    ]
    assert [item["signal_at"] for item in env.watch(B)["replay_only"]] == [
        at(15, 55).isoformat(),
        at(16, 0).isoformat(),
    ]
    assert env.watch(A)["signals"] == [] and env.watch(B)["signals"] == []

    await env.at(at(21, 0, 30))
    assert env.watch(A)["not_fired"] == "no_cross"
    assert env.watch(B)["not_fired"] == "no_close_above"


@pytest.mark.asyncio
async def test_a_cross_stamped_before_the_first_run_is_replay_only():
    env = Env(ask="99.9", bid="99.8")
    env.fake.quote_time = at(15, 59, 56)
    await env.run()
    env.fake.quote_time = at(15, 59, 59)  # newer, yet older than the first run

    await env.at(at(16, 0, 1), ask="101.5", bid="101.4")

    assert env.sent() == []
    (replayed,) = env.watch(A)["replay_only"]
    assert replayed["basis"] == "quote_cross_before_watch"


@pytest.mark.asyncio
async def test_nothing_is_sent_after_the_close():
    env = Env(now=at(20, 59), ask="99.9", bid="99.8")
    env.fake.bars["SPY"] = [bar(at(20, 55), "101.4")]
    await env.run()

    report = await env.at(at(21, 0, 30), ask="101.5", bid="101.4")
    await env.at(at(21, 1, 30))

    assert env.sent() == []
    assert env.watch(A)["not_fired"] == "no_cross"
    # the last bar closed above the line, and there is no next bar to retest in
    assert env.watch(B)["not_fired"] == "no_retest"
    assert holds(report, A) == ["no_cross"]


@pytest.mark.asyncio
async def test_a_session_is_not_closed_before_its_last_bar_can_be_read():
    env = Env(now=at(20, 59), ask="99.9", bid="99.8")
    env.fake.bars["SPY"] = [bar(at(20, 55), "101.4")]
    await env.run()

    # a pass on the closing boundary: the 20:55 bar has not settled yet
    await env.at(at(21, 0, 1))
    assert env.watch(A)["not_fired"] is None and env.watch(B)["not_fired"] is None

    await env.at(at(21, 1, 1))

    assert env.watch(B)["not_fired"] == "no_retest"  # not "no_close_above"
    assert env.watch(A)["not_fired"] == "no_cross"
    assert env.sent() == []


@pytest.mark.asyncio
async def test_reads_that_cross_the_close_send_nothing():
    env = Env(now=at(20, 58), ask="99.9", bid="99.8")
    await env.run()
    read = env.adapter.quote

    async def slow_quote(symbol):
        quote = await read(symbol)
        env.fake.now = at(21, 0, 1)
        return quote

    env.adapter.quote = slow_quote
    await env.at(at(20, 59, 59), ask="101.5", bid="101.4")
    assert env.sent() == []


@pytest.mark.asyncio
async def test_a_restart_never_sends_a_second_entry():
    env = Env(ask="99.9", bid="99.8")
    await env.run()
    await env.at(at(16, 1), ask="101.5", bid="101.4")
    assert env.sent_ids() == [env.cid(A)]

    await env.at(at(16, 20), ask="99", bid="98.9")  # a new process, much later
    await env.at(at(16, 21), ask="101.5", bid="101.4")

    assert env.sent_ids() == [env.cid(A)]


@pytest.mark.asyncio
async def test_a_crash_after_the_signal_is_journaled_never_replays_it():
    env = Env(ask="99.9", bid="99.8")
    await env.run()
    claim = env.recorder.claim

    class Crash(BaseException):
        pass

    async def crash(*args, **kwargs):
        raise Crash

    env.recorder.claim = crash
    with pytest.raises(Crash):
        await env.at(at(16, 1), ask="101.5", bid="101.4")
    env.recorder.claim = claim
    await env.at(at(16, 2))

    assert env.sent() == []
    assert len(env.watch(A)["signals"]) == 1


@pytest.mark.asyncio
async def test_a_restart_does_not_catch_up_on_signals_it_missed():
    env = Env(ask="99.9", bid="99.8")
    await env.run()  # baseline below the line
    env.fake.bars["SPY"] = [bar(at(16, 5), "101.4", high="101.5", low="99.9")]

    # ten silent minutes: the cross and the bar close happened while stopped, and
    # the quote now sits inside that bar's retest window
    await env.at(at(16, 10, 20), ask="101.3", bid="101.2")

    assert env.sent() == []
    assert [r["signal_at"] for r in env.watch(A)["replay_only"]] == [
        at(16, 10).isoformat()
    ]
    assert [r["signal_at"] for r in env.watch(B)["replay_only"]] == [
        at(16, 10).isoformat()
    ]
    # a later live signal is a new signal
    await env.at(at(16, 11, 20), ask="100.5", bid="100.4")
    await env.at(at(16, 12, 20), ask="101.5", bid="101.4")
    assert env.sent_ids() == [env.cid(A)]


@pytest.mark.asyncio
async def test_a_bar_watched_before_a_restart_is_not_called_replay():
    env = Env(now=at(16, 3), ask="101", bid="100.9")
    env.fake.bars["SPY"] = [bar(at(16, 0), "101.4")]
    await env.run()
    await env.at(at(16, 5, 10))  # watched live, no retest yet

    await env.at(at(16, 30), ask="101.5", bid="101.4")

    assert env.watch(B)["replay_only"] == []
    assert env.watch(B)["closes_above"] == [at(16, 5).isoformat()]
    assert env.sent() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("lookup", "status"), [(404, "rejected"), (500, "uncertain")])
async def test_an_ambiguous_send_is_resolved_by_lookup_and_never_repeated(
    lookup, status
):
    env = Env(ask="99.9", bid="99.8")
    await env.run()
    env.fake.fail_submit = TimeoutError("no answer")
    if lookup == 500:

        async def unreadable(cid, *, report_not_found=False):
            raise AlpacaPaperRequestError("lookup failed", status_code=500)

        env.fake.get_order_by_client_order_id = unreadable
    report = await env.at(at(16, 1), ask="101.5", bid="101.4")
    assert report["errors"][0]["error_class"] == "TimeoutError"

    await env.at(at(16, 2), ask="99.9", bid="99.8")
    await env.at(at(16, 3), ask="101.5", bid="101.4")

    assert env.sent() == []
    assert env.row(A).status == status


# ----- closed not-fired reasons -------------------------------------------


@pytest.mark.asyncio
async def test_no_cross_and_no_close_above_are_recorded_at_session_end():
    env = Env(now=at(16, 3), ask="99.9", bid="99.8")
    env.fake.bars["SPY"] = [bar(at(16, 0), "100.5")]
    await env.run()
    await env.at(at(16, 5, 10))
    assert env.watch(A)["not_fired"] is None  # the session is still open

    await env.at(at(21, 0, 30))

    assert env.watch(A)["not_fired"] == "no_cross"
    assert env.watch(B)["not_fired"] == "no_close_above"
    assert env.sent() == []


@pytest.mark.asyncio
async def test_a_first_run_after_the_close_is_outside_window_with_replay():
    env = Env(now=at(21, 30), ask="101.5", bid="101.4")
    env.fake.bars["SPY"] = [bar(at(15, 55), "101.4", high="101.5", low="100")]
    await env.run()

    for style in ENTRY_STYLES:
        assert env.watch(style)["not_fired"] == "outside_window"
        assert env.watch(style)["replay_only"]
    assert env.sent() == []


@pytest.mark.asyncio
async def test_the_next_pass_closes_a_session_that_ended_unobserved():
    env = Env(now=at(16, 0), ask="99.9", bid="99.8")
    await env.run()

    await env.at(datetime(2026, 12, 4, 16, 0, tzinfo=UTC))

    assert env.watch(A)["not_fired"] == "no_cross"
    assert env.watch(A, date="2026-12-04")["not_fired"] is None


def test_every_reason_is_in_the_closed_set():
    watch = entry_ab.open_watch(DAY, at(14, 30), at(21, 0), at(16, 0))
    seen = {entry_ab.not_fired_reason(style, watch) for style in ENTRY_STYLES}
    watch.in_window_runs = 1
    seen |= {entry_ab.not_fired_reason(style, watch) for style in ENTRY_STYLES}
    watch.fresh_quotes = watch.bar_reads = 1
    seen |= {entry_ab.not_fired_reason(style, watch) for style in ENTRY_STYLES}
    watch.closes_above = [at(16, 5)]
    seen.add(entry_ab.not_fired_reason(B, watch))
    assert seen == set(entry_ab.NOT_FIRED_REASONS)


# ----- gates around the one send ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "ask", "bid", "refusal"),
    [
        (
            {"price_upper": D("130"), "quantity": D("8")},
            "130.5",
            "130.4",
            "notional_cap",
        ),
        ({"stop_price": D("101.45")}, "101.5", "101.4", "bid_at_or_below_stop"),
        ({"invalidation_price": D("101.6")}, "101.5", "101.4", "invalidated"),
    ],
)
async def test_the_plan_levels_and_the_locked_cap_refuse_a_signal(
    overrides, ask, bid, refusal
):
    env = Env(spy(**overrides), ask="99.9", bid="99.8")
    await env.run()
    await env.at(at(16, 1), ask=ask, bid=bid)

    assert env.sent() == []
    assert env.watch(A)["signals"][0]["refused"] == refusal


@pytest.mark.asyncio
async def test_a_plan_above_the_locked_cap_is_never_journaled():
    env = Env(spy(quantity=D("12")))
    report = await env.run()
    assert env.recorder.rows == {}
    assert [d["reason"] for d in report["entry_styles"][A]["decisions"]] == [
        "entry notional above locked cap"
    ]


@pytest.mark.asyncio
async def test_a_watch_plan_a_missing_symbol_and_the_pre_open_create_nothing():
    env = Env(spy(state="watch"))
    report = await env.run()
    assert report["missing_plans"] == ["QQQ"]
    assert holds(report, A) == ["plan_not_active"]
    early = Env(now=at(13, 30))
    report = await early.run()
    assert holds(report, A) == ["before_session_open"]
    assert env.recorder.rows == {} and early.recorder.rows == {}


@pytest.mark.asyncio
async def test_dry_run_writes_and_sends_nothing():
    env = Env(ask="99.9", bid="99.8")
    await env.run(confirm=False)
    assert env.recorder.writes == 0 and env.recorder.rows == {}

    await env.run()
    writes = env.recorder.writes
    report = await env.at(at(16, 1), ask="101.5", bid="101.4", confirm=False)

    assert env.recorder.writes == writes and env.sent() == []
    assert [
        d["decision"]
        for d in report["entry_styles"][A]["decisions"]
        if d["leg"] == "entry"
    ] == ["would_place"]


@pytest.mark.asyncio
async def test_a_refused_signal_is_spent_and_only_a_new_one_may_send():
    env = Env(ask="99.9", bid="99.8")
    await env.run()
    env.fake.buying_power = D(0)
    await env.at(at(16, 1), ask="101.5", bid="101.4")
    env.fake.buying_power = D(100000)
    await env.at(at(16, 2))  # still above the line: the old cross is not resent

    assert env.sent() == []
    assert env.watch(A)["signals"][0]["refused"] == "insufficient_buying_power"
    await env.at(at(16, 3), ask="100", bid="99.9")
    await env.at(at(16, 4), ask="101.5", bid="101.4")
    assert env.sent_ids() == [env.cid(A)]


@pytest.mark.asyncio
async def test_a_rate_limited_bar_read_aborts_the_run():
    env = Env()
    error = RuntimeError("rate limited")
    error.status_code = 429
    env.fake.bars_error = error
    with pytest.raises(RunAborted, match="bars_http_429"):
        await env.run()
    assert env.sent() == []


# ----- the netting guard and the sibling style's target -------------------


async def _a_holds_a_target(env: Env) -> str:
    """A crosses and fills, so its target rests at 110."""
    await env.run()
    await env.at(at(16, 4), ask="100.5", bid="100.4")
    target = env.cid(A, "target")
    assert env.fake.orders[target].status == "new"
    return target


def _retest_env() -> Env:
    env = Env(now=at(16, 3), ask="99.9", bid="99.8", lines={"SPY": D("100.2")})
    env.fake.bars["SPY"] = [bar(at(16, 0), "100.4")]
    return env


@pytest.mark.asyncio
async def test_a_sibling_target_above_the_buy_does_not_block_the_other_style():
    env = _retest_env()
    await _a_holds_a_target(env)

    await env.at(at(16, 5, 10))

    assert env.sent_ids() == [env.cid(A), env.cid(B)]
    assert env.sent()[-1].limit_price == D("100")


@pytest.mark.asyncio
async def test_a_sibling_target_at_the_buy_price_still_blocks_the_buy():
    env = _retest_env()
    target = await _a_holds_a_target(env)
    env.fake.orders[target] = env.fake.orders[target].model_copy(
        update={"limit_price": D("100")}
    )
    env.recorder.rows[target].meta["limit_price"] = "100"

    await env.at(at(16, 5, 10))

    assert env.sent_ids() == [env.cid(A)]
    assert env.watch(B)["signals"][0]["refused"] == "opposite_open_order"
    assert env.row(B).status == "planned"


@pytest.mark.asyncio
async def test_a_foreign_resting_sell_still_blocks_the_buy():
    env = _retest_env()
    await _a_holds_a_target(env)
    env.seed_sell("rob1474-short-1", "110")

    await env.at(at(16, 5, 10))

    assert env.sent_ids() == [env.cid(A)]
    assert env.watch(B)["signals"][0]["refused"] == "opposite_open_order"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sells", "refusal"),
    [
        ([("sib", "100.01", "limit")], None),
        ([("sib", "100", "limit")], "opposite_open_order"),
        ([("sib", "99.99", "limit")], "opposite_open_order"),
        ([("sib", "110", "stop_limit")], "opposite_open_order"),
        ([("other", "110", "limit")], "opposite_open_order"),
        ([("sib", "110", "limit"), ("other", "110", "limit")], "opposite_open_order"),
    ],
)
async def test_the_guard_ignores_only_a_listed_target_strictly_above(sells, refusal):
    env = Env()
    for cid, price, kind in sells:
        env.seed_sell(cid, price, type=kind)
    await env.adapter.quote("SPY")

    verdict = await env.adapter.send_preflight(
        "SPY",
        "buy",
        D("1"),
        D("100"),
        env.cid(B),
        sibling_targets=frozenset({"sib"}),
    )

    assert verdict == refusal


@pytest.mark.asyncio
async def test_only_the_other_styles_journaled_target_sells_are_siblings():
    env = Env()
    book = env.books()[1]  # bar_retest

    def journal(cid, arm, leg, side="sell", symbol="SPY"):
        env.recorder.rows[cid] = SimpleNamespace(
            client_order_id=cid,
            strategy_id=f"level_plan.x.{arm}",
            venue=VENUE,
            account_ref=env.adapter.account_ref,
            symbol=symbol,
            side=side,
            meta={"executor": "level_plan_mock", "arm": arm, "leg": leg},
        )

    journal("sibling-target", A, "target")
    journal("sibling-stop", A, "stop")
    journal("sibling-entry", A, "entry", side="buy")
    journal("own-target", B, "target")
    journal("ranking-arm-target", FULL_SCORE, "target")
    journal("other-symbol", A, "target", symbol="QQQ")

    assert await book._preflight_options(spy(), "buy") == {
        "sibling_targets": frozenset({"sibling-target"})
    }
    assert await book._preflight_options(spy(), "sell") == {}


@pytest.mark.asyncio
async def test_exits_follow_the_shared_rules_inside_each_book():
    env = _retest_env()
    target = await _a_holds_a_target(env)
    await env.at(at(16, 5, 10))  # B's buy at 100 rests
    events: list[tuple[str, str]] = []
    submit, cancel = env.fake.submit_order, env.fake.cancel_order

    async def submit_order(request):
        events.append(("submit", request.client_order_id))
        return await submit(request)

    async def cancel_order(order_id):
        events.append(("cancel", env.fake.by_id[order_id]))
        await cancel(order_id)

    env.fake.submit_order, env.fake.cancel_order = submit_order, cancel_order
    await env.at(at(16, 6, 10), bid="94", ask="94.1")  # through the stop (95)

    stop = env.cid(A, "stop")
    assert events.index(("cancel", env.cid(B))) < events.index(("submit", stop))
    assert ("cancel", target) in events
    assert env.row(A, "stop").qty == D("2")
    assert env.row(B).status == "canceled"
    assert [row.meta["arm"] for row in env.recorder.rows.values()].count(B) == 1


@pytest.mark.asyncio
async def test_the_ranking_arm_run_leaves_the_entry_books_alone():
    env = Env(ask="99.9", bid="99.8")
    await env.run()
    await env.at(at(16, 1), ask="101.5", bid="101.4")  # A's buy rests
    env.plans = [spy(plan_id=21, version=5, state="watch")]

    report = await Executor(
        adapter=env.adapter,
        recorder=env.recorder,
        read_plans=env.read_plans,
        confirm=True,
        dry_run=False,
        clock=lambda: env.fake.now,
        arm=FULL_SCORE,
    ).run()

    assert report["decisions"] == [] and env.fake.cancels == []


# ----- the 5-minute bar read ----------------------------------------------


@pytest.mark.asyncio
async def test_bars_are_read_from_iex_as_exact_decimals():
    env = Env()
    env.fake.bars["SPY"] = [bar(at(15, 55), "101.4", high="101.5", low="100.1")]

    (read,) = await env.adapter.bars_5m("SPY", start=at(14, 30), end=at(16, 0))

    assert (read.start, read.end) == (at(15, 55), at(16, 0))
    assert (read.high, read.low, read.close) == (D("101.5"), D("100.1"), D("101.4"))
    assert env.fake.bar_requests == [
        {
            "symbol": "SPY",
            "timeframe": "5Min",
            "feed": "iex",
            "adjustment": "raw",
            "start": "2026-12-03T14:30:00Z",
            "end": "2026-12-03T16:00:00Z",
            "limit": 1000,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bars", "extra", "message"),
    [
        ([bar(at(15, 55), "100")], {"next_page_token": "more"}, "incomplete"),
        ([bar(at(15, 55), "100")], {"symbol": "QQQ"}, "symbol mismatch"),
        ([bar(at(15, 57), "100")], {}, "5-minute boundary"),
        ([bar(at(15, 55), "100"), bar(at(15, 50), "100")], {}, "strictly ordered"),
        ([bar(at(15, 55), "100", high="99")], {}, "inconsistent"),
    ],
)
async def test_an_unusable_bars_answer_is_an_error(bars, extra, message):
    env = Env()
    env.fake.bars["SPY"] = bars
    env.fake.bars_extra = extra
    with pytest.raises(ValueError, match=message):
        await env.adapter.bars_5m("SPY", start=at(14, 30), end=at(16, 0))


@pytest.mark.asyncio
async def test_unreadable_bars_leave_b_without_a_signal():
    env = Env(now=at(16, 3), ask="101.3", bid="101.2")
    env.fake.bars_extra = {"next_page_token": "more"}
    env.fake.bars["SPY"] = [bar(at(16, 0), "101.4")]
    await env.run()
    await env.at(at(16, 5, 10))
    await env.at(at(21, 0, 30))
    assert env.sent() == []
    assert env.watch(B)["not_fired"] == "quote_stale"
    assert env.watch(B)["bar_errors"] == 2


# ----- report -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_report_shows_each_entry_style():
    qqq = spy(plan_id=12, symbol="QQQ")
    env = Env(spy(), qqq, now=at(16, 3), ask="99.9", bid="99.8")
    env.lines = {"SPY": D("100.2")}
    env.fake.bars["SPY"] = [bar(at(16, 0), "100.4")]
    target = await _a_holds_a_target(env)
    await env.at(at(16, 5, 10))  # B fires on SPY and rests unfilled
    env.fake.fill(target)  # A's target fills
    await env.at(at(16, 6, 10))
    await env.at(at(21, 0, 30))

    result = arm_report.summarize(
        list(env.recorder.rows.values()),
        venue=VENUE,
        start=at(0, 0),
        end=at(0, 0) + timedelta(days=1),
    )

    styles = result["entry_ab"]["styles"]
    assert D(styles[A].pop("mean_fill_vs_plan_bps")) == 50
    # 2 x 110 less 5 bp, minus 2 x 100.5 plus 5 bp
    assert D(styles[A].pop("net_pnl")) == D("18.7895")
    assert styles[A] == {
        "sessions": 2,
        "not_fired": {"no_cross": 1},
        "pending_sessions": 0,
        "replay_only_signals": 0,
        "fired": 1,
        "refused": {},
        "sent": 1,
        "filled": 1,
        "fill_rate": "1",
        "closed_round_trips": 1,
        "exits": {"target": 1},
        "open_positions": 0,
    }
    assert styles[B]["fired"] == 1 and styles[B]["sent"] == 1
    assert styles[B]["filled"] == 0 and styles[B]["fill_rate"] == "0"
    assert styles[B]["net_pnl"] == "0"
    assert styles[B]["not_fired"] == {"no_close_above": 1}
    assert D(result["modeled_fee_bps_per_leg"]) == 5
    spy_a = next(
        e
        for e in result["entry_ab"]["episodes"]
        if (e["symbol"], e["entry_style"]) == ("SPY", A)
    )
    assert (spy_a["recovery_line"], spy_a["recovery_line_source"]) == (
        "100.2",
        "explicit",
    )
    assert spy_a["exit"] == "target"
    assert (D(spy_a["entry_price"]), D(spy_a["exit_price"])) == (D("100.5"), 110)
    # the entry books stay out of the passive/marketable cohort
    assert all(s["plans_with_entry_sent"] == 0 for s in result["order_styles"].values())
    assert result["arms"][FULL_SCORE]["entries"] == 0
    json.dumps(result)


# ----- CLI ----------------------------------------------------------------


def _script():
    return importlib.import_module("scripts.level_plan_mock_executor")


@pytest.mark.parametrize(
    "argv",
    [
        ["--venue", "binance_spot_demo", "--entry-ab"],
        ["--venue", "kis_mock", "--entry-ab"],
        ["--venue", VENUE, "--recovery-line", "SPY=729.75"],
        ["--venue", VENUE, "--entry-ab", "--recovery-line", "AAPL=10"],
        ["--venue", VENUE, "--entry-ab", "--recovery-line", "SPY"],
        ["--venue", VENUE, "--entry-ab", "--recovery-line", "SPY=abc"],
        ["--venue", VENUE, "--entry-ab", "--recovery-line", "SPY=0"],
        ["--venue", VENUE, "--entry-ab", "--recovery-line", "SPY=NaN"],
        ["--venue", VENUE, "--entry-ab"]
        + ["--recovery-line", "SPY=1", "--recovery-line", "SPY=2"],
        ["--venue", VENUE, "--entry-ab", "--loop", "--interval", "150"],
    ],
)
def test_unusable_entry_ab_arguments_exit_2_before_any_run(monkeypatch, capsys, argv):
    script = _script()

    async def unexpected(**_kwargs):
        pytest.fail("a refused argument must not start a run")

    monkeypatch.setattr(script, "run", unexpected)
    monkeypatch.setattr(script, "run_loop", unexpected)
    assert script.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "ValueError"


def test_entry_ab_and_a_ranking_arm_are_exclusive():
    with pytest.raises(SystemExit):
        _script().main(["--venue", VENUE, "--entry-ab", "--arm", "price_only"])


def test_the_cli_builds_both_entry_books_with_the_lines(monkeypatch):
    script = _script()
    env = Env()
    seen = {}

    async def adapter(**kwargs):
        seen["adapter"] = kwargs
        return env.adapter

    async def run_books(books, *, lines):
        seen["books"] = [(book.arm, book.confirm, book.dry_run) for book in books]
        seen["lines"] = lines
        return {"errors": []}

    monkeypatch.setattr(script, "build_alpaca_paper_adapter", adapter)
    monkeypatch.setattr(script, "MockStrategyRecorder", lambda: env.recorder)
    monkeypatch.setattr(script, "run_entry_ab", run_books)
    args = ["--venue", VENUE, "--entry-ab", "--confirm"]
    args += ["--recovery-line", "SPY=729.75", "--recovery-line", "QQQ=656.30"]

    assert script.main(args) == 0

    assert seen["adapter"] == {"confirm": True, "read_only": False}
    assert seen["books"] == [(A, True, False), (B, True, False)]
    assert seen["lines"] == {"SPY": D("729.75"), "QQQ": D("656.30")}


@pytest.mark.asyncio
async def test_the_entry_ab_mode_keeps_the_executor_gate(monkeypatch):
    script = _script()
    monkeypatch.delenv(GATE_ENV, raising=False)

    async def adapter(**_kwargs):
        pytest.fail("the gate comes before the adapter")

    monkeypatch.setattr(script, "build_alpaca_paper_adapter", adapter)
    with pytest.raises(ValueError, match=GATE_ENV):
        await script.run(confirm=True, venue=VENUE, entry_ab=True)


@pytest.mark.asyncio
async def test_the_loop_passes_the_entry_options_to_each_pass(monkeypatch):
    script = _script()
    seen = []

    async def once(**kwargs):
        seen.append(kwargs)
        return {"errors": []}

    async def stop_now(stop, interval):
        stop.set()
        return True

    monkeypatch.setattr(script, "run", once)
    monkeypatch.setattr(script, "_alpaca_is_open", lambda: True)
    monkeypatch.setattr(script, "_wait_for_next_boundary", stop_now)

    await script.run_loop(
        confirm=True,
        venue=VENUE,
        arm="both",
        interval=60,
        stop=script.asyncio.Event(),
        entry_ab=True,
        recovery_lines={"SPY": D("729.75")},
    )

    assert [(k["entry_ab"], k["recovery_lines"]) for k in seen] == [
        (True, {"SPY": D("729.75")})
    ]


@pytest.mark.asyncio
async def test_entry_ab_holds_only_the_stopped_style_on_a_new_version():
    env = Env(spy(plan_id=12, version=5), ask="99.9", bid="99.8")
    old = await env.recorder.record(
        leg_intent(
            venue=VENUE,
            account_ref=env.adapter.account_ref,
            plan=spy(),
            leg="stop",
            seq=0,
            side="sell",
            qty=D("1"),
            price=D("95"),
            recorded_at=at(15, 0),
            arm=A,
            bind_account=True,
        )
    )
    old.status = "filled"
    old.meta.update(filled_qty="1", fill_observed_at=at(15, 0).isoformat())
    report = await env.run()
    assert holds(report, A) == ["stop_cooldown"]
    assert holds(report, B) == ["waiting_for_signal"]
    assert env.sent() == []
    assert env.cid(A, plan_id=12, version=5) not in env.recorder.rows

    dry = await env.run(confirm=False)
    [decision] = dry["entry_styles"][A]["decisions"]
    assert (
        decision["stop_cooldown_until"] == (at(15, 0) + timedelta(hours=24)).isoformat()
    )


@pytest.mark.asyncio
async def test_entry_ab_holds_both_styles_when_journal_is_unreadable(monkeypatch):
    env = Env()

    async def unavailable(**_kwargs):
        raise OSError("journal unavailable")

    monkeypatch.setattr(env.recorder, "list_orders", unavailable)
    report = await env.run()
    assert holds(report, A) == holds(report, B) == ["stop_cooldown_unknown"]
    assert env.recorder.rows == {}
    assert env.sent() == []
