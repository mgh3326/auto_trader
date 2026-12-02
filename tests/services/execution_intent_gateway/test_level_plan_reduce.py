"""hk 8063 — the level plan issuer accepts ``reduce`` rows (kis_mock / KRX / krx_regular).

What is proven here, each through the real issuer and (where an order is involved) the
real gateway, ``KisMockForwarder`` and v3 plan guard, with only the stores in memory:

1. a reduce row issues a sell intent bound to the scoring run, batch, plan row and
   version, for the broker-proven sellable quantity and never more than is held; a
   hold or watch row issues nothing;
2. a version is delivered one way (``pre_submit`` or ``trigger``); the other is refused;
3. the protective stop is priced inside the bounded floor; the take-profit and the stop
   are separate intents with separate journal keys, and the second never sends while
   the first is working until the cancel is confirmed;
4. a superseded version never issues, a working order is read before it is cancelled,
   and a duplicate or reconnect trigger sends once. Cash is never read for a sell.

The dry replay form is in ``test_level_plan_replay.py``; the SQL columns and CHECKs
run in CI (``test_level_plan_intent_db.py``).
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

import app.mcp_server.tooling.order_execution as order_execution
from app.models.execution_intent import ExecutionIntent
from app.schemas.execution_intent import (
    CancelChild,
    LevelPlanReduceIntentV3,
    SubmitChild,
    contract_digest,
)
from app.services.execution_intent_gateway.decisions import (
    IntentSnapshot,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    DELIVERY_MODES,
    LEGS,
    REDUCE_PRICE_METHOD,
    REDUCE_SIDE,
    REDUCE_TRIGGER_KIND,
    REFUSAL_CODES,
    IssueRequest,
    LevelPlanRefused,
    PriorStatus,
    assess_prior,
    build_reduce_intent,
    cancel_key,
    check_delivery,
    check_reduce_row,
    check_sellable,
    decide_order_price,
    issue_level_plan_intent,
    issue_level_plan_intents,
    krx_session_open,
    reduce_intent_id,
    submit_key,
    trigger_child,
)
from app.services.execution_intent_gateway.plan_binding import (
    snapshot_of_level_plan_reduce,
)
from app.services.execution_intent_gateway.query import Reconciliation
from app.services.level_plans import trigger_rules, v2
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    DAY,
    NOW,
    SCORING_RUN,
    FakeCash,
    fake_close,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import (
    FLOOR,
    HELD,
    OPEN,
    PLANNED,
    REDUCE_REFUSALS,
    STOP,
    TARGET,
    opens_at_nine,
    quote,
    reduce_row,
    stop_quote,
    target_quote,
)
from tests.services.execution_intent_gateway.test_level_plan_trigger import (
    World,
    _cancels,
    _places,
    world,  # noqa: F401  (the fixture of the buy proofs: the real gateway, journal and guard)
)

pytestmark = pytest.mark.unit

RSYMBOL = "234567"
_REAL_PLACE_ORDER = order_execution._place_order_impl


# --- the harness ---------------------------------------------------------------------


def add_reduce(w: World, **overrides: Any) -> Any:
    """Store a reduce row for ``RSYMBOL`` (the world's own buy row is another symbol)."""
    row = reduce_row(**{"symbol": RSYMBOL, **overrides})
    w.table.rows[row.plan_id] = row
    return row


async def issue_reduce(
    w: World,
    plan_id: int = 90020,
    *,
    delivery: str | None = "pre_submit",
    leg: str | None = "target",
    quote: Any = None,
    position: int = HELD,
    sellable: int | None = PLANNED,
    now: Any = NOW,
    cancel: bool = True,
    close: Any = fake_close,
    opened: Any = opens_at_nine,
    acquisition_intent_ids: tuple[UUID, ...] = (),
) -> Any:
    async def send_cancel(child: CancelChild) -> Any:
        return await w.gateway.handle(child, confirm=True)

    return await issue_level_plan_intent(
        w.source,
        w.evidence,
        w.writer,
        request=IssueRequest(
            plan_id=plan_id,
            position=position,
            account_ref=ACCOUNT,
            delivery=delivery,
            leg=leg,
            sellable=sellable,
            quote=quote,
            acquisition_intent_ids=acquisition_intent_ids,
        ),
        now=now,
        funding=w.funding,
        cancel=send_cancel if cancel else None,
        session_close=close,
        session_open=opened,
    )


async def refusal_of(coroutine: Any) -> LevelPlanRefused:
    with pytest.raises(LevelPlanRefused) as refused:
        await coroutine
    return refused.value


@pytest.fixture
def placed(monkeypatch: pytest.MonkeyPatch, world: World) -> list[dict[str, Any]]:  # noqa: F811
    """What reached the broker order function: every keyword of every place call."""
    calls: list[dict[str, Any]] = []
    inner = order_execution._place_order_impl

    async def recording(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return await inner(**kwargs)

    monkeypatch.setattr(order_execution, "_place_order_impl", recording)
    return calls


# --- 1. a reduce row issues a sell intent bound to the version -----------------------


@pytest.mark.asyncio
async def test_a_reduce_row_issues_a_sell_intent_bound_to_the_run_batch_plan_and_version(
    world: World,  # noqa: F811
) -> None:
    row = add_reduce(world)
    issued = await issue_reduce(world)
    intent = issued.intent
    assert isinstance(intent, LevelPlanReduceIntentV3)

    binding = intent.level_plan
    assert (binding.scoring_run_id, binding.batch_id) == (SCORING_RUN, row.batch_id)
    assert (binding.plan_id, binding.plan_version) == (90020, 2)
    assert (binding.market, binding.side) == ("kr", "reduce")
    assert (binding.leg, binding.delivery) == ("target", "pre_submit")
    assert (binding.account_ref, binding.venue, binding.session) == (
        ACCOUNT,
        "KRX",
        "krx_regular",
    )
    # A sell, bounded below by the target and above by the quantity at the target.
    assert (intent.account, intent.venue, intent.symbol) == ("kis_mock", "krx", RSYMBOL)
    assert intent.side == "sell"
    assert (intent.max_quantity, intent.limit_price_krw) == (PLANNED, TARGET)
    assert intent.max_notional_krw == PLANNED * TARGET
    assert intent.max_slippage_bps == 0
    assert (
        intent.inventory.position_at_authorization,
        intent.inventory.min_position_after,
        intent.inventory.max_position_after,
    ) == (HELD, HELD - PLANNED, HELD)
    assert intent.intent_id == reduce_intent_id("kr", RSYMBOL, 2, DAY, "target")
    # The stored form carries the same binding, with no invalidation price.
    snapshot = issued.snapshot
    assert snapshot == snapshot_of_level_plan_reduce(intent)
    assert snapshot.schema_version == 3 and snapshot.side == "sell"
    assert (snapshot.level_plan_id, snapshot.level_plan_batch_id) == (90020, 4101)
    assert snapshot.scoring_run_id == SCORING_RUN
    assert (snapshot.level_plan_side, snapshot.level_plan_leg) == ("reduce", "target")
    assert snapshot.level_plan_delivery == "pre_submit"
    assert snapshot.invalidation_price_krw is None and snapshot.plan_head_id is None
    assert issued.order_price == TARGET and issued.funding is None
    assert world.writer.stored == [intent]


@pytest.mark.parametrize(
    ("position", "sellable", "quantity"),
    [
        (HELD, PLANNED, PLANNED),  # held 120, 20 on other open sells: 100 sellable
        (HELD, 60, 60),  # the broker proves less than the plan: less is sold
        (HELD, 1, 1),
        (150, 150, PLANNED),  # never above the quantity the plan planned
        (PLANNED, PLANNED, PLANNED),
    ],
)
@pytest.mark.asyncio
async def test_the_quantity_is_the_broker_proven_sellable_never_above_plan_or_held(
    world: World,  # noqa: F811
    position: int,
    sellable: int,
    quantity: int,
) -> None:
    add_reduce(world)
    issued = await issue_reduce(world, position=position, sellable=sellable)
    intent = issued.intent
    assert intent.max_quantity == quantity
    assert quantity <= min(position, sellable, PLANNED)
    assert intent.inventory.position_at_authorization == position
    assert intent.inventory.min_position_after == position - quantity >= 0
    assert intent.inventory.max_position_after == position
    assert intent.max_notional_krw == quantity * TARGET


@pytest.mark.parametrize(
    ("position", "sellable", "code"),
    [
        (HELD, None, "sellable_unproven"),
        (HELD, -1, "sellable_unproven"),
        (HELD, HELD + 1, "sellable_unproven"),  # sellable above what is held
        (HELD, True, "sellable_unproven"),  # a bool is not a quantity
        (HELD, 60.0, "sellable_unproven"),
        (HELD, 0, "no_remaining_quantity"),  # held, but every share is on open orders
        (0, 0, "position_invalid"),
        (-1, 0, "position_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_a_sellable_quantity_that_is_not_proven_issues_nothing(
    world: World,  # noqa: F811
    position: int,
    sellable: Any,
    code: str,
) -> None:
    add_reduce(world)
    refused = await refusal_of(
        issue_reduce(world, position=position, sellable=sellable)
    )
    assert refused.code == code
    assert world.writer.stored == [] and world.store.intents == {}
    assert world.spy.sends == []


def test_a_reduce_intent_can_never_authorize_more_than_the_position() -> None:
    row = reduce_row(symbol=RSYMBOL)
    parsed = check_reduce_row(row, now=NOW)
    common: dict[str, Any] = {
        "row": row,
        "parsed": parsed,
        "account_ref": ACCOUNT,
        "issue_day": DAY,
        "session_close": NOW + timedelta(hours=5),
        "delivery": "pre_submit",
        "leg": "target",
        "prior_filled_quantity": 0,
    }
    with pytest.raises(LevelPlanRefused) as above:
        build_reduce_intent(position=50, sellable=51, **common)
    assert above.value.code == "position_invalid"
    # The schema repeats it: a range that leaves the position negative or a sell that
    # raises it does not validate.
    good = build_reduce_intent(position=HELD, sellable=PLANNED, **common).model_dump()
    for inventory in (
        {
            "position_at_authorization": 50,
            "min_position_after": 0,
            "max_position_after": 50,
        },
        {
            "position_at_authorization": HELD,
            "min_position_after": 0,
            "max_position_after": HELD,
        },
        {
            "position_at_authorization": HELD,
            "min_position_after": HELD - PLANNED,
            "max_position_after": HELD + 1,
        },
    ):
        with pytest.raises(ValidationError):
            LevelPlanReduceIntentV3.model_validate({**good, "inventory": inventory})


def test_the_remainder_is_the_plan_less_what_the_same_lineage_already_sold() -> None:
    row = reduce_row(symbol=RSYMBOL)
    parsed = check_reduce_row(row, now=NOW)
    intent = build_reduce_intent(
        row=row,
        parsed=parsed,
        account_ref=ACCOUNT,
        position=80,
        sellable=80,
        prior_filled_quantity=40,
        issue_day=DAY,
        session_close=NOW + timedelta(hours=5),
        delivery="pre_submit",
        leg="stop",
    )
    assert intent.max_quantity == PLANNED - 40
    with pytest.raises(LevelPlanRefused) as sold_out:
        build_reduce_intent(
            row=row,
            parsed=parsed,
            account_ref=ACCOUNT,
            position=80,
            sellable=80,
            prior_filled_quantity=PLANNED,
            issue_day=DAY,
            session_close=NOW + timedelta(hours=5),
            delivery="pre_submit",
            leg="stop",
        )
    assert sold_out.value.code == "no_remaining_quantity"


def test_only_fills_of_the_same_side_reduce_the_remainder() -> None:
    def status(side: str, filled: int) -> PriorStatus:
        return PriorStatus(
            intent_id=reduce_intent_id("kr", RSYMBOL, 1, DAY, "target"),
            reconciliation=Reconciliation(
                reconciled=True, order=None, filled_qty=filled, unresolved=()
            ),
            same_lineage=True,
            side=side,
        )

    statuses = [status("sell", 40), status("buy", 25)]
    assert assess_prior(statuses, side="sell").filled_quantity == 40
    assert assess_prior(statuses, side="buy").filled_quantity == 25
    assert assess_prior(statuses).filled_quantity == 65  # no side named: all of them


# --- a hold or watch row issues nothing ------------------------------------------------


def _hold_row() -> Any:
    fields = v2.derive_long_hold(
        market="kr",
        thesis_state="intact",
        cutoff_at=NOW - timedelta(minutes=8),
        session_date=DAY,
        mock_only=True,
    )
    return reduce_row(
        symbol=RSYMBOL,
        state="watch",
        reason_code="long_horizon_hold",
        horizon=fields.horizon,
        trigger_kind=None,
        trigger_params=None,
        price_method=None,
        price_lower=None,
        price_upper=None,
        price_params=None,
        quantity=None,
    )


def _watch_row() -> Any:
    watch = v2.derive_reduce_watch(
        market="kr", mock_only=True, cutoff_at=NOW - timedelta(minutes=8)
    )
    return reduce_row(
        symbol=RSYMBOL,
        state="watch",
        reason_code="held_quantity_unknown",
        side=watch.side,
        trigger_kind=None,
        trigger_params=None,
        price_method=None,
        price_lower=None,
        price_upper=None,
        price_params=None,
        quantity=None,
    )


@pytest.mark.parametrize("make", [_hold_row, _watch_row], ids=["hold", "watch"])
@pytest.mark.asyncio
async def test_a_hold_or_watch_row_issues_nothing(
    world: World,  # noqa: F811
    make: Any,
) -> None:
    row = make()
    world.table.rows[row.plan_id] = row
    world.events.clear()
    for delivery, leg in (("pre_submit", "target"), ("trigger", "stop")):
        refused = await refusal_of(
            issue_reduce(
                world,
                delivery=delivery,
                leg=leg,
                quote=stop_quote() if delivery == "trigger" else None,
            )
        )
        assert refused.code == "row_not_active"
    assert world.writer.stored == [] and world.store.intents == {}
    assert world.spy.sends == []
    # Nothing was read beyond the row itself: no ledger, no journal, no cash.
    assert [e for e in world.events if not e.startswith("plan:")] == []
    assert world.funding.cash.reads == 0  # type: ignore[attr-defined]


# --- 2. one delivery mode per plan version ---------------------------------------------


@pytest.mark.parametrize("delivery", [None, "", "both", "PRE_SUBMIT", "immediate"])
@pytest.mark.asyncio
async def test_a_reduce_request_without_a_known_delivery_mode_issues_nothing(
    world: World,  # noqa: F811
    delivery: str | None,
) -> None:
    add_reduce(world)
    refused = await refusal_of(issue_reduce(world, delivery=delivery))
    assert refused.code == "delivery_mode_required"
    assert world.writer.stored == []


@pytest.mark.parametrize("leg", [None, "", "both", "stop_loss"])
@pytest.mark.asyncio
async def test_a_reduce_request_without_a_known_leg_issues_nothing(
    world: World,  # noqa: F811
    leg: str | None,
) -> None:
    add_reduce(world)
    refused = await refusal_of(issue_reduce(world, leg=leg))
    assert refused.code == "leg_required"
    assert world.writer.stored == []


@pytest.mark.asyncio
async def test_a_buy_row_takes_no_delivery_mode_leg_or_quote(
    world: World,  # noqa: F811
) -> None:
    for extra in (
        {"delivery": "pre_submit"},
        {"leg": "target"},
        {"sellable": 10},
        {"quote": target_quote()},
    ):
        refused = await refusal_of(
            issue_level_plan_intent(
                world.source,
                world.evidence,
                world.writer,
                request=IssueRequest(
                    plan_id=90001, position=0, account_ref=ACCOUNT, **extra
                ),
                now=NOW,
                funding=world.funding,
                session_close=fake_close,
            )
        )
        assert refused.code == "delivery_not_applicable"
    assert world.writer.stored == []


@pytest.mark.asyncio
async def test_pre_submit_places_the_resting_take_profit_without_a_quote(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    issued = await issue_reduce(world, delivery="pre_submit", leg="target")
    child = trigger_child(issued.snapshot)
    assert (child.quantity, child.limit_price_krw) == (PLANNED, TARGET)
    outcome = await world.gateway.handle(child, confirm=True)
    assert outcome.status == "accepted"
    # One order went to the broker: a limit sell of the sellable quantity at the target.
    assert len(placed) == 1
    assert (placed[0]["side"], placed[0]["order_type"]) == ("sell", "limit")
    assert (placed[0]["symbol"], placed[0]["quantity"], placed[0]["price"]) == (
        RSYMBOL,
        float(PLANNED),
        float(TARGET),
    )
    assert placed[0]["is_mock"] is True and placed[0]["dry_run"] is False


@pytest.mark.asyncio
async def test_the_resting_take_profit_waits_for_the_session_to_open(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    early = OPEN - timedelta(minutes=30)  # 08:30 KST
    refused = await refusal_of(issue_reduce(world, now=early))
    assert refused.code == "session_not_open"
    assert refused.detail["opens_at"] == OPEN.isoformat()
    # At the open it is placed.
    issued = await issue_reduce(world, now=OPEN)
    assert issued.created is True
    # No calendar answer is no placement.
    other = add_reduce(world, plan_id=90021, plan_version=3, symbol="345678")
    refused = await refusal_of(
        issue_reduce(world, plan_id=other.plan_id, opened=lambda _day: None)
    )
    assert refused.code == "calendar_unknown"


@pytest.mark.asyncio
async def test_a_trigger_delivered_take_profit_needs_the_quote_that_fired_it(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    refused = await refusal_of(issue_reduce(world, delivery="trigger", leg="target"))
    assert refused.code == "trigger_required"
    assert world.writer.stored == []

    issued = await issue_reduce(
        world, delivery="trigger", leg="target", quote=target_quote()
    )
    assert issued.created is True and issued.order_price == TARGET
    assert issued.intent.level_plan.delivery == "trigger"  # type: ignore[union-attr]
    # A trigger needs no session-open check: its quote is the proof of the session.
    again = add_reduce(world, plan_id=90030, plan_version=5, symbol="456789")
    early = await issue_reduce(
        world,
        plan_id=again.plan_id,
        delivery="trigger",
        leg="target",
        quote=quote(TARGET, PLANNED, at=OPEN - timedelta(minutes=1)),
        now=OPEN - timedelta(minutes=1),
        opened=lambda _day: pytest.fail("a trigger does not read the open"),
    )
    assert early.created is True


@pytest.mark.asyncio
async def test_a_version_delivered_one_way_refuses_the_other_way(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    first = await issue_reduce(world, delivery="pre_submit", leg="target")
    assert first.created is True

    # The same leg, the same day, the other way: the stored intent says pre_submit.
    same_leg = await refusal_of(
        issue_reduce(world, delivery="trigger", leg="target", quote=target_quote())
    )
    assert same_leg.code == "delivery_mode_conflict"
    assert same_leg.detail["version_delivery"] == "pre_submit"
    # The other leg of the version, the other way: refused from the earlier intent.
    other_leg = await refusal_of(
        issue_reduce(world, delivery="trigger", leg="stop", quote=stop_quote())
    )
    assert other_leg.code == "delivery_mode_conflict"
    assert other_leg.detail["intent_id"] == str(first.intent_id)
    assert list(world.store.intents) == [first.intent_id]
    assert world.spy.sends == []  # the refusals sent and cancelled nothing


@pytest.mark.asyncio
async def test_a_trigger_version_refuses_the_resting_take_profit(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    await issue_reduce(world, delivery="trigger", leg="target", quote=target_quote())
    refused = await refusal_of(issue_reduce(world, delivery="pre_submit", leg="target"))
    assert refused.code == "delivery_mode_conflict"
    assert refused.detail["version_delivery"] == "trigger"


@pytest.mark.asyncio
async def test_a_version_cannot_change_its_delivery_on_the_next_day(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    await issue_reduce(world, delivery="pre_submit", leg="target")
    tomorrow = NOW + timedelta(days=1)
    refused = await refusal_of(
        issue_reduce(
            world,
            delivery="trigger",
            leg="target",
            quote=quote(TARGET, PLANNED, at=tomorrow),
            now=tomorrow,
        )
    )
    assert refused.code == "delivery_mode_conflict"
    # ... and it is refused before the working order of yesterday is read or cancelled.
    assert _cancels(world) == []


@pytest.mark.asyncio
async def test_the_stop_leg_follows_the_versions_delivery_mode(
    world: World,  # noqa: F811
) -> None:
    """The stop is always a trigger; it records the version's mode like the target."""
    add_reduce(world)
    stop = await issue_reduce(
        world, delivery="pre_submit", leg="stop", quote=stop_quote()
    )
    assert stop.intent.level_plan.delivery == "pre_submit"  # type: ignore[union-attr]
    assert stop.intent.level_plan.leg == "stop"  # type: ignore[union-attr]


def test_the_delivery_modes_and_legs_are_the_closed_sets() -> None:
    assert DELIVERY_MODES == frozenset({"pre_submit", "trigger"})
    assert LEGS == frozenset({"target", "stop"})
    assert (REDUCE_SIDE, REDUCE_TRIGGER_KIND, REDUCE_PRICE_METHOD) == (
        "reduce",
        trigger_rules.REDUCE_TRIGGER_KIND,
        trigger_rules.REDUCE_PRICE_METHOD,
    )
    request = IssueRequest(plan_id=1, position=1, account_ref=ACCOUNT)
    with pytest.raises(LevelPlanRefused):
        check_delivery(request)
    assert check_delivery(replace(request, delivery="trigger", leg="stop")) == (
        "trigger",
        "stop",
    )
    assert check_sellable(10, 10) == 10 and check_sellable(10, 0) == 0


# --- 3. the protective stop and the two legs ----------------------------------------------


@pytest.mark.parametrize(
    ("bid", "price"),
    [
        (9_650, 9_650),  # between the floor and the stop: sold into at the bid
        (STOP, STOP),
        (9_620, 9_620),
        (FLOOR, FLOOR),
        (9_500, FLOOR),  # below the floor: not chased, the limit rests at the floor
        (1, FLOOR),
    ],
)
@pytest.mark.asyncio
async def test_the_stop_is_priced_at_the_best_bid_but_never_below_the_bounded_floor(
    world: World,  # noqa: F811
    bid: int,
    price: int,
) -> None:
    add_reduce(world)
    issued = await issue_reduce(
        world, delivery="trigger", leg="stop", quote=quote(bid, 10)
    )
    assert issued.order_price == price >= FLOOR
    intent = issued.intent
    # The stop intent's floor is the bounded floor; its ceiling is the stop.
    assert intent.limit_price_krw == FLOOR
    assert intent.max_notional_krw == PLANNED * STOP
    assert intent.max_slippage_bps == 0
    assert intent.level_plan.leg == "stop"
    child = trigger_child(issued.snapshot, price=issued.order_price)
    assert child.limit_price_krw == price


@pytest.mark.parametrize(
    ("make_quote", "reason"),
    [
        (lambda: quote(10_000, 100), "bid_between_stop_and_target"),
        (lambda: quote(STOP + 10, 100), "bid_between_stop_and_target"),
        (lambda: quote(None), "best_bid_missing"),
        (lambda: quote(9_650, at=NOW - timedelta(seconds=6)), "quote_stale"),
        (lambda: quote(9_650, at=NOW + timedelta(seconds=1)), "quote_from_future"),
        (lambda: quote(9_650, session="us_regular"), "quote_other_session"),
        (lambda: quote(9_650, venue="NXT"), "quote_other_venue"),
    ],
)
@pytest.mark.asyncio
async def test_a_stop_that_did_not_fire_on_a_fresh_quote_of_the_plans_book_issues_nothing(
    world: World,  # noqa: F811
    make_quote: Any,
    reason: str,
) -> None:
    add_reduce(world)
    refused = await refusal_of(
        issue_reduce(world, delivery="trigger", leg="stop", quote=make_quote())
    )
    assert refused.code == "trigger_not_fired"
    assert refused.detail["reason"] == reason
    assert world.writer.stored == [] and world.spy.sends == []


@pytest.mark.asyncio
async def test_a_quote_that_fires_the_other_leg_does_not_issue_this_one(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    # The bid fell to the stop: a take-profit request for it is not fired.
    refused = await refusal_of(
        issue_reduce(world, delivery="trigger", leg="target", quote=stop_quote())
    )
    assert (refused.code, refused.detail["reason"]) == (
        "trigger_not_fired",
        "leg_mismatch",
    )
    assert refused.detail["fired"] == "stop"
    # The bid at the target without the depth it needs does not fire the take-profit.
    thin = await refusal_of(
        issue_reduce(
            world, delivery="trigger", leg="target", quote=quote(TARGET, PLANNED - 1)
        )
    )
    assert (thin.code, thin.detail["reason"]) == (
        "trigger_not_fired",
        "bid_depth_below_quantity",
    )
    assert world.writer.stored == []


@pytest.mark.asyncio
async def test_a_stop_below_its_floor_or_above_its_ceiling_is_refused_by_the_gateway(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    stop = await issue_reduce(world, delivery="trigger", leg="stop", quote=stop_quote())
    intent_id = stop.intent_id

    def child(key: str, price: int) -> SubmitChild:
        return SubmitChild(
            action="submit",
            intent_id=intent_id,
            idempotency_key=key,
            quantity=PLANNED,
            limit_price_krw=price,
        )

    below = await world.gateway.handle(
        child("lps:below-floor", FLOOR - 10), confirm=True
    )
    assert (below.status, below.reason) == ("refused", "price_outside_bound")
    above = await world.gateway.handle(child("lps:above-stop", STOP + 10), confirm=True)
    assert (above.status, above.reason) == ("refused", "notional_cap_exceeded")
    assert world.spy.sends == []
    ok = await world.gateway.handle(child(submit_key(intent_id), FLOOR), confirm=True)
    assert ok.status == "accepted" and len(_places(world)) == 1


@pytest.mark.asyncio
async def test_a_take_profit_below_the_target_is_refused_by_the_gateway(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    target = await issue_reduce(world)
    low = SubmitChild(
        action="submit",
        intent_id=target.intent_id,
        idempotency_key="lps:below-target",
        quantity=PLANNED,
        limit_price_krw=TARGET - 10,
    )
    refused = await world.gateway.handle(low, confirm=True)
    assert (refused.status, refused.reason) == ("refused", "price_outside_bound")
    assert world.spy.sends == []


def test_a_stop_order_is_sent_at_the_triggered_price_never_below_its_floor() -> None:
    row = reduce_row(symbol=RSYMBOL)
    parsed = check_reduce_row(row, now=NOW)

    def intent(leg: str) -> IntentSnapshot:
        return snapshot_of_level_plan_reduce(
            build_reduce_intent(
                row=row,
                parsed=parsed,
                account_ref=ACCOUNT,
                position=HELD,
                sellable=PLANNED,
                prior_filled_quantity=0,
                issue_day=DAY,
                session_close=NOW + timedelta(hours=5),
                delivery="trigger",
                leg=leg,
            )
        )

    stop, target = intent("stop"), intent("target")
    with pytest.raises(ValueError, match="stop leg"):
        trigger_child(stop)  # the floor is not an order price
    with pytest.raises(ValueError, match="below its floor"):
        trigger_child(stop, price=FLOOR - 10)
    assert trigger_child(stop, price=9_650).limit_price_krw == 9_650
    assert trigger_child(target).limit_price_krw == TARGET  # a resting take-profit
    assert trigger_child(target).idempotency_key == f"lps:{target.intent_id}"
    assert trigger_child(stop, price=9_650).idempotency_key == f"lps:{stop.intent_id}"


@pytest.mark.asyncio
async def test_the_two_legs_are_separate_intents_with_separate_journal_keys(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    target = await issue_reduce(
        world, delivery="trigger", leg="target", quote=target_quote()
    )
    stop = await issue_reduce(world, delivery="trigger", leg="stop", quote=stop_quote())
    # Nothing here sent an order, so neither leg waits for the other at issue time.
    assert target.created is True and stop.created is True
    assert target.intent_id == reduce_intent_id("kr", RSYMBOL, 2, DAY, "target")
    assert stop.intent_id == reduce_intent_id("kr", RSYMBOL, 2, DAY, "stop")
    assert stop.intent_id != target.intent_id
    assert submit_key(stop.intent_id) != submit_key(target.intent_id)
    # One version, one day: two intents; another version or day is another pair.
    assert reduce_intent_id("kr", RSYMBOL, 3, DAY, "target") != target.intent_id
    assert reduce_intent_id("kr", RSYMBOL, 2, DAY + timedelta(days=1), "target") != (
        target.intent_id
    )
    assert (stop.intent.level_plan.leg, target.intent.level_plan.leg) == (  # type: ignore[union-attr]
        "stop",
        "target",
    )


@pytest.mark.asyncio
async def test_the_stop_never_sends_beside_a_working_take_profit_until_the_cancel_is_confirmed(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    target = await issue_reduce(world, delivery="pre_submit", leg="target")
    target_child = trigger_child(target.snapshot)
    resting = await world.gateway.handle(target_child, confirm=True)
    assert resting.status == "accepted" and resting.broker_order_id is not None
    order_no = resting.broker_order_id
    world.evidence.working(target_child.idempotency_key, order_no)
    assert len(placed) == 1

    # 1. The stop fires. The issuer reads the order, cancels it once, issues nothing.
    world.events.clear()
    refused = await refusal_of(
        issue_reduce(
            world, delivery="pre_submit", leg="stop", quote=stop_quote(), sellable=0
        )
    )
    assert refused.code == "prior_order_working"
    key = cancel_key(target.intent_id, target_child.idempotency_key)
    assert world.events.index(f"read:{target.intent_id}") < world.events.index(
        f"journal:sending:{key}"
    )
    assert _cancels(world) == [f"cancel:{order_no}"]
    assert list(world.store.intents) == [target.intent_id]  # no stop intent
    assert len(placed) == 1  # and no stop order

    # 2. A journal "cancel accepted" is not a settled order: the ledger decides.
    waiting = await refusal_of(
        issue_reduce(
            world, delivery="pre_submit", leg="stop", quote=stop_quote(), sellable=0
        )
    )
    assert waiting.code == "prior_intent_unsettled"
    assert _cancels(world) == [f"cancel:{order_no}"] and len(placed) == 1

    # 3. The broker confirmed the cancel and the ledger reconciled it: the stop issues.
    world.settle(target_child.idempotency_key, order_no, filled=0)
    stop = await issue_reduce(
        world, delivery="pre_submit", leg="stop", quote=stop_quote(9_650)
    )
    assert stop.created is True and stop.order_price == 9_650
    assert stop.intent_id != target.intent_id
    stop_child = trigger_child(stop.snapshot, price=stop.order_price)
    assert stop_child.idempotency_key != target_child.idempotency_key
    sent = await world.gateway.handle(stop_child, confirm=True)
    assert sent.status == "accepted"
    assert [(c["side"], c["price"]) for c in placed] == [
        ("sell", float(TARGET)),
        ("sell", 9_650.0),
    ]
    assert len(_cancels(world)) == 1  # the one cancel, sent once


@pytest.mark.asyncio
async def test_a_partly_filled_take_profit_leaves_only_the_remainder_to_the_stop(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    target = await issue_reduce(world, delivery="pre_submit", leg="target")
    child = trigger_child(target.snapshot)
    resting = await world.gateway.handle(child, confirm=True)
    order_no = resting.broker_order_id
    assert order_no is not None
    world.evidence.working(child.idempotency_key, order_no, filled=40)
    refused = await refusal_of(
        issue_reduce(
            world,
            delivery="pre_submit",
            leg="stop",
            quote=stop_quote(),
            position=80,
            sellable=0,
        )
    )
    assert refused.code == "prior_order_working"
    world.settle(child.idempotency_key, order_no, filled=40)

    # The broker now holds 80 and 80 are sellable; the plan planned 100, 40 are sold.
    stop = await issue_reduce(
        world,
        delivery="pre_submit",
        leg="stop",
        quote=stop_quote(),
        position=80,
        sellable=80,
    )
    assert stop.prior_filled_quantity == 40
    assert stop.intent.max_quantity == PLANNED - 40  # type: ignore[union-attr]
    assert stop.intent.inventory.min_position_after == 80 - 60  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_the_gateway_alone_refuses_a_stop_beside_a_working_take_profit(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    """Defense in depth: the issuer is bypassed and the stop intent is stored directly.

    The gateway's own ``prior_intent_unsettled`` rule sees the other intent on the lock
    identity with an order the ledger has not finished and refuses the submit before
    anything reaches the broker.
    """
    row = add_reduce(world)
    target = await issue_reduce(world, delivery="pre_submit", leg="target")
    target_child = trigger_child(target.snapshot)
    resting = await world.gateway.handle(target_child, confirm=True)
    assert resting.broker_order_id is not None
    world.evidence.working(target_child.idempotency_key, resting.broker_order_id)
    world.facts.terminal[target_child.idempotency_key] = False

    stop_intent = build_reduce_intent(
        row=row,
        parsed=check_reduce_row(row, now=NOW),
        account_ref=ACCOUNT,
        position=HELD,
        sellable=PLANNED,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=NOW + timedelta(hours=5),
        delivery="pre_submit",
        leg="stop",
    )
    await world.writer.store_intent(stop_intent, now=NOW)
    outcome = await world.gateway.handle(
        SubmitChild(
            action="submit",
            intent_id=stop_intent.intent_id,
            idempotency_key=submit_key(stop_intent.intent_id),
            quantity=PLANNED,
            limit_price_krw=9_650,
        ),
        confirm=True,
    )
    assert (outcome.status, outcome.reason) == ("refused", "prior_intent_unsettled")
    assert len(placed) == 1  # only the take-profit ever reached the broker

    # Once the cancel is confirmed and the ledger finished the order, it may send.
    world.settle(target_child.idempotency_key, resting.broker_order_id)
    allowed = await world.gateway.handle(
        SubmitChild(
            action="submit",
            intent_id=stop_intent.intent_id,
            idempotency_key="lps:stop-after-settle",
            quantity=PLANNED,
            limit_price_krw=9_650,
        ),
        confirm=True,
    )
    assert allowed.status == "accepted" and len(placed) == 2


# --- a rebuilt plan and a re-planned version (mergewake findings on #2896) --------------


def _row_of(plan: Any, *, plan_id: int, version: int) -> Any:
    """The stored row of a plan the producer built (``held.plan_held``)."""
    fields = plan.v2
    return plan_row(
        plan_id=plan_id,
        plan_version=version,
        symbol=plan.symbol,
        state=plan.state,
        reason_code=plan.reason_code,
        session=fields.session,
        venue=fields.venue,
        account_type=fields.account_type,
        side=fields.side,
        rule_version=fields.rule_version,
        horizon=fields.horizon,
        trigger_kind=fields.trigger_kind,
        trigger_params=fields.trigger_params,
        price_method=fields.price_method,
        price_lower=fields.price_lower,
        price_upper=fields.price_upper,
        price_params=fields.price_params,
        quantity=plan.quantity,
        valid_until=plan.valid_until,
        invalidation_price=plan.invalidation_price,
        stop_price=plan.stop_price,
        sell_target_price=plan.sell_target_price,
        mock_only=plan.mock_only,
        data_cutoff=plan.data_cutoff,
    )


@pytest.mark.asyncio
async def test_a_plan_rebuilt_while_the_take_profit_rests_still_lets_the_stop_issue(
    world: World,  # noqa: F811
) -> None:
    """take-profit rests -> the plan is rebuilt -> the stop fires.

    The reservation reader no longer counts the issuer's own resting order (see
    ``test_held_readers``), so the rebuild plans the same row and the producer keeps
    its version. Counted, the same position would be fully reserved, the rebuild would
    be a watch row on a new version, and the stop could be issued from neither: the old
    version is stale and the new row is not active.
    """
    from app.services.level_plans import held as held_plans
    from tests.services.level_plans.test_held import _held, _request

    first = held_plans.plan_held(
        _request(symbol=RSYMBOL), _held(reserved_quantity=Decimal(20))
    ).plan
    assert first.state == "active" and first.quantity == Decimal(100)
    row = _row_of(first, plan_id=90050, version=2)
    world.table.rows[row.plan_id] = row

    target = await issue_reduce(world, plan_id=row.plan_id, position=120, sellable=100)
    child = trigger_child(target.snapshot)
    resting = await world.gateway.handle(child, confirm=True)
    assert resting.broker_order_id is not None
    world.evidence.working(child.idempotency_key, resting.broker_order_id)

    # The ledger now holds our order (the gateway's correlation id on a row whose intent
    # is a reduce leg). Read the reservation the way the producer does: ours is left
    # out, the other 20 shares on an unrelated order stay.
    from app.services.level_plans import readers
    from tests.services.level_plans.test_held_readers import (
        CUTOFF,
        SqliteReservationDb,
    )

    db = SqliteReservationDb(
        [
            {
                "symbol": RSYMBOL,
                "quantity": 100,
                "correlation_id": f"intent-gateway:{child.idempotency_key}",
            },
            {"symbol": RSYMBOL, "quantity": 20, "correlation_id": "manual-1"},
        ],
        intents=[(target.snapshot.intent_id, "reduce")],
    )
    reserved = (
        await readers.sell_reservations(db, "kr", CUTOFF, kis_mock_only=True)
    ).by_symbol[RSYMBOL]
    assert reserved == Decimal(20)

    rebuilt = held_plans.plan_held(
        _request(symbol=RSYMBOL), _held(reserved_quantity=reserved)
    ).plan
    assert rebuilt == first

    # The rebuilt row is stored again under the same version: the stop fires through it.
    restated = _row_of(rebuilt, plan_id=90051, version=2)
    world.table.rows[restated.plan_id] = restated
    stop_request: dict[str, Any] = {
        "plan_id": restated.plan_id,
        "delivery": "pre_submit",
        "leg": "stop",
        "quote": quote(9_700, 10),
        "position": 120,
    }
    refused = await refusal_of(issue_reduce(world, sellable=0, **stop_request))
    assert refused.code == "prior_order_working"  # the resting take-profit is cancelled
    assert _cancels(world) == [f"cancel:{resting.broker_order_id}"]
    world.settle(child.idempotency_key, resting.broker_order_id)
    stop = await issue_reduce(world, sellable=120, **stop_request)
    assert stop.created is True
    assert stop.intent.max_quantity == 100  # type: ignore[union-attr]
    assert stop.order_price == 9_700


@pytest.mark.asyncio
async def test_a_replanned_version_is_not_charged_the_fills_the_replan_already_removed(
    world: World,  # noqa: F811
) -> None:
    """v1 plans 100 and sells 40; v2 is built from the 60 still held.

    v2's quantity is already net of the 40, so taking them off again would leave 20
    shares without a stop for the whole version (its intent id cannot be topped up).
    """
    add_reduce(world)  # version 2, planned 100
    target = await issue_reduce(world)
    child = trigger_child(target.snapshot)
    resting = await world.gateway.handle(child, confirm=True)
    assert resting.broker_order_id is not None
    world.evidence.working(child.idempotency_key, resting.broker_order_id, filled=40)

    replanned = add_reduce(world, plan_id=90041, plan_version=3, quantity=Decimal(60))
    request: dict[str, Any] = {
        "plan_id": replanned.plan_id,
        "delivery": "pre_submit",
        "leg": "stop",
        "quote": stop_quote(),
        "position": 60,
    }
    refused = await refusal_of(issue_reduce(world, sellable=0, **request))
    assert refused.code == "prior_order_working"
    world.settle(child.idempotency_key, resting.broker_order_id, filled=40)

    stop = await issue_reduce(world, sellable=60, **request)
    assert stop.prior_filled_quantity == 0
    assert stop.intent.max_quantity == 60  # type: ignore[union-attr]
    assert stop.intent.inventory.min_position_after == 0  # type: ignore[union-attr]


def test_only_fills_of_the_same_version_count_for_a_reduce() -> None:
    from app.services.execution_intent_gateway.level_plan_source import PriorIntent

    row = reduce_row(symbol=RSYMBOL, plan_version=3)

    def prior(version: int) -> PriorIntent:
        row_v = reduce_row(symbol=RSYMBOL, plan_version=version)
        intent = snapshot_of_level_plan_reduce(
            build_reduce_intent(
                row=row_v,
                parsed=check_reduce_row(row_v, now=NOW),
                account_ref=ACCOUNT,
                position=HELD,
                sellable=PLANNED,
                prior_filled_quantity=0,
                issue_day=DAY,
                session_close=NOW + timedelta(hours=5),
                delivery="pre_submit",
                leg="target",
            )
        )
        return PriorIntent(intent=intent, children=(), batch_session_date=DAY)

    # The same batch day, two versions: the rule is the version, not the day.
    assert prior(2).intent.plan_version != row.plan_version
    assert prior(3).intent.plan_version == row.plan_version


# --- the reduce row's own numbers ------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"price_lower": Decimal("9610.5")}, "price_not_whole_krw"),
        ({"price_upper": Decimal("10900.5")}, "price_not_whole_krw"),
        ({"stop_price": None}, "price_not_whole_krw"),
        ({"stop_price": Decimal("0")}, "price_not_whole_krw"),
        ({"price_lower": Decimal("9800")}, "price_zone_invalid"),  # floor above stop
        ({"stop_price": Decimal("10900")}, "price_zone_invalid"),  # stop at the target
        ({"quantity": Decimal("99.5")}, "quantity_not_whole"),
        ({"quantity": None}, "quantity_not_whole"),
        ({"valid_until": NOW}, "row_expired"),
        ({"state": "watch", "reason_code": "long_horizon_hold"}, "row_not_active"),
        ({"horizon": "long"}, "horizon_not_supported"),
        ({"trigger_kind": "ask_at_or_below"}, "trigger_not_supported"),
        ({"price_method": "limit_at_plan"}, "price_method_not_supported"),
        ({"account_type": "live", "mock_only": False}, "account_type_not_mock"),
        ({"session": "nxt_pre"}, "session_not_supported"),
        ({"venue": "NXT"}, "venue_not_supported"),
        ({"market": "kr_nxt"}, "market_not_supported"),
        ({"symbol": "12345"}, "symbol_invalid"),
        ({"scoring_run_id": None}, "scoring_run_missing"),
        ({"rule_version": None}, "row_not_v2"),
        # The row's own record of its legs must agree with its prices.
        ({"sell_target_price": None}, "reduce_bounds_invalid"),
        ({"sell_target_price": Decimal("11000")}, "reduce_bounds_invalid"),
        ({"price_params": None}, "reduce_bounds_invalid"),
        (
            {"price_params": {"stop_price": "9600", "max_slippage_bps": "100"}},
            "reduce_bounds_invalid",
        ),
        (
            {"price_params": {"stop_price": "9700", "max_slippage_bps": "50"}},
            "reduce_bounds_invalid",  # the floor is looser than the declared 50 bp
        ),
        (
            {"price_params": {"stop_price": "9700", "max_slippage_bps": "x"}},
            "reduce_bounds_invalid",
        ),
        ({"trigger_params": None}, "reduce_bounds_invalid"),
    ],
)
def test_a_reduce_row_that_is_not_issuable_is_refused(
    overrides: dict[str, Any], code: str
) -> None:
    row = reduce_row(**{"symbol": RSYMBOL, **overrides})
    with pytest.raises(LevelPlanRefused) as refused:
        check_reduce_row(row, now=NOW)
    assert refused.value.code == code


def test_a_trigger_that_disagrees_with_the_rows_prices_is_refused() -> None:
    base = reduce_row(symbol=RSYMBOL).trigger_params or {}
    for key, value in (("target_price", "11000"), ("stop_price", "9600")):
        row = reduce_row(symbol=RSYMBOL, trigger_params={**base, key: value})
        with pytest.raises(LevelPlanRefused) as refused:
            check_reduce_row(row, now=NOW)
        assert refused.value.code == "reduce_bounds_invalid"
        assert refused.value.detail["field"] == key
    missing = {k: v for k, v in base.items() if k != "min_bid_depth"}
    with pytest.raises(LevelPlanRefused) as refused:
        check_reduce_row(reduce_row(symbol=RSYMBOL, trigger_params=missing), now=NOW)
    assert refused.value.code == "reduce_bounds_invalid"


def test_the_stored_row_the_producer_writes_for_a_reduce_is_issuable() -> None:
    row = reduce_row(symbol=RSYMBOL)
    parsed = check_reduce_row(row, now=NOW)
    assert (parsed.floor, parsed.stop, parsed.target) == (FLOOR, STOP, TARGET)
    assert parsed.approved == PLANNED and parsed.scoring_run_id == SCORING_RUN
    # The floor is the rule's own: ceil_tick(stop x (1 - 100 bp)) on the KRX grid.
    assert FLOOR == int(
        trigger_rules.reduce_rule(
            market="kr",
            session="krx_regular",
            venue="KRX",
            target=Decimal(TARGET),
            stop=Decimal(STOP),
            quantity=Decimal(PLANNED),
            held_quantity=Decimal(HELD),
        ).price_lower
    )
    assert (
        decide_order_price(
            row, parsed, delivery="pre_submit", leg="target", quote=None, now=NOW
        )
        == TARGET
    )


# --- 4. superseded versions, status before cancel, duplicates ----------------------------


@pytest.mark.asyncio
async def test_a_superseded_reduce_version_issues_nothing_and_reads_no_order(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    world.table.add(plan_id=90021, symbol=RSYMBOL)  # a newer version of the symbol
    world.events.clear()
    for delivery, leg, q in (
        ("pre_submit", "target", None),
        ("trigger", "stop", stop_quote()),
    ):
        refused = await refusal_of(
            issue_reduce(world, delivery=delivery, leg=leg, quote=q)
        )
        assert refused.code == "plan_version_stale"
    assert world.writer.stored == [] and world.spy.sends == []
    assert not [e for e in world.events if e.startswith(("read:", "journal:"))]


@pytest.mark.asyncio
async def test_a_reduce_intent_issued_before_a_newer_version_cannot_send(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    issued = await issue_reduce(world)
    world.table.add(plan_id=90021, symbol=RSYMBOL)
    outcome = await world.gateway.handle(trigger_child(issued.snapshot), confirm=True)
    assert (outcome.status, outcome.reason) == ("refused", "plan_version_stale")
    assert world.spy.sends == []


@pytest.mark.asyncio
async def test_a_newer_version_replaces_the_working_take_profit_after_a_status_read(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    old = await issue_reduce(world)
    old_child = trigger_child(old.snapshot)
    resting = await world.gateway.handle(old_child, confirm=True)
    assert resting.broker_order_id is not None
    world.evidence.working(old_child.idempotency_key, resting.broker_order_id)

    newer = world.table.add(
        plan_id=90022,
        symbol=RSYMBOL,
        **{
            k: getattr(reduce_row(), k)
            for k in (
                "side",
                "rule_version",
                "trigger_kind",
                "trigger_params",
                "price_method",
                "price_lower",
                "price_upper",
                "price_params",
                "quantity",
                "stop_price",
                "sell_target_price",
                "invalidation_price",
            )
        },
    )
    world.events.clear()
    refused = await refusal_of(issue_reduce(world, plan_id=newer.plan_id))
    assert refused.code == "prior_order_working"
    key = cancel_key(old.intent_id, old_child.idempotency_key)
    assert world.events.index(f"read:{old.intent_id}") < world.events.index(
        f"journal:sending:{key}"
    )
    assert _cancels(world) == [f"cancel:{resting.broker_order_id}"]
    assert len(placed) == 1 and list(world.store.intents) == [old.intent_id]

    world.settle(old_child.idempotency_key, resting.broker_order_id)
    replacement = await issue_reduce(world, plan_id=newer.plan_id)
    assert replacement.created is True
    assert replacement.intent_id != old.intent_id


@pytest.mark.asyncio
async def test_an_unreadable_prior_order_blocks_a_reduce_with_no_cancel(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    old = await issue_reduce(world)
    child = trigger_child(old.snapshot)
    resting = await world.gateway.handle(child, confirm=True)
    assert resting.status == "accepted"
    # No ledger row for the order: its state is unknown, so nothing is cancelled.
    refused = await refusal_of(
        issue_reduce(world, delivery="pre_submit", leg="stop", quote=stop_quote())
    )
    assert refused.code == "prior_order_status_unknown"
    assert _cancels(world) == []


@pytest.mark.asyncio
async def test_a_duplicate_trigger_sends_once(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    first = await issue_reduce(
        world, delivery="trigger", leg="target", quote=target_quote()
    )
    child = trigger_child(first.snapshot, price=first.order_price)
    sent = await world.gateway.handle(child, confirm=True)

    again = await issue_reduce(
        world, delivery="trigger", leg="target", quote=target_quote()
    )
    assert again.created is False and again.intent_id == first.intent_id
    replay_child = trigger_child(again.snapshot)
    assert replay_child == child
    replay = await world.gateway.handle(replay_child, confirm=True)

    assert sent.status == "accepted" and replay.replayed is True
    assert replay.child_id == sent.child_id
    assert len(placed) == 1 and len(world.writer.stored) == 1
    assert [c.idempotency_key for c in world.store.children] == [child.idempotency_key]


@pytest.mark.asyncio
async def test_a_reconnect_replay_in_a_new_process_sends_once(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    issued = await issue_reduce(world)
    child = trigger_child(issued.snapshot)
    first = await world.gateway.handle(child, confirm=True)
    assert first.status == "accepted"

    reconnected = world.new_gateway()
    replay = await reconnected.handle(trigger_child(issued.snapshot), confirm=True)
    assert replay.status == "accepted" and replay.replayed is True
    assert replay.broker_order_id == first.broker_order_id
    assert len(placed) == 1


@pytest.mark.asyncio
async def test_a_second_event_of_the_same_leg_under_another_key_cannot_send_again(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    issued = await issue_reduce(world)
    child = trigger_child(issued.snapshot)
    assert (await world.gateway.handle(child, confirm=True)).status == "accepted"
    stray = SubmitChild(
        action="submit",
        intent_id=issued.intent_id,
        idempotency_key=f"{submit_key(issued.intent_id)}-event-2",
        quantity=1,
        limit_price_krw=TARGET,
    )
    outcome = await world.gateway.handle(stray, confirm=True)
    assert (outcome.status, outcome.reason) == ("refused", "quantity_cap_exceeded")
    assert len(placed) == 1


@pytest.mark.asyncio
async def test_a_changed_price_under_the_same_key_is_a_conflict_not_a_second_order(
    world: World,  # noqa: F811
    placed: list[dict[str, Any]],
) -> None:
    add_reduce(world)
    issued = await issue_reduce(
        world, delivery="trigger", leg="stop", quote=stop_quote(9_650)
    )
    child = trigger_child(issued.snapshot, price=9_650)
    assert (await world.gateway.handle(child, confirm=True)).status == "accepted"
    other_price = trigger_child(issued.snapshot, price=9_640)
    conflict = await world.gateway.handle(other_price, confirm=True)
    assert conflict.status == "conflict"
    assert len(placed) == 1


@pytest.mark.asyncio
async def test_a_sell_needs_no_cash_and_never_enters_the_funding_round(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    cash = FakeCash(error="cash_unreadable")
    world.funding = replace(world.funding, cash=cash)
    issued = await issue_reduce(world)
    assert issued.created is True and issued.funding is None
    assert cash.reads == 0


@pytest.mark.asyncio
async def test_a_batch_of_reduces_dedupes_one_leg_and_funds_nobody(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    request = IssueRequest(
        plan_id=90020,
        position=HELD,
        account_ref=ACCOUNT,
        delivery="pre_submit",
        leg="target",
        sellable=PLANNED,
    )
    entries = await issue_level_plan_intents(
        world.source,
        world.evidence,
        world.writer,
        requests=[request, request],
        now=NOW,
        funding=world.funding,
        session_close=fake_close,
        session_open=opens_at_nine,
    )
    first, second = entries
    assert first.result is not None and first.result.created is True
    assert second.result is not None and second.result.created is False
    assert first.result.intent_id == second.result.intent_id
    assert len(world.writer.stored) == 1
    assert world.funding.cash.reads == 0  # type: ignore[attr-defined]


# --- the issuer stays inside the account, venue and session it is allowed ------------------


@pytest.mark.asyncio
async def test_the_session_has_to_be_open_for_every_reduce_leg(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    after_close = NOW + timedelta(hours=6)  # 16:00 KST
    for delivery, leg, q in (
        ("pre_submit", "target", None),
        ("trigger", "stop", quote(9_650, 10, at=after_close)),
    ):
        refused = await refusal_of(
            issue_reduce(world, delivery=delivery, leg=leg, quote=q, now=after_close)
        )
        assert refused.code == "session_closed"
    unknown = await refusal_of(
        issue_reduce(world, close=lambda _day: ("unknown", None))
    )
    assert unknown.code == "calendar_unknown"


def test_the_real_calendar_gives_the_open_of_a_trading_day_and_nothing_for_a_holiday() -> (
    None
):
    from datetime import date

    assert krx_session_open(date(2026, 12, 2)) == OPEN
    assert krx_session_open(date(2026, 12, 5)) is None  # a Saturday


# --- the vocabulary ------------------------------------------------------------------------


def test_every_new_refusal_code_is_in_the_closed_vocabulary_and_exercised_here() -> (
    None
):
    assert REDUCE_REFUSALS <= REFUSAL_CODES
    exercised = {
        "delivery_mode_required",  # test_a_reduce_request_without_a_known_delivery_mode
        "delivery_mode_conflict",  # test_a_version_delivered_one_way_refuses_the_other
        "delivery_not_applicable",  # test_a_buy_row_takes_no_delivery_mode_leg_or_quote
        "leg_required",  # test_a_reduce_request_without_a_known_leg
        "trigger_required",  # test_a_trigger_delivered_take_profit_needs_the_quote
        "trigger_not_fired",  # test_a_stop_that_did_not_fire
        "session_not_open",  # test_the_resting_take_profit_waits_for_the_session
        "sellable_unproven",  # test_a_sellable_quantity_that_is_not_proven
        "reduce_bounds_invalid",  # test_a_reduce_row_that_is_not_issuable_is_refused
    }
    assert exercised == REDUCE_REFUSALS


# --- the schema and the stored columns ---------------------------------------------------


def _good_intent() -> dict[str, Any]:
    row = reduce_row(symbol=RSYMBOL)
    return build_reduce_intent(
        row=row,
        parsed=check_reduce_row(row, now=NOW),
        account_ref=ACCOUNT,
        position=HELD,
        sellable=PLANNED,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=NOW + timedelta(hours=5),
        delivery="pre_submit",
        leg="target",
    ).model_dump()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("side",), "buy"),
        (("max_slippage_bps",), 1),
        (("max_notional_krw",), PLANNED * TARGET - 1),
        (("level_plan", "side"), "buy"),
        (("level_plan", "leg"), "both"),
        (("level_plan", "delivery"), "now"),
        (("level_plan", "venue"), "NXT"),
        (("level_plan", "session"), "nxt_pre"),
        (("level_plan", "invalidation_price_krw"), 9_600),  # a reduce has none
    ],
)
def test_the_reduce_schema_refuses_what_it_does_not_bind(
    path: tuple[str, ...], value: Any
) -> None:
    data = _good_intent()
    target = data
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        LevelPlanReduceIntentV3.model_validate(data)


def test_the_reduce_digest_is_a_function_of_the_binding_and_the_leg() -> None:
    data = _good_intent()
    intent = LevelPlanReduceIntentV3.model_validate(data)
    assert contract_digest(intent) == contract_digest(
        LevelPlanReduceIntentV3.model_validate(data)
    )
    stop = {**data, "level_plan": {**data["level_plan"], "leg": "stop"}}
    assert contract_digest(LevelPlanReduceIntentV3.model_validate(stop)) != (
        contract_digest(intent)
    )
    trigger = {**data, "level_plan": {**data["level_plan"], "delivery": "trigger"}}
    assert contract_digest(LevelPlanReduceIntentV3.model_validate(trigger)) != (
        contract_digest(intent)
    )


class _Session:
    """Just enough of a session for ``store_intent``: records the insert."""

    def __init__(self, digest: str) -> None:
        self.digest = digest
        self.statements: list[Any] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)

    async def scalar(self, _statement: Any) -> str:
        return self.digest

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_the_sql_store_writes_the_reduce_binding_columns() -> None:
    from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore

    intent = LevelPlanReduceIntentV3.model_validate(_good_intent())
    session = _Session(contract_digest(intent))
    store = SqlAlchemyGatewayStore(lambda: session)  # type: ignore[arg-type,return-value]
    await store.store_intent(intent, now=NOW)

    [statement] = session.statements
    values = statement.compile().params
    assert values["level_plan_id"] == 90020 and values["level_plan_batch_id"] == 4101
    assert values["scoring_run_id"] == SCORING_RUN
    assert values["level_plan_side"] == "reduce"
    assert values["level_plan_leg"] == "target"
    assert values["level_plan_delivery"] == "pre_submit"
    assert values["side"] == "sell" and values["invalidation_price_krw"] is None
    assert values["plan_version"] == 2 and values["plan_account_ref"] == ACCOUNT
    assert values["max_slippage_bps"] == 0
    assert (
        values["position_at_authorization"],
        values["min_position_after"],
        values["max_position_after"],
    ) == (HELD, HELD - PLANNED, HELD)
    assert "plan_head_id" not in values


def test_the_stored_intent_reads_back_as_the_same_snapshot() -> None:
    from app.services.execution_intent_gateway.store import _intent_snapshot

    intent = LevelPlanReduceIntentV3.model_validate(_good_intent())
    row = ExecutionIntent(
        id=intent.intent_id,
        schema_version=3,
        strategy=intent.strategy,
        account=intent.account,
        venue=intent.venue,
        symbol=intent.symbol,
        side=intent.side,
        max_quantity=intent.max_quantity,
        max_notional_krw=intent.max_notional_krw,
        limit_price_krw=intent.limit_price_krw,
        max_slippage_bps=0,
        position_at_authorization=HELD,
        min_position_after=HELD - PLANNED,
        max_position_after=HELD,
        expires_at=intent.expires_at,
        plan_version=2,
        plan_account_ref=ACCOUNT,
        plan_venue="KRX",
        plan_session="krx_regular",
        level_plan_id=90020,
        level_plan_batch_id=4101,
        scoring_run_id=SCORING_RUN,
        level_plan_side="reduce",
        level_plan_leg="target",
        level_plan_delivery="pre_submit",
    )
    assert _intent_snapshot(row) == snapshot_of_level_plan_reduce(intent)


# --- the table CHECKs, evaluated -----------------------------------------------------------


def _hk8063() -> Any:
    from tests.services.execution_intent_gateway.test_level_plan_migration import (
        HK8063,
    )

    return HK8063


_ALL_COLUMNS = [column.name for column in ExecutionIntent.__table__.columns]
_BASE: dict[str, Any] = {
    "schema_version": 3,
    "max_quantity": 100,
    "max_notional_krw": 1_090_000,
    "limit_price_krw": 10_900,
    "max_slippage_bps": 0,
    "position_at_authorization": 120,
    "min_position_after": 20,
    "max_position_after": 120,
    "plan_version": 2,
    "plan_account_ref": "acct_" + "a" * 32,
    "plan_venue": "KRX",
    "plan_session": "krx_regular",
    "level_plan_id": 90020,
    "level_plan_batch_id": 4101,
    "scoring_run_id": "11111111-1111-4111-8111-111111111111",
}
REDUCE_ROW: dict[str, Any] = {
    **_BASE,
    "side": "sell",
    "level_plan_side": "reduce",
    "level_plan_leg": "target",
    "level_plan_delivery": "pre_submit",
}
BUY_ROW: dict[str, Any] = {
    **_BASE,
    "side": "buy",
    "max_notional_krw": 1_000_000,
    "limit_price_krw": 10_000,
    "position_at_authorization": 0,
    "min_position_after": 0,
    "max_position_after": 100,
    "level_plan_side": "buy",
    "invalidation_price_krw": 9_400,
}


def _accepts(row: dict[str, Any]) -> bool:
    module = _hk8063()
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            f"CREATE TABLE intents ({', '.join(_ALL_COLUMNS)}, "
            f"CHECK ({module.INTENT_V3_SHAPE_SQL}), "
            f"CHECK ({module.INTENT_PLAN_COLUMNS_V3_ONLY_SQL}))"
        )
        try:
            connection.execute(
                f"INSERT INTO intents VALUES ({', '.join('?' * len(_ALL_COLUMNS))})",
                [row.get(column) for column in _ALL_COLUMNS],
            )
        except sqlite3.IntegrityError:
            return False
        return True
    finally:
        connection.close()


def test_the_table_accepts_a_reduce_intent_and_still_accepts_a_buy_intent() -> None:
    assert _accepts(REDUCE_ROW)
    assert _accepts({**REDUCE_ROW, "level_plan_leg": "stop"})
    assert _accepts({**REDUCE_ROW, "level_plan_delivery": "trigger"})
    assert _accepts(BUY_ROW)


@pytest.mark.parametrize(
    ("name", "override"),
    [
        ("buys", {"side": "buy"}),
        ("no_leg", {"level_plan_leg": None}),
        ("unknown_leg", {"level_plan_leg": "both"}),
        ("no_delivery", {"level_plan_delivery": None}),
        ("unknown_delivery", {"level_plan_delivery": "now"}),
        ("invalidation_price", {"invalidation_price_krw": 9_000}),
        ("slippage", {"max_slippage_bps": 1}),
        ("floor_below_position", {"min_position_after": 19}),
        ("raises_position", {"max_position_after": 121}),
        ("leaves_nothing_held", {"min_position_after": 0}),
        ("no_plan", {"level_plan_id": None}),
        ("no_run", {"scoring_run_id": None}),
        ("other_venue", {"plan_venue": "NXT"}),
    ],
)
def test_a_malformed_reduce_row_is_refused_by_the_table(
    name: str, override: dict[str, Any]
) -> None:
    assert not _accepts({**REDUCE_ROW, **override}), name


@pytest.mark.parametrize(
    ("name", "override"),
    [
        ("buy_with_a_leg", {"level_plan_leg": "target"}),
        ("buy_with_a_delivery", {"level_plan_delivery": "trigger"}),
        ("sell_as_buy", {"side": "sell"}),
        ("buy_side_with_sell_side_binding", {"level_plan_side": "reduce"}),
    ],
)
def test_a_buy_row_cannot_carry_the_reduce_columns(
    name: str, override: dict[str, Any]
) -> None:
    assert not _accepts({**BUY_ROW, **override}), name


def test_the_other_intent_kinds_cannot_carry_the_reduce_columns() -> None:
    v1 = {
        "schema_version": 1,
        "side": "buy",
        "max_quantity": 10,
        "max_notional_krw": 100_000,
        "limit_price_krw": 10_000,
    }
    assert _accepts(v1)
    assert not _accepts({**v1, "level_plan_leg": "target"})
    assert not _accepts({**v1, "level_plan_delivery": "trigger"})
    daily = {
        **_BASE,
        "level_plan_id": None,
        "level_plan_batch_id": None,
        "scoring_run_id": None,
        "side": "buy",
        "plan_head_id": "head",
        "plan_row_key": '["candidate","kr","005930",null]',
        "plan_action": "new",
        "invalidation_price_krw": 100,
        "limit_price_krw": 10_000,
        "max_notional_krw": 1_000_000,
        "position_at_authorization": 0,
        "min_position_after": 0,
        "max_position_after": 100,
    }
    assert _accepts(daily)
    assert not _accepts({**daily, "level_plan_leg": "target"})


def test_the_revision_follows_the_funding_head_and_one_head_remains() -> None:
    from alembic.script import ScriptDirectory

    from scripts.export_market_data_schema import ROOT

    directory = ScriptDirectory(str(ROOT / "alembic"))
    revision = _hk8063().revision
    assert directory.get_revision(revision).down_revision == (
        "20261202_hk8027_plan_funding"
    )
    heads = directory.get_heads()
    assert len(heads) == 1
    # Later migrations may extend the chain; it must stay one line through this one.
    assert revision in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_the_migration_adds_the_columns_first_and_destroys_nothing() -> None:
    module = _hk8063()
    statements = module.ALTER_DDL
    adds = [i for i, s in enumerate(statements) if "ADD COLUMN IF NOT EXISTS" in s]
    checks = [i for i, s in enumerate(statements) if "ADD CONSTRAINT" in s]
    assert len(adds) == 2 and len(checks) == 2 and max(adds) < min(checks)
    assert module.revision == "20261202_hk8063_reduce_intent"
    assert module.down_revision == "20261202_hk8027_plan_funding"
    joined = "\n".join(statements)
    for forbidden in ("DROP COLUMN", "DROP TABLE", "GRANT ", "DELETE", "TRUNCATE"):
        assert forbidden not in joined
    guard = module.DOWNGRADE_GUARD
    assert "level_plan_leg IS NOT NULL" in guard and "restrict_violation" in guard
    downgrade = "\n".join(module._DOWNGRADE_DDL)
    assert downgrade.index("ADD CONSTRAINT") < downgrade.index("DROP COLUMN")
    columns = {column.name for column in ExecutionIntent.__table__.columns}
    assert {"level_plan_leg", "level_plan_delivery"} <= columns


# --- an unrelated plan row keeps its buy behaviour ---------------------------------------


@pytest.mark.asyncio
async def test_a_buy_row_still_issues_a_buy_beside_a_reduce_row_of_another_symbol(
    world: World,  # noqa: F811
) -> None:
    add_reduce(world)
    buy = await world.issue(plan_id=90001)
    assert buy.intent is not None and buy.intent.side == "buy"
    assert plan_row().side == "buy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "acquisition_count",
        "sell_quantity",
        "buy_fee",
        "proof_valid_at_send",
        "expected",
    ),
    [
        (4, 4, 10, True, "accepted"),
        (4, 5, 10, True, "attributed_exit_unproven"),
        (4, 4, 10, False, "attributed_exit_unproven"),
        (4, 4, 4000, True, "attributed_exit_below_cost"),
    ],
)
async def test_mock_only_exits_the_acquired_quantity(
    world: World,  # noqa: F811 - pytest fixture
    monkeypatch: pytest.MonkeyPatch,
    acquisition_count: int,
    sell_quantity: int,
    buy_fee: int,
    proof_valid_at_send: bool,
    expected: str,
) -> None:
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import order_validation
    from app.services.execution_intent_gateway.attributed_exits import (
        CostFill,
        KisAttributedExitReader,
    )
    from app.services.execution_intent_gateway.gateway import IntentGateway
    from app.services.execution_intent_gateway.kis_mock_forwarder import (
        KisMockForwarder,
    )
    from tests.services.execution_intent_gateway.support import ENABLED, FakeKillSwitch

    original_quantity = 50
    broker_quantity = original_quantity
    buy_plan = plan_row(
        symbol=RSYMBOL,
        plan_version=1,
        quantity=Decimal(acquisition_count),
        rule_version=reduce_row().rule_version,
    )
    world.table.rows[buy_plan.plan_id] = buy_plan
    buy = await world.issue(buy_plan.plan_id)
    buy_request = trigger_child(buy.snapshot)
    assert (
        sent := await world.gateway.handle(buy_request, confirm=True)
    ).status == "accepted"
    assert sent.broker_order_id is not None
    broker_quantity += buy_request.quantity
    world.settle(
        buy_request.idempotency_key, sent.broker_order_id, filled=acquisition_count
    )
    fills = {
        buy.intent_id: (
            CostFill(1, NOW, acquisition_count, Decimal("10000"), Decimal(buy_fee)),
        ),
    }

    async def read_cost_fills(intent, children):
        if not children:
            return ()
        return fills.get(intent.intent_id)

    monkeypatch.setattr(
        world.evidence, "read_cost_fills", read_cost_fills, raising=False
    )
    add_reduce(world, quantity=sell_quantity)
    requested = issue_reduce(
        world,
        position=broker_quantity,
        sellable=broker_quantity,
        acquisition_intent_ids=(buy.intent_id,),
    )
    if sell_quantity > acquisition_count or expected == "attributed_exit_below_cost":
        assert (await refusal_of(requested)).code == expected
        assert broker_quantity == original_quantity + acquisition_count
        return
    sell = await requested
    assert sell.snapshot.acquisition_intent_ids == (buy.intent_id,)
    if not proof_valid_at_send:
        fills.clear()

    monkeypatch.setattr(order_execution, "_place_order_impl", _REAL_PLACE_ORDER)
    monkeypatch.setattr(
        order_execution, "_fetch_current_price", AsyncMock(return_value=TARGET)
    )
    monkeypatch.setattr(
        order_validation,
        "_get_holdings_for_order",
        AsyncMock(return_value={"avg_price": 12500.0, "quantity": broker_quantity}),
    )
    monkeypatch.setattr(
        order_validation,
        "_get_kis_mock_shadow_exposure",
        AsyncMock(
            return_value={
                "confidence": "db_shadow_pending",
                "sell_reserved_quantity": 0,
            }
        ),
    )

    async def fake_sell(**kwargs):
        nonlocal broker_quantity
        assert kwargs["is_mock"] and kwargs["side"] == "sell"
        assert kwargs["avg_price"] == 12500.0  # display and account accounting
        assert Decimal(
            str(kwargs["dry_run_result"]["attributed_sell_unit_cost"])
        ) == Decimal("10002.5")
        assert kwargs["order_quantity"] == sell_quantity
        broker_quantity -= sell_quantity
        fills[sell.intent_id] = (
            CostFill(
                2,
                NOW + timedelta(minutes=1),
                sell_quantity,
                Decimal(TARGET),
                Decimal(0),
            ),
        )
        return {"success": True, "order_no": "9002"}

    monkeypatch.setattr(order_execution, "_execute_and_record", fake_sell)
    gateway = IntentGateway(
        store=world.store,
        forwarders={
            "kis_mock": KisMockForwarder(
                journal=world.store,
                attributed_exit_reader=KisAttributedExitReader(
                    world.source, world.evidence, account_ref=lambda: ACCOUNT
                ),
            )
        },
        kill_switch=FakeKillSwitch(),
        environment=ENABLED,
        clock=lambda: NOW,
        plan_guard=world.guard,
    )
    outcome = await gateway.handle(trigger_child(sell.snapshot), confirm=True)
    if expected != "accepted":
        assert (outcome.status, outcome.reason) == ("refused", expected)
        assert broker_quantity == original_quantity + acquisition_count
        return
    assert outcome.status == "accepted"
    ledger_remaining = sum(
        fill.quantity * (1 if intent_id == buy.intent_id else -1)
        for intent_id, intent_fills in fills.items()
        for fill in intent_fills
    )
    assert ledger_remaining == 0
    assert broker_quantity == original_quantity + ledger_remaining
    assert outcome.broker_order_id is not None
    world.settle(
        submit_key(sell.intent_id), outcome.broker_order_id, filled=sell_quantity
    )
    new = add_reduce(world, plan_id=90021, plan_version=3, quantity=1)
    refused = await refusal_of(
        issue_reduce(
            world,
            new.plan_id,
            position=broker_quantity,
            sellable=broker_quantity,
            acquisition_intent_ids=(buy.intent_id,),
        )
    )
    assert refused.code == "attributed_exit_unproven"
