from datetime import timedelta
from decimal import Decimal

import pytest

from app.services.level_plan_mock_executor.runner import Executor
from scripts import level_plan_arm_report, level_plan_mock_executor

from .alpaca_helpers import us_payload, us_plan
from .test_alpaca_runner import VENUE, Env, decisions
from .test_alpaca_runner import _gates as _gates

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def setup(monkeypatch, *, ask="99.90"):
    plan = us_plan()
    batch = us_payload(plan)
    batch["scoring_run_id"] = plan.scoring_run_id
    env = Env(batch, ask=ask)

    async def build(**kwargs):
        return env.adapter

    monkeypatch.setattr(
        level_plan_mock_executor,
        "Executor",
        lambda **kwargs: Executor(clock=lambda: env.fake.now, **kwargs),
    )
    monkeypatch.setattr(level_plan_mock_executor, "build_alpaca_paper_adapter", build)
    monkeypatch.setattr(level_plan_mock_executor, "read_us_plans", env.read_plans)
    monkeypatch.setattr(
        level_plan_mock_executor, "MockStrategyRecorder", lambda: env.recorder
    )

    return env, plan


async def execute(style):
    return await level_plan_mock_executor.run(
        venue=VENUE, confirm=True, arm="full_score", order_style=style
    )


@pytest.mark.parametrize("ask", ["99.90", "101"])
async def test_marketable_sends_limit_at_the_best_ask_up_to_the_cap(monkeypatch, ask):
    env, plan = setup(monkeypatch, ask=ask)
    await execute("marketable")
    entry, target = env.fake.submitted
    assert (entry.side, entry.type, entry.limit_price, entry.qty) == (
        "buy",
        "limit",
        Decimal(ask),
        plan.quantity,
    )
    assert (target.side, target.limit_price) == ("sell", plan.target_price)


async def test_marketable_above_cap_holds_without_recording_an_order(monkeypatch):
    env, _ = setup(monkeypatch, ask="101.01")
    report = await execute("marketable")
    assert decisions(report, "hold")[0]["reason"] == "ask_above_cap"
    assert not env.fake.submitted and not env.recorder.rows


async def test_both_styles_replay_and_report_expiry_using_broker_evidence(monkeypatch):
    env, plan = setup(monkeypatch)
    env.fake.auto_fill = False
    start = env.fake.now
    await execute("both")
    passive, marketable = env.fake.submitted
    assert passive.limit_price == plan.price_lower
    assert marketable.limit_price == env.fake.ask
    assert passive.qty == marketable.qty
    assert passive.client_order_id != marketable.client_order_id
    assert {row.strategy_id for row in env.recorder.rows.values()} == {
        "level_plan.v1.full_score.passive",
        "level_plan.v1.full_score.marketable",
    }
    await execute("both")
    assert env.fake.submitted == [passive, marketable]

    env.fake.fill(marketable.client_order_id)
    await execute("marketable")
    target = env.fake.submitted[-1]
    assert (target.side, target.qty, target.limit_price) == (
        "sell",
        marketable.qty,
        plan.target_price,
    )
    env.fake.fill(target.client_order_id)
    env.fake.now = plan.expiry
    await execute("marketable")
    assert env.fake.cancels == [passive.client_order_id]
    assert env.recorder.rows[passive.client_order_id].status == "canceled"

    result = level_plan_arm_report.summarize(
        env.recorder.rows.values(),
        venue=VENUE,
        start=start,
        end=start + timedelta(days=1),
    )
    styles = result["order_styles"]
    assert styles["passive"] == {
        "plans_eligible": 1,
        "entries_sent": 1,
        "broker_fills": 0,
        "fill_rate": "0",
        "entry_vs_plan_bps": None,
        "closed_round_trips": 0,
        "net_pnl": "0",
    }
    assert styles["marketable"]["fill_rate"] == "1"
    assert Decimal(styles["marketable"]["entry_vs_plan_bps"]) == -10
    assert styles["marketable"]["closed_round_trips"] == 1
    assert Decimal(styles["marketable"]["net_pnl"]) == Decimal("19.9901")
    (paired,) = result["marketable_minus_passive_by_plan"]
    assert paired["plan_ids"] == {"passive": plan.plan_id, "marketable": plan.plan_id}
    assert paired["marketable_minus_passive"]["broker_fill"] == 1


async def test_passive_adopts_existing_identity_without_sending_again(monkeypatch):
    env, _ = setup(monkeypatch)
    await env.run(arm="full_score")
    initial = env.fake.submitted.copy()
    assert initial
    await execute("passive")
    assert env.fake.submitted == initial


async def test_planned_marketable_entry_refreshes_limit_on_claim(monkeypatch):
    env, _ = setup(monkeypatch)
    env.fake.buying_power = Decimal(0)
    report = await execute("marketable")
    assert decisions(report, "preflight_refused")
    (entry,) = env.recorder.rows.values()
    assert (
        entry.status == "planned" and Decimal(entry.meta["limit_price"]) == env.fake.ask
    )

    env.fake.ask = Decimal("99.91")
    env.fake.buying_power = Decimal("1000")
    await execute("marketable")
    buy = env.fake.submitted[0]
    assert buy.client_order_id == entry.client_order_id
    assert buy.limit_price == Decimal(entry.meta["limit_price"]) == env.fake.ask
    assert entry.status == "filled"

    env.fake.ask = Decimal("99.92")
    await execute("marketable")
    assert [order for order in env.fake.submitted if order.side == "buy"] == [buy]
    assert Decimal(entry.meta["limit_price"]) == buy.limit_price


async def test_late_partial_fill_does_not_rewrite_window_entry_price(monkeypatch):
    env, _ = setup(monkeypatch)
    env.fake.auto_fill = False
    start = env.fake.now
    end = start + timedelta(minutes=1)
    await execute("marketable")
    (order,) = env.fake.submitted
    cid = order.client_order_id
    env.fake.fill(cid, Decimal(1))
    await execute("marketable")

    def entry_bps():
        return level_plan_arm_report.summarize(
            env.recorder.rows.values(), venue=VENUE, start=start, end=end
        )["order_styles"]["marketable"]["entry_vs_plan_bps"]

    assert Decimal(entry_bps()) == -10
    env.fake.now = end
    env.fake.fill(cid)
    second_fill = env.fake.fills[env.fake.orders[cid].id][-1]
    env.fake.fills[env.fake.orders[cid].id][-1] = second_fill.model_copy(
        update={"price": Decimal("99.70")}
    )
    env.fake.orders[cid] = env.fake.orders[cid].model_copy(
        update={"filled_avg_price": Decimal("99.80")}
    )
    await execute("marketable")
    assert env.recorder.rows[cid].entry_price == Decimal("99.80")
    assert Decimal(entry_bps()) == -10


@pytest.mark.parametrize("style", ["passive", "marketable"])
async def test_single_style_places_target_without_waiting_for_peer(monkeypatch, style):
    env, plan = setup(monkeypatch)
    await execute(style)
    buy, sell = env.fake.submitted
    assert buy.side == "buy" and sell.side == "sell"
    assert sell.limit_price == plan.target_price


async def test_rollback_reader_can_partition_passive_and_marketable_by_arm(monkeypatch):
    from app.services.level_plan_mock_executor.journal import (
        build_episodes,
        client_order_id,
    )

    env, plan = setup(monkeypatch)
    await execute("both")
    rows = env.recorder.rows.values()
    key = (plan.symbol, plan.version)
    for arm in ("full_score", "full_score_marketable"):
        episode = build_episodes(rows, arm)[key]
        assert episode.entry.client_order_id == client_order_id(
            VENUE, plan.plan_id, plan.version, "entry", 0, arm, env.adapter.account_ref
        )
        assert episode.position == plan.quantity


async def test_report_pairs_restated_plan_rows_by_symbol_and_version(monkeypatch):
    from dataclasses import replace

    env, plan = setup(monkeypatch, ask="100.50")
    start = env.fake.now
    await execute("both")
    restatement = replace(plan, plan_id=plan.plan_id + 1)
    batch = us_payload(restatement)
    batch["scoring_run_id"] = restatement.scoring_run_id
    env.payloads.append(batch)
    env.fake.ask = plan.price_lower
    await execute("both")

    result = level_plan_arm_report.summarize(
        env.recorder.rows.values(),
        venue=VENUE,
        start=start,
        end=start + timedelta(days=1),
    )
    (pair,) = result["marketable_minus_passive_by_plan"]
    assert (pair["symbol"], pair["plan_version"], pair["arm"]) == (
        plan.symbol,
        plan.version,
        "full_score",
    )
    assert pair["plan_ids"] == {
        "passive": restatement.plan_id,
        "marketable": plan.plan_id,
    }


async def test_own_marketable_target_does_not_block_passive_after_style_switch(
    monkeypatch,
):
    env, plan = setup(monkeypatch, ask="100.50")
    await execute("both")
    marketable = env.fake.submitted[0]
    await execute("marketable")
    assert len(env.fake.submitted) == 2
    assert env.fake.submitted[0] == marketable
    assert env.fake.submitted[1].limit_price == plan.target_price

    env.fake.ask = plan.price_lower
    await execute("both")
    buys = [order for order in env.fake.submitted if order.side == "buy"]
    assert len(buys) == 2 and buys[-1].limit_price == plan.price_lower


async def test_marketable_target_protects_position_while_passive_waits(monkeypatch):
    env, plan = setup(monkeypatch, ask="100.50")
    await execute("both")
    _, target = env.fake.submitted
    env.fake.bid = plan.target_price
    env.fake.ask = plan.target_price + Decimal("0.01")
    env.fake.fill(target.client_order_id)
    await execute("both")
    assert env.recorder.rows[target.client_order_id].status == "filled"


async def test_price_only_passive_can_enter_under_full_score_marketable_target(
    monkeypatch,
):
    from app.services.level_plan_mock_executor import runner

    env, plan = setup(monkeypatch)

    async def ranks(_):
        return {plan.symbol: 1}

    monkeypatch.setattr(runner, "read_price_ranks", ranks)
    env.fake.auto_fill = False
    await execute("passive")
    (passive,) = env.fake.submitted
    await env.fake.cancel_order(env.fake.orders[passive.client_order_id].id)
    env.fake.auto_fill = True
    env.fake.ask = Decimal("100.50")

    async def both():
        return await level_plan_mock_executor.run(
            venue=VENUE, confirm=True, arm="both", order_style="both"
        )

    await both()
    env.fake.ask = plan.price_lower
    await both()
    assert any(
        row.strategy_id == "level_plan.v1.price_only.passive" and row.status == "filled"
        for row in env.recorder.rows.values()
    )


@pytest.mark.parametrize(
    ("order_change", "journal_change"),
    [
        ({"client_order_id": None}, {}),
        ({"limit_price": None}, {}),
        ({"limit_price": Decimal("100")}, {"limit_price": "100"}),
        ({"limit_price": Decimal("99.99")}, {"limit_price": "99.99"}),
        ({"client_order_id": "lpm-s0-" + "a" * 22}, {}),
        ({}, {"broker_order_id": "other-broker-id"}),
        ({"status": "pending_replace"}, {}),
        ({}, {"status": "uncertain"}),
        ({}, {"account_ref": "alpaca_paper:foreign"}),
    ],
)
async def test_buy_guard_refuses_unconfirmed_stop_and_crossing_sells(
    monkeypatch, order_change, journal_change
):
    env, plan = setup(monkeypatch, ask="100.50")
    await execute("marketable")
    _, target = env.fake.submitted
    cid = target.client_order_id
    row = env.recorder.rows[cid]
    if "limit_price" in journal_change:
        row.meta["limit_price"] = journal_change["limit_price"]
    for field in ("broker_order_id", "status", "account_ref"):
        if field in journal_change:
            setattr(row, field, journal_change[field])
    env.fake.orders[cid] = env.fake.orders[cid].model_copy(update=order_change)
    env.fake.ask = plan.price_lower
    await env.adapter.quote(plan.symbol)
    refusal = await env.adapter.send_preflight(
        plan.symbol,
        "buy",
        plan.quantity,
        plan.price_lower,
        env.cid("entry"),
        journal_get=env.recorder.get,
    )
    assert refusal == "opposite_open_order"


@pytest.mark.parametrize("delay_cancel", [False, True])
async def test_marketable_stop_waits_for_crossing_passive_entry_to_cancel(
    monkeypatch, delay_cancel
):
    env, plan = setup(monkeypatch, ask="100.50")
    await execute("marketable")
    marketable, target = env.fake.submitted
    env.fake.auto_fill = False
    env.fake.ask = plan.price_lower
    await execute("passive")
    passive = env.fake.submitted[-1]
    assert passive.side == "buy"
    passive_id = passive.client_order_id
    cancel = env.fake.cancel_order

    async def cancel_order(order_id):
        if delay_cancel and env.fake.by_id[order_id] == passive_id:
            return
        await cancel(order_id)

    monkeypatch.setattr(env.fake, "cancel_order", cancel_order)
    env.fake.ask = Decimal("100.25")
    env.fake.bid = plan.stop_price
    await execute("passive")
    if delay_cancel:
        assert env.fake.submitted == [marketable, target, passive]
        (stop,) = [r for r in env.recorder.rows.values() if r.meta["leg"] == "stop"]
        assert stop.status == "planned"
        await cancel(env.fake.orders[passive_id].id)
        env.fake.bid = Decimal("96")
        await execute("passive")

    stop = env.fake.submitted[-1]
    assert (stop.side, stop.limit_price, stop.qty) == (
        "sell",
        plan.stop_price,
        marketable.qty,
    )
    assert env.recorder.rows[passive_id].status == "canceled"
    assert env.fake.cancels == [target.client_order_id, passive_id]


async def test_report_counts_fill_written_by_supported_rollback_image(monkeypatch):
    env, _ = setup(monkeypatch)
    start = env.fake.now
    await execute("passive")
    buy, _ = env.fake.submitted
    entry = env.recorder.rows[buy.client_order_id]
    # The older evidence writer recorded the ID, first fill time and fill qty.
    del entry.meta["broker_observed_at"]
    del entry.meta["entry_fill_prices"]
    result = level_plan_arm_report.summarize(
        env.recorder.rows.values(),
        venue=VENUE,
        start=start,
        end=start + timedelta(days=1),
    )
    passive = result["order_styles"]["passive"]
    assert passive["entries_sent"] == passive["broker_fills"] == 1
    assert passive["fill_rate"] == "1"
