"""hk 5421: one Kiwoom mock account shared by sleeves -- the pure verdicts.

No database, broker or clock. Synthetic symbols and amounts only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.strategy_sleeves.book import SleeveFill, SleeveOrder
from app.services.strategy_sleeves.shared_account import (
    SendEvidence,
    SharedAccountRefusal,
    SleeveBinding,
    SleeveStake,
    apply_send_evidence,
    decide_shared_account_order,
    needs_stakes,
    order_state_from_evidence,
    sleeve_rung_discriminator,
    symbol_stake,
)

pytestmark = pytest.mark.unit

D = Decimal
T0 = datetime(2026, 11, 2, 1, 0, tzinfo=UTC)
SYMBOL = "005930"


def _order(
    rung_id: int,
    side: str,
    state: str,
    quantity: str,
    *,
    symbol: str = SYMBOL,
    price: str = "1000",
    filled: str | None = None,
    fill_unproven: bool = False,
) -> SleeveOrder:
    return SleeveOrder(
        proposal_pk=rung_id,
        rung_id=rung_id,
        symbol=symbol,
        side=side,
        state=state,
        quantity=D(quantity),
        limit_price=D(price),
        notional=None,
        rung_filled_qty=None if filled is None else D(filled),
        fill_unproven=fill_unproven,
    )


def _fill(
    ledger_id: int, rung_id: int, side: str, quantity: str, *, symbol: str = SYMBOL
) -> SleeveFill:
    return SleeveFill(
        ledger_id=ledger_id,
        rung_id=rung_id,
        symbol=symbol,
        side=side,
        quantity=D(quantity),
        price=D("1000"),
        fee=D("0"),
        filled_at=T0,
    )


def _stake(
    sleeve_id: int,
    held: str,
    *,
    open_sell: str = "0",
    unproven: tuple[str, ...] = (),
    state: str = "live",
    budget: str | None = "100000",
    used: str | None = "0",
) -> SleeveStake:
    held_d = D(held)
    return SleeveStake(
        sleeve_id=sleeve_id,
        state=state,
        budget_cap=None if budget is None else D(budget),
        held=held_d,
        open_sell=D(open_sell),
        used=None if used is None else D(used),
        has_stake=bool(held_d != 0 or D(open_sell) > 0 or unproven),
        unproven=unproven,
    )


def _sell(
    quantity: str,
    *,
    binding: SleeveBinding | None,
    stakes: list[SleeveStake],
    broker: str | None = None,
):
    return decide_shared_account_order(
        account_mode="kiwoom_mock",
        side="sell",
        quantity=D(quantity),
        order_notional=None,
        binding=binding,
        stakes=stakes,
        broker_quantity=None if broker is None else D(broker),
    )


A = SleeveBinding(sleeve_id=1)
B = SleeveBinding(sleeve_id=2)


# --- two strategies in the same symbol --------------------------------------------


def test_two_sleeves_in_one_symbol_each_close_only_their_own_quantity() -> None:
    stakes = [_stake(1, "10"), _stake(2, "5")]

    assert _sell("10", binding=A, stakes=stakes, broker="15").allowed
    assert _sell("5", binding=B, stakes=stakes, broker="15").allowed

    over = _sell("11", binding=A, stakes=stakes, broker="15")
    assert not over.allowed
    assert over.refusal is SharedAccountRefusal.EXIT_EXCEEDS_SLEEVE_QUANTITY
    assert over.details["sleeve_available"] == "10"
    assert over.details["requested"] == "11"

    # B can never take A's quantity, although the account holds 15.
    assert (
        _sell("6", binding=B, stakes=stakes, broker="15").refusal
        is SharedAccountRefusal.EXIT_EXCEEDS_SLEEVE_QUANTITY
    )


def test_a_sleeve_with_nothing_in_the_symbol_cannot_sell_it() -> None:
    stakes = [_stake(1, "10"), _stake(2, "0", used="0")]
    verdict = _sell("1", binding=B, stakes=stakes, broker="10")
    assert verdict.refusal is SharedAccountRefusal.EXIT_EXCEEDS_SLEEVE_QUANTITY


def test_open_sells_of_the_same_sleeve_reduce_what_it_may_still_sell() -> None:
    stakes = [_stake(1, "10", open_sell="7")]
    assert _sell("3", binding=A, stakes=stakes, broker="10").allowed
    assert (
        _sell("4", binding=A, stakes=stakes, broker="10").refusal
        is SharedAccountRefusal.EXIT_EXCEEDS_SLEEVE_QUANTITY
    )


def test_an_unsleeved_sell_is_refused_where_any_sleeve_has_a_stake() -> None:
    stakes = [_stake(1, "10"), _stake(2, "0")]
    verdict = _sell("1", binding=None, stakes=stakes, broker="20")
    assert verdict.refusal is SharedAccountRefusal.SYMBOL_OWNED_BY_SLEEVE
    assert verdict.details == {"owner_sleeve_ids": "1"}


def test_an_unsleeved_order_is_untouched_where_no_sleeve_has_a_stake() -> None:
    assert _sell("1", binding=None, stakes=[_stake(1, "0")], broker="3").allowed
    assert _sell("1", binding=None, stakes=[], broker="3").allowed
    buy = decide_shared_account_order(
        account_mode="kiwoom_mock",
        side="buy",
        quantity=D("1"),
        order_notional=D("1000"),
        binding=None,
        stakes=[_stake(1, "10")],
        broker_quantity=None,
    )
    assert buy.allowed


# --- attribution that cannot be proven refuses every sell of the symbol -----------


@pytest.mark.parametrize("seller", [A, B])
def test_one_unproven_owner_refuses_every_sleeve_sell_of_the_symbol(
    seller: SleeveBinding,
) -> None:
    stakes = [_stake(1, "10"), _stake(2, "5", unproven=("order_outcome_unknown",))]
    verdict = _sell("1", binding=seller, stakes=stakes, broker="15")
    assert verdict.refusal is SharedAccountRefusal.EXIT_ATTRIBUTION_UNPROVEN
    assert verdict.details["unproven"] == "2:order_outcome_unknown"


def test_sleeves_claiming_more_than_the_broker_holds_refuse_the_sell() -> None:
    # Something sold outside the sleeves (the HTS, an unsleeved order before the
    # sleeves existed): the split is no longer provable.
    stakes = [_stake(1, "10"), _stake(2, "5")]
    verdict = _sell("1", binding=A, stakes=stakes, broker="14")
    assert verdict.refusal is SharedAccountRefusal.EXIT_ATTRIBUTION_UNPROVEN
    assert verdict.details["unproven"] == "sleeves_exceed_broker"
    # Without an account read (the US surface) the cross-check cannot run.
    assert _sell("1", binding=A, stakes=stakes, broker=None).allowed


def test_a_sleeve_not_on_the_account_is_refused() -> None:
    verdict = _sell("1", binding=SleeveBinding(sleeve_id=9), stakes=[_stake(1, "1")])
    assert verdict.refusal is SharedAccountRefusal.SLEEVE_NOT_ON_ACCOUNT


# --- the virtual budget at the send ----------------------------------------------


def _buy(notional: str | None, stake: SleeveStake):
    return decide_shared_account_order(
        account_mode="kiwoom_mock",
        side="buy",
        quantity=D("1"),
        order_notional=None if notional is None else D(notional),
        binding=SleeveBinding(sleeve_id=stake.sleeve_id),
        stakes=[stake],
        broker_quantity=None,
    )


def test_a_sleeve_buy_is_bounded_by_its_own_budget() -> None:
    stake = _stake(1, "0", budget="100000", used="60000")
    assert _buy("40000", stake).allowed
    over = _buy("40001", stake)
    assert over.refusal is SharedAccountRefusal.SLEEVE_BUDGET_EXCEEDED
    assert over.details["sleeve_used_after"] == "100001"


@pytest.mark.parametrize(
    ("stake", "notional", "refusal"),
    [
        (_stake(1, "0", used=None), "1", SharedAccountRefusal.SLEEVE_USED_UNMEASURED),
        (_stake(1, "0"), None, SharedAccountRefusal.SLEEVE_USED_UNMEASURED),
        (_stake(1, "0", budget=None), "1", SharedAccountRefusal.SLEEVE_USED_UNMEASURED),
        (_stake(1, "0", state="paused"), "1", SharedAccountRefusal.SLEEVE_NOT_LIVE),
    ],
)
def test_a_sleeve_buy_needs_a_live_sleeve_and_a_measured_spend(
    stake: SleeveStake, notional: str | None, refusal: SharedAccountRefusal
) -> None:
    assert _buy(notional, stake).refusal is refusal


def test_a_stopped_sleeve_may_still_sell_what_it_holds() -> None:
    stakes = [_stake(1, "4", state="stopped")]
    assert _sell("4", binding=A, stakes=stakes, broker="4").allowed


def test_only_a_sleeve_order_or_an_unsleeved_sell_reads_the_sleeves() -> None:
    assert needs_stakes(side="sell", binding=None)
    assert needs_stakes(side="buy", binding=A)
    assert not needs_stakes(side="buy", binding=None)


# --- folding one sleeve's orders and fills into its stake --------------------------


def _fold(orders, fills, *, unattributed=(), exclude: int | None = None):
    return symbol_stake(
        sleeve_id=1,
        state="live",
        budget_cap=D("100000"),
        orders=orders,
        fills=fills,
        unattributed_rungs=unattributed,
        symbol=SYMBOL,
        exclude_rung_id=exclude,
    )


def test_the_stake_is_the_attributed_net_and_the_open_sells_remaining() -> None:
    orders = [
        _order(1, "buy", "filled", "10", filled="10"),
        _order(2, "sell", "partially_filled", "6", filled="2"),
        _order(3, "buy", "filled", "3", symbol="000660", filled="3"),
    ]
    fills = [
        _fill(1, 1, "buy", "10"),
        _fill(2, 2, "sell", "2"),
        _fill(3, 3, "buy", "3", symbol="000660"),
    ]
    stake = _fold(orders, fills)
    assert stake.held == D("8")
    assert stake.open_sell == D("4")
    assert stake.unproven == ()
    assert stake.has_stake


def test_the_rung_being_sent_is_not_counted_as_its_own_open_sell() -> None:
    orders = [
        _order(1, "buy", "filled", "10", filled="10"),
        _order(2, "sell", "submitting", "10"),
    ]
    fills = [_fill(1, 1, "buy", "10")]
    assert _fold(orders, fills).open_sell == D("10")
    sent_now = _fold(orders, fills, exclude=2)
    assert sent_now.open_sell == D("0")
    assert sent_now.held == D("10")


def test_the_rung_being_sent_is_not_counted_in_used() -> None:
    orders = [_order(1, "buy", "submitting", "10", price="1000")]
    assert _fold(orders, []).used == D("10000")
    assert _fold(orders, [], exclude=1).used == D("0")


@pytest.mark.parametrize(
    ("orders", "fills", "unattributed", "reason"),
    [
        ([_order(1, "sell", "unverified", "1")], [], (), "order_outcome_unknown"),
        (
            [_order(1, "buy", "filled", "5", filled="5")],
            [_fill(1, 1, "buy", "3")],
            (),
            "fill_not_booked",
        ),
        ([_order(1, "buy", "filled", "5")], [], (), "fill_not_booked"),
        ([_order(1, "buy", "filled", "5", filled="5")], [], (1,), "fill_unattributed"),
        (
            [_order(1, "buy", "filled", "5", filled="5", fill_unproven=True)],
            [_fill(1, 1, "buy", "5")],
            (),
            "fill_unproven",
        ),
        (
            [_order(1, "sell", "filled", "2", filled="2")],
            [_fill(1, 1, "sell", "2")],
            (),
            "sold_more_than_bought",
        ),
    ],
)
def test_a_symbol_whose_quantity_cannot_be_proven_is_marked(
    orders, fills, unattributed, reason: str
) -> None:
    stake = _fold(orders, fills, unattributed=unattributed)
    assert reason in stake.unproven
    assert stake.has_stake


def test_other_symbols_do_not_make_this_symbol_unproven() -> None:
    orders = [_order(1, "sell", "unverified", "1", symbol="000660")]
    stake = _fold(orders, [])
    assert stake.unproven == ()
    assert not stake.has_stake


# --- review round 1: sends the approval has not committed yet (r4730918300) -------


def _evidence(
    rung_id: int,
    side: str,
    quantity: str,
    *,
    status: str | None = "accepted",
    filled: str | None = "0",
    reserved: bool = True,
    price: str = "1000",
) -> SendEvidence:
    return SendEvidence(
        rung_id=rung_id,
        symbol=SYMBOL,
        side=side,
        quantity=D(quantity),
        price=D(price),
        ledger_status=status,
        ledger_filled=None if filled is None else D(filled),
        reserved=reserved,
    )


def _stake_from(orders, fills, evidence, *, exclude: int) -> SleeveStake:
    return symbol_stake(
        sleeve_id=1,
        state="live",
        budget_cap=D("100"),
        orders=apply_send_evidence(orders, evidence),
        fills=fills,
        unattributed_rungs=(),
        symbol=SYMBOL,
        exclude_rung_id=exclude,
    )


def test_a_sent_but_uncommitted_buy_rung_counts_against_the_budget() -> None:
    # One approval of a two-rung buy, 60 + 60 against a cap of 100. Rung 1 was
    # sent; its rung still reads pending_approval because the approval has not
    # committed, but its send record and accepted ledger row have.
    orders = [
        _order(1, "buy", "pending_approval", "60", price="1"),
        _order(2, "buy", "submitting", "60", price="1"),
    ]
    stake = _stake_from(orders, [], [_evidence(1, "buy", "60", price="1")], exclude=2)
    assert stake.used == D("60")
    verdict = decide_shared_account_order(
        account_mode="kiwoom_mock",
        side="buy",
        quantity=D("60"),
        order_notional=D("60"),
        binding=SleeveBinding(sleeve_id=1, rung_id=2),
        stakes=[stake],
        broker_quantity=None,
    )
    assert verdict.refusal is SharedAccountRefusal.SLEEVE_BUDGET_EXCEEDED


def test_a_sent_but_uncommitted_sell_rung_reduces_what_the_sleeve_may_sell() -> None:
    # Ten held; one approval sells 6 then 7. The first sell is resting at the
    # broker while its rung still reads pending_approval.
    orders = [
        _order(1, "buy", "filled", "10", filled="10"),
        _order(2, "sell", "pending_approval", "6"),
        _order(3, "sell", "submitting", "7"),
    ]
    fills = [_fill(1, 1, "buy", "10")]
    stake = _stake_from(orders, fills, [_evidence(2, "sell", "6")], exclude=3)
    assert (stake.held, stake.open_sell) == (D("10"), D("6"))
    verdict = _sell("7", binding=SleeveBinding(1, 3), stakes=[stake], broker="20")
    assert verdict.refusal is SharedAccountRefusal.EXIT_EXCEEDS_SLEEVE_QUANTITY


def test_a_send_whose_rung_is_not_visible_still_counts() -> None:
    stake = _stake_from([], [], [_evidence(9, "sell", "3")], exclude=0)
    assert stake.open_sell == D("3")
    assert stake.has_stake


# --- review round 1: the order's own ledger row is its outcome (r4730919545) -----


def test_an_expired_order_no_longer_counts_although_its_rung_reads_resting() -> None:
    orders = [_order(1, "buy", "resting", "10", price="5")]
    expired = [_evidence(1, "buy", "10", status="expired", filled="0", price="5")]
    stake = _stake_from(orders, [], expired, exclude=0)
    assert stake.used == D("0")
    assert not stake.has_stake
    # An unsleeved sell of the symbol is no longer blocked by the stale rung.
    assert _sell("1", binding=None, stakes=[stake], broker="1").allowed


@pytest.mark.parametrize(
    ("status", "reserved", "state", "filled"),
    [
        ("accepted", True, "resting", D("0")),
        ("pending", True, "resting", D("0")),
        ("partial", True, "partially_filled", D("0")),
        ("filled", True, "filled", D("0")),
        ("expired", True, "cancelled", D("0")),
        ("cancelled", True, "cancelled", D("0")),
        ("rejected", True, "rejected", None),
        ("uncertain", True, "unverified", D("0")),
        ("replaced", True, "unverified", D("0")),
        ("requires_manual_review", True, "unverified", D("0")),
        (None, True, "unverified", None),
        (None, False, "rejected", None),
    ],
)
def test_the_send_evidence_maps_to_one_state(
    status, reserved: bool, state: str, filled
) -> None:
    evidence = _evidence(1, "buy", "1", status=status, filled="0", reserved=reserved)
    assert order_state_from_evidence(evidence) == (state, filled)


def test_a_send_with_no_ledger_row_and_a_kept_reservation_is_unproven() -> None:
    orders = [_order(1, "sell", "pending_approval", "2")]
    evidence = [_evidence(1, "sell", "2", status=None, filled=None)]
    stake = _stake_from(orders, [], evidence, exclude=0)
    assert "order_outcome_unknown" in stake.unproven


# --- review round 1: US sleeve buys stay off (r4730918303) --------------------------


def test_a_us_sleeve_buy_is_refused_until_us_fills_are_booked() -> None:
    verdict = decide_shared_account_order(
        account_mode="kiwoom_mock_us",
        side="buy",
        quantity=D("1"),
        order_notional=D("1"),
        binding=SleeveBinding(sleeve_id=1),
        stakes=[_stake(1, "0")],
        broker_quantity=None,
    )
    assert verdict.refusal is SharedAccountRefusal.SLEEVE_EXIT_UNSUPPORTED
    assert verdict.details["reason"] == "us_fills_not_booked"


# --- review round 1: one send key per sleeve rung (r4730919541) ---------------------


def test_the_sleeve_rung_discriminator_names_the_rung() -> None:
    assert sleeve_rung_discriminator(0, 41) == "0:r41"
    assert sleeve_rung_discriminator(0, 41) != sleeve_rung_discriminator(0, 42)
    assert sleeve_rung_discriminator(None, 7) == ":r7"
