"""hk 6890: the pure Alpaca paper crypto fee matching rule.

Fixtures follow the documented activity payloads; see ``_sources`` in
``tests/fixtures/alpaca_paper_crypto_fee_activities.json``.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.alpaca_paper_crypto_fee_evidence import (
    FeeLeg,
    booked_fee_is_consistent,
    match_crypto_fee,
    round_trip_net_pnl,
)
from app.services.brokers.alpaca.schemas import AccountActivity, Fill

pytestmark = pytest.mark.unit

FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "fixtures/alpaca_paper_crypto_fee_activities.json"
    ).read_text()
)
TODAY = date(2026, 11, 29)
BUY = FIXTURE["observed_btc_buy"]
SELL = FIXTURE["usd_sell"]
BUY_LEG = FeeLeg("synthetic-btc-buy", "BTC/USD", "buy", Decimal("0.0007"))
SELL_LEG = FeeLeg("synthetic-btc-sell", "BTC/USD", "sell", Decimal("0.000698249"))


def fill(base: dict = BUY["fill"], **changes) -> Fill:
    return Fill.model_validate({**base, **changes})


def fee(base: dict = BUY["fee"], **changes) -> AccountActivity:
    return AccountActivity.model_validate({**base, **changes})


def match(
    leg=BUY_LEG,
    fills=None,
    activities=None,
    today=date(2026, 12, 1),
    since=date(2022, 1, 1),
):
    return match_crypto_fee(
        leg,
        fills=[fill()] if fills is None else fills,
        activities=[fee()] if activities is None else activities,
        read_since=since,
        today=today,
    )


def assert_unbooked(result, reason: str) -> None:
    assert (result.reason, result.amount, result.currency) == (reason, None, None)
    assert result.net_received_qty is None


def test_documented_cfee_payload_books_the_unique_buy():
    leg = FeeLeg("synthetic-eth-buy", "ETH/USD", "buy", Decimal("0.078"))
    result = match(
        leg,
        fills=[fill(FIXTURE["documented_fill_fields"])],
        activities=[fee(FIXTURE["documented_cfee"])],
        today=date(2022, 8, 16),
    )
    assert result.booked
    assert (result.amount, result.currency) == (Decimal("0.000195"), "ETH")
    assert result.net_received_qty == Decimal("0.077805")


def test_base_asset_fee_keeps_its_quantity_and_invents_no_usd_value():
    result = match()
    assert result.booked
    assert result.amount == Decimal("0.000001751")
    assert result.currency == "BTC"
    assert result.net_received_qty == Decimal("0.000698249")


def test_usd_sell_fee_is_booked_in_usd_without_a_received_quantity():
    result = match(SELL_LEG, [fill(SELL["fill"])], [fee(SELL["fee"])])
    assert (result.amount, result.currency) == (Decimal("0.11"), "USD")
    assert result.net_received_qty is None


@pytest.mark.parametrize(
    "usd_row",
    [
        fee(SELL["fee"], activity_type="FEE"),
        fee(SELL["fee"], currency="USD", qty="0"),
    ],
)
def test_usd_sell_fee_may_come_as_fee_type_with_zero_quantity(usd_row):
    assert match(SELL_LEG, [fill(SELL["fill"])], [usd_row]).booked


def test_each_side_reads_only_its_own_fee_shape_on_a_two_sided_day():
    fills = [fill(), fill(SELL["fill"])]
    activities = [fee(), fee(SELL["fee"])]
    assert match(BUY_LEG, fills, activities).amount == Decimal("0.000001751")
    assert match(SELL_LEG, fills, activities).amount == Decimal("0.11")


def test_two_orders_of_one_pair_side_and_day_are_ambiguous():
    second = fill(id="second", order_id="synthetic-btc-buy-2")
    assert_unbooked(match(fills=[fill(), second]), "fee_activity_unattributable")


@pytest.mark.parametrize(
    "changes",
    [
        {"transaction_time": None},
        {"symbol": None},
        {"transaction_time": None, "symbol": None},
        {"side": None},
        {"order_id": None},
        {"transaction_time": None, "order_id": None, "side": None, "symbol": None},
        # Naive timestamps do not place a fill on a UTC day.
        {"transaction_time": "2026-11-28T23:00:00"},
    ],
)
def test_a_fill_that_cannot_be_excluded_blocks_the_leg_count(changes):
    unplaced = fill(**{"id": "unplaced", "order_id": "another-order", **changes})
    assert_unbooked(match(fills=[fill(), unplaced]), "fee_fill_set_incomplete")


@pytest.mark.parametrize(
    "changes",
    [
        {"transaction_time": None, "symbol": "ETH/USD"},
        {"transaction_time": None, "side": "sell"},
        {"symbol": None, "transaction_time": "2026-11-27T10:00:00Z"},
        {"symbol": "ETH/USD"},
        {"side": "sell"},
        {"transaction_time": "2026-11-27T10:00:00Z"},
    ],
)
def test_a_fill_known_to_differ_is_not_counted(changes):
    other = fill(**{"id": "other", "order_id": "another-order", **changes})
    assert match(fills=[fill(), other]).booked


def test_multiple_fills_of_one_order_are_one_leg():
    fills = [
        fill(id="part-1", qty="0.0004"),
        fill(id="part-2", qty="0.0003", transaction_time="2026-11-28T10:00:01Z"),
    ]
    assert match(fills=fills).booked


@pytest.mark.parametrize(
    "fills",
    [
        [],
        [fill(qty="0.0006")],
        [fill(transaction_time=None)],
        [fill(symbol=None)],
        [fill(price=None)],
        [fill(side="sell")],
        [fill(order_id="someone-else")],
    ],
)
def test_the_orders_own_fills_must_be_complete(fills):
    assert_unbooked(match(fills=fills), "fee_fill_set_incomplete")


def test_fills_on_two_utc_dates_are_unattributable():
    fills = [
        fill(id="a", qty="0.0004", transaction_time="2026-11-27T23:59:59Z"),
        fill(id="b", qty="0.0003", transaction_time="2026-11-28T00:00:01Z"),
    ]
    assert_unbooked(match(fills=fills), "fee_activity_unattributable")


def test_offset_timestamps_are_placed_on_their_utc_date():
    late = fill(transaction_time="2026-11-27T20:00:00-05:00")  # 28th, 01:00 UTC
    assert match(fills=[late]).booked


def test_a_fill_date_the_read_does_not_cover_is_refused():
    assert match(since=date(2026, 11, 28)).booked
    assert_unbooked(match(since=date(2026, 11, 29)), "fee_activity_coverage_incomplete")


def test_an_open_day_is_pending_even_with_an_activity_present():
    assert_unbooked(match(today=date(2026, 11, 28)), "fee_pending_eod")


@pytest.mark.parametrize(
    ("today", "reason"),
    [
        (date(2026, 11, 29), "fee_pending_eod"),
        (date(2026, 11, 30), "fee_pending_eod"),
        (date(2026, 12, 1), "fee_activity_missing"),
    ],
)
def test_a_day_without_an_activity_is_pending_then_missing(today, reason):
    assert_unbooked(match(activities=[], today=today), reason)


def test_an_activity_for_another_pair_or_date_is_not_a_match():
    others = [fee(symbol="ETHUSD"), fee(id="x", date="2026-11-27")]
    assert_unbooked(match(activities=others, today=TODAY), "fee_pending_eod")


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "canceled"},
        {"status": "correct"},
        {"status": None},
        {"date": None},
        {"date": "2026-11-28T00:00:00Z"},
        {"symbol": None},
        {"id": None},
        {"qty": "0.000001751"},
        {"qty": None},
        {"qty": -0.000001751},
        {"net_amount": "-0.10"},
    ],
)
def test_an_unreadable_candidate_activity_leaves_the_fee_unbooked(changes):
    assert_unbooked(match(activities=[fee(**changes)]), "fee_activity_unreadable")


def test_a_repeated_activity_id_is_unreadable():
    assert_unbooked(match(activities=[fee(), fee()]), "fee_activity_unreadable")


@pytest.mark.parametrize(
    "quantity",
    ["-0.000000875", "-0.0000018", "-0.0000035", "-0.0000001"],
)
def test_a_sum_that_is_no_documented_rate_of_the_fill_is_refused(quantity):
    assert_unbooked(
        match(activities=[fee(qty=quantity)], today=TODAY), "fee_pending_eod"
    )


@pytest.mark.parametrize(
    ("today", "reason"),
    [
        (date(2026, 11, 29), "fee_pending_eod"),
        (date(2026, 11, 30), "fee_pending_eod"),
        (date(2026, 12, 1), "fee_activity_coverage_incomplete"),
    ],
)
def test_a_partial_fee_sum_is_retryable_through_the_two_day_posting_window(
    today, reason
):
    result = match(activities=[fee(qty="-0.000000875")], today=today)
    assert_unbooked(result, reason)


def test_two_activities_summing_to_a_rate_are_one_fee():
    parts = [fee(id="p1", qty="-0.000001"), fee(id="p2", qty="-0.000000751")]
    assert match(activities=parts).amount == Decimal("0.000001751")


def test_tier_matching_partial_posting_waits_until_fee_window_closes():
    partial = fee(qty="-0.0000007")
    assert_unbooked(
        match(activities=[partial], today=date(2026, 11, 30)), "fee_pending_eod"
    )

    second_posting = fee(id="cfee-2", qty="-0.00000105")
    result = match(activities=[partial, second_posting], today=date(2026, 12, 1))
    assert result.booked
    assert result.amount == Decimal("0.00000175")
    assert result.net_received_qty == Decimal("0.00069825")


def test_a_fee_as_large_as_the_fill_is_refused():
    assert_unbooked(
        match(activities=[fee(qty="-0.0007")]), "fee_exceeds_filled_quantity"
    )


def test_a_missing_fill_set_remains_retryable_at_a_coverage_boundary():
    assert_unbooked(
        match(fills=[], since=date(2026, 11, 29)), "fee_fill_set_incomplete"
    )


def test_non_crypto_fee_sub_types_are_ignored_for_a_sell():
    equity = fee(
        SELL["fee"],
        id="reg",
        activity_type="FEE",
        activity_sub_type="REG",
        symbol=None,
        date=None,
    )
    assert match(SELL_LEG, [fill(SELL["fill"])], [equity, fee(SELL["fee"])]).booked


def test_a_non_usd_quote_and_a_missing_broker_id_are_refused():
    crossed = FeeLeg("synthetic-btc-buy", "ETH/BTC", "buy", Decimal("0.0007"))
    assert_unbooked(match(crossed), "fee_currency_ambiguous")
    unbound = FeeLeg(None, "BTC/USD", "buy", Decimal("0.0007"))
    assert_unbooked(match(unbound), "broker_order_id_missing")


@pytest.mark.parametrize(
    ("changes", "consistent"),
    [
        ({}, True),
        # A fill that changed after booking no longer matches the stored fee.
        ({"filled_qty": Decimal("0.0008")}, False),
        ({"net_received_qty": Decimal("0.0007")}, False),
        ({"fee_currency": "USD"}, False),
        ({"fee_amount": None}, False),
    ],
)
def test_a_stored_buy_fee_must_still_describe_its_fill(changes, consistent):
    values = {
        "symbol": "BTC/USD",
        "side": "buy",
        "filled_qty": Decimal("0.0007"),
        "average_price": Decimal("64000"),
        "fee_amount": Decimal("0.000001751"),
        "fee_currency": "BTC",
        "net_received_qty": Decimal("0.000698249"),
        **changes,
    }
    assert booked_fee_is_consistent(**values) is consistent


def test_net_pnl_uses_cash_only_and_needs_the_whole_received_quantity():
    arguments = {
        "buy_qty": Decimal("0.0007"),
        "buy_price": Decimal("64000"),
        "buy_net_received_qty": Decimal("0.000698249"),
    }
    sold = [(Decimal("0.000698249"), Decimal("65000"), Decimal("0.11"))]
    # 0.000698249 x 65000 - 0.11 - 0.0007 x 64000
    assert round_trip_net_pnl(**arguments, exits=sold) == Decimal("0.476185")
    part = [(Decimal("0.0006"), Decimal("65000"), Decimal("0.10"))]
    assert round_trip_net_pnl(**arguments, exits=part) is None
    assert round_trip_net_pnl(**arguments, exits=[]) is None
