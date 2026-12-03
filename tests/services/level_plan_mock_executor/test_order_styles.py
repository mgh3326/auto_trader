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
    assert paired["plan_id"] == plan.plan_id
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


async def test_both_holds_marketable_target_until_passive_fills(monkeypatch):
    env, plan = setup(monkeypatch, ask="100.50")
    await execute("both")

    (marketable,) = env.fake.submitted
    assert marketable.side == "buy"
    entry = env.recorder.rows[marketable.client_order_id]
    assert entry.meta["target_hold_reason"] == "target_held_for_paired_entry"
    await execute("both")
    assert env.fake.submitted == [marketable]

    env.fake.ask = plan.price_lower
    await execute("both")
    marketable, passive, *targets = env.fake.submitted
    assert passive.side == "buy" and passive.limit_price == plan.price_lower
    assert len(targets) == 2
    assert all(
        order.side == "sell" and order.limit_price == plan.target_price
        for order in targets
    )


async def test_both_keeps_marketable_stop_active_while_target_is_held(monkeypatch):
    env, plan = setup(monkeypatch, ask="100.50")
    await execute("both")
    (marketable,) = env.fake.submitted
    entry = env.recorder.rows[marketable.client_order_id]
    assert entry.meta["target_hold_reason"] == "target_held_for_paired_entry"

    env.fake.bid = plan.stop_price
    await execute("both")
    _, stop = env.fake.submitted
    assert stop.side == "sell" and stop.limit_price == plan.stop_price
    assert stop.qty == marketable.qty
    assert not env.fake.cancels
    assert all(
        row.meta["order_style"] == "marketable" for row in env.recorder.rows.values()
    )


@pytest.mark.parametrize("style", ["passive", "marketable"])
async def test_single_style_places_target_without_waiting_for_peer(monkeypatch, style):
    env, plan = setup(monkeypatch)
    await execute(style)
    buy, sell = env.fake.submitted
    assert buy.side == "buy" and sell.side == "sell"
    assert sell.limit_price == plan.target_price
    assert "target_hold_reason" not in env.recorder.rows[buy.client_order_id].meta
