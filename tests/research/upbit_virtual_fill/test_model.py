"""Virtual fill judgement against the displayed top of book (hk 7591)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from research.upbit_virtual_fill import contracts as c
from research.upbit_virtual_fill.model import (
    Decision,
    Holdings,
    TopBook,
    floor_quantity,
    simulate,
    summarize,
)

pytestmark = pytest.mark.unit

T = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)


def D(text: str) -> Decimal:
    return Decimal(text)


def top(
    *,
    bid: str | None = "99",
    ask: str | None = "100",
    bid_size: str | None = "2",
    ask_size: str | None = "2",
    at: datetime = T - timedelta(seconds=1),
    source: str = c.SOURCE_RECORDER,
) -> TopBook:
    return TopBook(
        source=source,
        observed_at=at,
        best_bid=None if bid is None else D(bid),
        best_ask=None if ask is None else D(ask),
        bid_size=None if bid_size is None else D(bid_size),
        ask_size=None if ask_size is None else D(ask_size),
    )


def buy(qty: str = "1", limit: str = "101", available: str = "1000000") -> Decision:
    return Decision("d", "KRW-BTC", "buy", T, D(limit), D(qty), D(available))


def sell(
    qty: str = "1",
    limit: str = "98",
    holdings: Holdings | None = None,
) -> Decision:
    return Decision("d", "KRW-BTC", "sell", T, D(limit), D(qty), None, holdings)


def held(quantity: str, confirmed_at: datetime = T - timedelta(hours=1)) -> Holdings:
    return Holdings(D(quantity), confirmed_at, "account_snapshot")


def test_buy_fills_fully_at_displayed_ask_with_fee() -> None:
    result = simulate(buy(qty="1", limit="101"), top(ask="100", ask_size="2"))
    assert result.outcome == c.OUTCOME_FILLED
    assert result.filled_quantity == D("1")
    assert result.fill_price == D("100")
    assert result.gross_krw == D("100")
    assert result.fee_krw == D("0.05")
    assert result.cash_flow_krw == D("-100.05")
    assert result.remainder_quantity == D("0")
    assert result.book_source == c.SOURCE_RECORDER


def test_buy_partial_when_top_size_is_smaller_than_request() -> None:
    result = simulate(buy(qty="3", limit="101"), top(ask="100", ask_size="2"))
    assert result.outcome == c.OUTCOME_PARTIAL
    assert result.filled_quantity == D("2")
    assert result.remainder_quantity == D("1")
    assert result.cash_flow_krw == D("-200.1")


def test_buy_not_crossed_when_ask_is_above_limit() -> None:
    result = simulate(buy(limit="99"), top(ask="100"))
    assert result.outcome == c.OUTCOME_NOT_CROSSED
    assert result.reasons == (c.REASON_ASK_ABOVE_LIMIT,)
    assert result.filled_quantity is None
    assert result.cash_flow_krw is None


def test_no_book_at_decision_is_unknown_not_zero() -> None:
    result = simulate(buy(), None)
    assert result.outcome == c.OUTCOME_NO_BOOK
    assert result.reasons == (c.REASON_NO_BOOK_AT_DECISION,)
    assert result.book_source == c.SOURCE_NONE
    assert result.filled_quantity is None


def test_book_received_after_decision_is_never_used() -> None:
    result = simulate(buy(), top(at=T + timedelta(seconds=1)))
    assert result.outcome == c.OUTCOME_NO_BOOK
    assert result.reasons == (c.REASON_BOOK_AFTER_DECISION,)
    assert result.book_observed_at == T + timedelta(seconds=1)
    assert result.filled_quantity is None


def test_stale_book_is_refused_and_boundary_is_inclusive() -> None:
    stale = simulate(buy(), top(at=T - timedelta(seconds=6)))
    assert stale.outcome == c.OUTCOME_NO_BOOK
    edge = simulate(buy(), top(at=T - c.BOOK_MAX_AGE))
    assert edge.outcome == c.OUTCOME_FILLED


def test_snapshot_book_without_top_size_never_claims_a_fill_quantity() -> None:
    result = simulate(
        buy(qty="1"),
        top(ask_size=None, source=c.SOURCE_SNAPSHOT),
    )
    assert result.outcome == c.OUTCOME_SIZE_UNKNOWN
    assert result.reasons == (c.REASON_TOP_SIZE_UNRECORDED,)
    assert result.capped_quantity == D("1")
    assert result.filled_quantity is None
    assert result.cash_flow_krw is None
    assert result.book_source == c.SOURCE_SNAPSHOT


def test_zero_funds_is_its_own_outcome_and_never_orders() -> None:
    result = simulate(buy(available="0"), top(ask="100"))
    assert result.outcome == c.OUTCOME_ZERO_FUNDS
    assert result.reasons == (c.REASON_FUNDS_BELOW_ONE_UNIT,)
    assert result.filled_quantity is None


def test_funds_cap_the_buy_and_mark_the_fill_partial() -> None:
    # 100 * (1 + 0.0005) = 100.05 per unit, so 50.025 KRW buys exactly 0.5.
    result = simulate(buy(qty="1", available="50.025"), top(ask="100", ask_size="2"))
    assert result.outcome == c.OUTCOME_PARTIAL
    assert result.filled_quantity == D("0.5")
    assert c.REASON_CAPPED_BY_FUNDS in result.reasons


def test_sell_fills_against_displayed_bid_net_of_fee() -> None:
    result = simulate(sell(qty="1", limit="98", holdings=held("2")), top(bid="99"))
    assert result.outcome == c.OUTCOME_FILLED
    assert result.fill_price == D("99")
    assert result.fee_krw == D("0.0495")
    assert result.cash_flow_krw == D("98.9505")


def test_sell_without_confirmed_holdings_is_not_a_candidate() -> None:
    result = simulate(sell(holdings=None), top(bid="99"))
    assert result.outcome == c.OUTCOME_NO_CONFIRMED_HOLDINGS
    assert result.reasons == (c.REASON_NO_HOLDINGS,)


def test_holdings_confirmed_after_the_decision_do_not_count() -> None:
    late = held("2", confirmed_at=T + timedelta(minutes=1))
    result = simulate(sell(holdings=late), top(bid="99"))
    assert result.outcome == c.OUTCOME_NO_CONFIRMED_HOLDINGS
    assert result.reasons == (c.REASON_HOLDINGS_AFTER_DECISION,)


def test_sell_is_capped_to_confirmed_holdings_and_marked_partial() -> None:
    result = simulate(sell(qty="1", holdings=held("0.5")), top(bid="99", bid_size="2"))
    assert result.outcome == c.OUTCOME_PARTIAL
    assert result.filled_quantity == D("0.5")
    assert c.REASON_CAPPED_BY_HOLDINGS in result.reasons


def test_zero_holdings_and_uncrossed_bid_are_separate() -> None:
    assert simulate(sell(holdings=held("0")), top(bid="99")).reasons == (
        c.REASON_HOLDINGS_ZERO,
    )
    crossed = simulate(sell(limit="100", holdings=held("2")), top(bid="99"))
    assert crossed.outcome == c.OUTCOME_NOT_CROSSED
    assert crossed.reasons == (c.REASON_BID_BELOW_LIMIT,)


def test_no_fill_outcomes_are_distinct_values() -> None:
    assert len({c.OUTCOME_NOT_CROSSED, c.OUTCOME_NO_BOOK, c.OUTCOME_ZERO_FUNDS}) == 3
    assert c.OUTCOME_NO_CONFIRMED_HOLDINGS not in (c.OUTCOME_NO_BOOK,)


def test_decision_fields_are_validated_before_judgement() -> None:
    with pytest.raises(ValueError, match="available_krw"):
        simulate(Decision("d", "KRW-BTC", "buy", T, D("1"), D("1")), top())
    naive = Decision("d", "KRW-BTC", "sell", datetime(2026, 11, 30), D("1"), D("1"))
    with pytest.raises(ValueError, match="timezone"):
        simulate(naive, top())
    with pytest.raises(ValueError, match="quantity"):
        simulate(buy(qty="0.000000001"), top())
    with pytest.raises(ValueError, match="side"):
        simulate(Decision("d", "KRW-BTC", "hold", T, D("1"), D("1")), top())


def test_quantities_round_down_to_upbit_precision() -> None:
    assert floor_quantity(D("0.123456789")) == D("0.12345678")


def test_as_dict_writes_plain_decimal_strings() -> None:
    payload = simulate(buy(qty="1", limit="101"), top(ask="100")).as_dict()
    assert payload["fill_price"] == "100"
    assert payload["cash_flow_krw"] == "-100.05"
    assert payload["fee_rate_per_side"] == "0.0005"
    assert payload["outcome"] == c.OUTCOME_FILLED


def test_summary_lists_every_outcome_including_zero_counts() -> None:
    results = [
        simulate(buy(limit="99"), top(ask="100")),
        simulate(buy(), None),
    ]
    summary = summarize(results)
    assert summary["decisions"] == 2
    assert summary["outcomes"][c.OUTCOME_NOT_CROSSED] == 1
    assert summary["outcomes"][c.OUTCOME_NO_BOOK] == 1
    assert summary["outcomes"][c.OUTCOME_FILLED] == 0
    assert set(summary["outcomes"]) == set(c.FILL_OUTCOMES)


def test_a_sell_without_holdings_is_not_reported_as_missing_book() -> None:
    # No book at all, or a stale one: the holdings refusal still comes first.
    assert (
        simulate(sell(holdings=None), None).outcome == c.OUTCOME_NO_CONFIRMED_HOLDINGS
    )
    stale = top(at=T - timedelta(minutes=5))
    result = simulate(sell(holdings=None), stale)
    assert result.outcome == c.OUTCOME_NO_CONFIRMED_HOLDINGS
    assert result.reasons == (c.REASON_NO_HOLDINGS,)


def test_a_post_decision_holdings_confirmation_is_refused_before_the_book() -> None:
    late = held("2", confirmed_at=T + timedelta(seconds=30))
    result = simulate(sell(holdings=late), None)
    assert result.outcome == c.OUTCOME_NO_CONFIRMED_HOLDINGS
    assert result.reasons == (c.REASON_HOLDINGS_AFTER_DECISION,)


def test_an_eligible_sell_with_no_book_is_unknown_not_unfilled() -> None:
    result = simulate(sell(holdings=held("2")), None)
    assert result.outcome == c.OUTCOME_NO_BOOK
    assert result.reasons == (c.REASON_NO_BOOK_AT_DECISION,)


def test_stale_book_for_a_held_sell_is_no_book() -> None:
    result = simulate(sell(holdings=held("2")), top(at=T - timedelta(seconds=6)))
    assert result.outcome == c.OUTCOME_NO_BOOK
