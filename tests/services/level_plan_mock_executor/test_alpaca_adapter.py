"""Alpaca paper adapter over a fake paper account (hk 8212)."""

from __future__ import annotations

import contextlib
from datetime import timedelta

import pytest

from app.core.config import settings
from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperOrderNotFound,
    AlpacaPaperRequestError,
)
from app.services.brokers.alpaca.schemas import OrderRequest
from app.services.level_plan_mock_executor.alpaca_adapter import (
    UsVenueRules,
    account_ref_of,
    us_session,
    us_tick,
)
from app.services.mock_strategy.us_broker import PreDispatchRefusal

from .alpaca_helpers import (
    EARLY,
    LATE,
    NIGHT,
    POST,
    PRE,
    REGULAR,
    SATURDAY,
    AlpacaFake,
    D,
    make_adapter,
)

pytestmark = pytest.mark.unit

CID = "lpm-e0-abcdefabcdefabcdefabcd"
STOP = "lpm-s0-abcdefabcdefabcdefabcd"
TARGET = "lpm-t0-abcdefabcdefabcdefabcd"


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)


def adapter_at(now, **kwargs):
    fake = AlpacaFake(now=now, **kwargs)
    return fake, make_adapter(fake, lambda: fake.now)


async def place(adapter, **over):
    # an order is only ever sent on the authority of a quote read just before it
    with contextlib.suppress(ValueError):
        await adapter.quote(over.get("symbol", "AAPL"))
    args = {
        "symbol": "AAPL",
        "side": "buy",
        "qty": D("2"),
        "price": D("100.00"),
        "client_order_id": CID,
        "confirm": True,
    }
    return await adapter.place_limit(**{**args, **over})


# ----- sessions and ticks -----------------------------------------------------


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (PRE, "us_pre"),
        (PRE.replace(hour=9, minute=0), "us_pre"),  # 04:00 ET
        (PRE.replace(hour=8, minute=59), None),
        (REGULAR, "us_regular"),
        (REGULAR.replace(hour=14, minute=30), "us_regular"),  # the open
        (REGULAR.replace(hour=14, minute=29), "us_pre"),
        (REGULAR.replace(hour=21, minute=0), "us_post"),  # the close
        (POST, "us_post"),
        (NIGHT, None),  # 21:00 ET
        (SATURDAY, None),
    ],
)
def test_session_labels_follow_the_xnys_calendar(at, expected):
    assert us_session(at) == expected


def test_early_close_day_has_no_after_hours_session():
    from datetime import UTC, datetime

    # 2026-11-27 closes at 13:00 ET (18:00Z); Alpaca offers no after-hours that day
    assert us_session(datetime(2026, 11, 27, 17, 59, tzinfo=UTC)) == "us_regular"
    assert us_session(datetime(2026, 11, 27, 18, 0, tzinfo=UTC)) is None
    assert us_session(datetime(2026, 11, 27, 22, 0, tzinfo=UTC)) is None
    # pre-market on that day is unchanged
    assert us_session(datetime(2026, 11, 27, 13, 0, tzinfo=UTC)) == "us_pre"


def test_naive_times_are_refused():
    from datetime import datetime

    with pytest.raises(ValueError):
        us_session(datetime(2026, 12, 3, 12, 0))


def test_ticks_are_cents_from_one_dollar_and_sub_cent_below():
    assert us_tick(D("1")) == D("0.01") and us_tick(D("0.9999")) == D("0.0001")
    rules = UsVenueRules(None, D("0.01"))
    assert rules.price_down(D("100.019")) == D("100.01")
    assert rules.price_up(D("100.011")) == D("100.02")
    assert rules.price_down(D("0.12345")) == D("0.1234")
    assert rules.price_up(D("0.12341")) == D("0.1235")


@pytest.mark.asyncio
async def test_rules_are_whole_shares_only():
    _, adapter = adapter_at(PRE)
    rules = await adapter.rules("AAPL")
    assert rules.market.floor(D("2.9"), D("100")) == D("2")
    with pytest.raises(ValueError):
        rules.market.floor(D("0.9"), D("100"))  # never rounded up


def test_account_ref_matches_the_rob1474_journal_reference():
    ref = account_ref_of("acct-1")
    assert ref.startswith("alpaca_paper:") and len(ref) == len("alpaca_paper:") + 24


# ----- quote ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "expected_session"),
    [(PRE, "us_pre"), (REGULAR, "us_regular"), (POST, "us_post")],
)
async def test_quote_session_comes_from_the_quote_time(now, expected_session):
    fake, adapter = adapter_at(now)
    quote = await adapter.quote("AAPL")
    assert (quote.session, quote.venue) == (expected_session, "US")
    assert (quote.best_bid, quote.best_ask) == (D("99.5"), D("99.9"))
    assert quote.observed_at == now - timedelta(seconds=1, microseconds=-123456)
    assert quote.bid_depth is None  # round-lot sizes are not share depth


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [EARLY, LATE, NIGHT])
async def test_no_quote_is_produced_outside_the_iex_feed_hours(now):
    # 04:00-08:00 and 17:00-20:00 ET are tradable sessions but have no IEX quote
    _, adapter = adapter_at(now)
    with pytest.raises(ValueError, match="IEX feed hours"):
        await adapter.quote("AAPL")


@pytest.mark.asyncio
async def test_a_one_sided_quote_is_refused():
    fake, adapter = adapter_at(PRE, bid="0")
    with pytest.raises(ValueError):
        await adapter.quote("AAPL")


# ----- orders -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "extended"),
    [(PRE, True), (POST, True), (REGULAR, None)],
)
async def test_orders_are_whole_share_day_limits_extended_outside_regular(
    now, extended
):
    fake, adapter = adapter_at(now)
    evidence = await place(adapter)
    (request,) = fake.submitted
    assert (request.type, request.time_in_force) == ("limit", "day")
    assert request.extended_hours is extended
    assert request.qty == D("2") and request.limit_price == D("100.00")
    assert request.client_order_id == CID
    # Marketable (ask 99.9 <= 100): filled and proven by the FILL activity
    assert evidence.terminal and evidence.filled_qty == D("2")
    assert evidence.price == D("100.00")


@pytest.mark.asyncio
async def test_fractional_quantity_is_refused_before_the_post():
    fake, adapter = adapter_at(PRE)
    with pytest.raises(PreDispatchRefusal):
        await place(adapter, qty=D("1.5"))
    assert fake.submitted == []


@pytest.mark.asyncio
async def test_closed_session_is_refused_before_the_post():
    fake, adapter = adapter_at(NIGHT)
    with pytest.raises(PreDispatchRefusal):
        await place(adapter)
    assert fake.submitted == []


@pytest.mark.asyncio
async def test_confirm_is_required_before_the_post():
    fake, adapter = adapter_at(PRE)
    with pytest.raises(PreDispatchRefusal):
        await place(adapter, confirm=False)
    with pytest.raises(PreDispatchRefusal):
        await adapter.cancel(symbol="AAPL", client_order_id=CID, confirm=False)
    assert fake.submitted == [] and fake.cancels == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag", ["mock_strategy_us_enabled", "alpaca_paper_automated_submit_enabled"]
)
async def test_both_existing_alpaca_gates_are_required(monkeypatch, flag):
    monkeypatch.setattr(settings, flag, False)
    fake, adapter = adapter_at(PRE)
    with pytest.raises(PreDispatchRefusal):
        await place(adapter)
    with pytest.raises(PreDispatchRefusal):
        await adapter.cancel(symbol="AAPL", client_order_id=CID, confirm=True)
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "alpaca_paper_gates_off"
    )
    assert fake.submitted == []


@pytest.mark.asyncio
async def test_a_rejected_post_propagates_as_is_never_as_a_refusal():
    fake, adapter = adapter_at(PRE)
    fake.fail_submit = AlpacaPaperRequestError("HTTP 429", status_code=429)
    with pytest.raises(AlpacaPaperRequestError) as raised:
        await place(adapter)
    assert raised.value.status_code == 429
    assert not isinstance(raised.value, PreDispatchRefusal)


@pytest.mark.asyncio
async def test_an_order_that_differs_from_the_request_is_refused():
    fake, adapter = adapter_at(PRE, ask="150")  # not marketable: stays new
    await place(adapter)
    with pytest.raises(ValueError, match="size/price mismatch"):
        await adapter.evidence(
            symbol="AAPL", side="buy", qty=D("3"), price=D("100"), client_order_id=CID
        )
    with pytest.raises(ValueError, match="identity mismatch"):
        await adapter.evidence(
            symbol="MSFT", side="buy", qty=D("2"), price=D("100"), client_order_id=CID
        )


@pytest.mark.asyncio
async def test_an_unknown_status_is_refused_not_guessed():
    fake, adapter = adapter_at(PRE, ask="150")
    await place(adapter)
    fake.orders[CID] = fake.orders[CID].model_copy(update={"status": "replaced"})
    with pytest.raises(ValueError, match="unsupported broker order status"):
        await adapter.evidence(
            symbol="AAPL", side="buy", qty=D("2"), price=D("100"), client_order_id=CID
        )


@pytest.mark.asyncio
async def test_a_reported_fill_needs_matching_fill_activities():
    fake, adapter = adapter_at(PRE)
    await place(adapter)
    fake.fills[fake.orders[CID].id].clear()
    with pytest.raises(ValueError, match="fill coverage incomplete"):
        await adapter.evidence(
            symbol="AAPL", side="buy", qty=D("2"), price=D("100"), client_order_id=CID
        )


@pytest.mark.asyncio
async def test_evidence_404_is_the_only_absence_proof():
    fake, adapter = adapter_at(PRE)
    with pytest.raises(AlpacaPaperOrderNotFound):
        await adapter.evidence(
            symbol="AAPL", side="buy", qty=D("2"), price=D("100"), client_order_id=CID
        )
    assert await adapter.confirm_absence(
        None, window_start=PRE, other_order_ids=frozenset()
    )


@pytest.mark.asyncio
async def test_cancel_looks_the_order_up_and_tolerates_a_finished_order():
    fake, adapter = adapter_at(PRE, ask="150")
    await place(adapter)
    await adapter.cancel(symbol="AAPL", client_order_id=CID, confirm=True)
    assert fake.orders[CID].status == "canceled"
    fake.cancel_error = AlpacaPaperRequestError("HTTP 422", status_code=422)
    await adapter.cancel(symbol="AAPL", client_order_id=CID, confirm=True)
    fake.cancel_error = AlpacaPaperRequestError("HTTP 429", status_code=429)
    with pytest.raises(AlpacaPaperRequestError):
        await adapter.cancel(symbol="AAPL", client_order_id=CID, confirm=True)


# ----- send preflight ---------------------------------------------------------


@pytest.mark.asyncio
async def test_preflight_passes_in_each_quoted_session():
    for now in (PRE, REGULAR, POST):
        _, adapter = adapter_at(now)
        await adapter.quote("AAPL")
        assert (
            await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) is None
        )


@pytest.mark.asyncio
async def test_preflight_refusal_reasons():
    fake, adapter = adapter_at(NIGHT)
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "us_session_closed"
    )
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    fake.buying_power = D("10")
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "insufficient_buying_power"
    )
    fake.account_status = "ACCOUNT_UPDATED"
    assert await adapter.send_preflight("AAPL", "sell", D("2"), D("100"), STOP) == (
        "paper_account_not_active"
    )


@pytest.mark.asyncio
async def test_exits_are_sized_from_the_journal_never_from_account_positions():
    # ESC 742990: the account is shared and netted, so no executor sizes or exits
    # from an account-wide position read; only its own journaled fills count.
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    assert await adapter.send_preflight("AAPL", "sell", D("2"), D("100"), STOP) is None
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) is None
    assert fake.position_reads == 0
    with pytest.raises(ValueError):
        await adapter.free_balance("AAPL")


@pytest.mark.asyncio
async def test_open_orders_are_queried_filtered_by_symbol_and_opposite_side():
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID)
    assert fake.open_order_queries == [("AAPL", "sell")]


@pytest.mark.asyncio
async def test_a_malformed_open_orders_answer_is_never_an_empty_book():
    from app.services.brokers.alpaca.exceptions import AlpacaPaperRequestError

    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    fake.open_orders_malformed = True
    with pytest.raises(AlpacaPaperRequestError):
        await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID)


@pytest.mark.asyncio
async def test_a_dispatch_outside_the_iex_window_is_refused_before_the_post():
    from datetime import UTC, datetime

    fake, adapter = adapter_at(datetime(2026, 12, 3, 21, 59, 0, tzinfo=UTC))  # 16:59 ET
    await adapter.quote("AAPL")  # a post-session quote inside the IEX window
    fake.now = datetime(2026, 12, 3, 22, 0, 2, tzinfo=UTC)  # 17:00:02 ET at dispatch
    adapter._authorized["AAPL"] = ("us_post", fake.now)
    with pytest.raises(PreDispatchRefusal, match="IEX quote window"):
        await adapter.place_limit(
            symbol="AAPL",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
            confirm=True,
        )
    assert fake.submitted == []


@pytest.mark.asyncio
async def test_a_send_needs_the_authorizing_quote():
    fake, adapter = adapter_at(PRE)
    # no quote read yet
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "no_authorizing_quote"
    )
    with pytest.raises(PreDispatchRefusal, match="no_authorizing_quote"):
        await adapter.place_limit(
            symbol="AAPL",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
            confirm=True,
        )
    assert fake.submitted == []


@pytest.mark.asyncio
async def test_a_session_change_after_the_quote_refuses_the_post():
    from datetime import UTC, datetime

    fake, adapter = adapter_at(
        datetime(2026, 12, 3, 20, 59, 58, tzinfo=UTC)
    )  # 15:59:58
    await adapter.quote("AAPL")
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) is None
    fake.now = datetime(2026, 12, 3, 21, 0, 2, tzinfo=UTC)  # 16:00:02: now after-hours
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "session_changed_since_quote"
    )
    with pytest.raises(PreDispatchRefusal, match="session_changed_since_quote"):
        await adapter.place_limit(  # no fresh quote: the old one authorizes nothing
            symbol="AAPL",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
            confirm=True,
        )
    assert fake.submitted == []  # never sent as an extended-hours order


@pytest.mark.asyncio
async def test_an_old_quote_stops_authorizing():
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    fake.now = fake.now + timedelta(seconds=11)
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "quote_authorization_expired"
    )


@pytest.mark.asyncio
async def test_preflight_regular_session_needs_a_fresh_open_paper_clock():
    fake, adapter = adapter_at(REGULAR)
    clock_now = fake.now
    await adapter.quote("AAPL")
    fake.now = clock_now - timedelta(minutes=5)  # broker clock lags our clock
    adapter._clock = lambda: clock_now
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "paper_clock_stale"
    )


# ----- review round 2 (hk 8212) ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [PRE, REGULAR, POST, EARLY, NIGHT])
async def test_a_target_rests_gtc_in_any_session_without_a_quote(now):
    # A DAY target would be cancelled at the close and never re-armed (one target
    # per episode): targets follow a proven fill, are not quote-driven and rest GTC.
    fake, adapter = adapter_at(now, ask="150")  # not marketable: stays resting
    fake.positions["AAPL"] = D("2")
    assert (
        await adapter.send_preflight("AAPL", "sell", D("2"), D("110"), TARGET) is None
    )
    await adapter.place_limit(
        symbol="AAPL",
        side="sell",
        qty=D("2"),
        price=D("110.00"),
        client_order_id=TARGET,
        confirm=True,
    )
    (request,) = fake.submitted
    assert (request.time_in_force, request.extended_hours) == ("gtc", None)
    evidence = await adapter.evidence(
        symbol="AAPL",
        side="sell",
        qty=D("2"),
        price=D("110.00"),
        client_order_id=TARGET,
    )
    assert not evidence.terminal and evidence.status == "NEW"


@pytest.mark.asyncio
async def test_entries_and_stops_stay_day_orders():
    fake, adapter = adapter_at(PRE, ask="150")
    fake.positions["AAPL"] = D("2")
    await adapter.quote("AAPL")
    for cid, side, price in ((CID, "buy", D("100")), (STOP, "sell", D("101"))):
        await adapter.place_limit(
            symbol="AAPL",
            side=side,
            qty=D("2"),
            price=price,
            client_order_id=cid,
            confirm=True,
        )
    assert [r.time_in_force for r in fake.submitted] == ["day", "day"]


@pytest.mark.asyncio
async def test_a_stale_quote_never_authorizes_and_clears_an_earlier_authorization():
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) is None
    fake.quote_time = PRE - timedelta(seconds=30)  # the latest IEX quote is 30 s old
    await adapter.quote("AAPL")  # a readable quote, but not a fresh one
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "no_authorizing_quote"
    )
    with pytest.raises(PreDispatchRefusal, match="no_authorizing_quote"):
        await adapter.place_limit(
            symbol="AAPL",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
            confirm=True,
        )
    assert fake.submitted == []


@pytest.mark.asyncio
async def test_a_one_sided_quote_after_a_valid_one_clears_the_authorization():
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) is None
    fake.bid = D("0")  # the next read of the same symbol is one-sided
    with pytest.raises(ValueError):
        await adapter.quote("AAPL")
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "no_authorizing_quote"
    )


@pytest.mark.asyncio
async def test_authorization_is_rechecked_after_the_preflight_round_trips():
    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")
    original = fake.get_account

    async def slow_account():
        fake.now = fake.now + timedelta(seconds=11)  # the reads take a while
        return await original()

    fake.get_account = slow_account
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "quote_authorization_expired"
    )


@pytest.mark.asyncio
async def test_an_account_without_explicit_permission_fields_is_not_tradable():
    from app.services.brokers.alpaca.schemas import AccountSnapshot

    fake, adapter = adapter_at(PRE)
    await adapter.quote("AAPL")

    async def incomplete():  # ACTIVE, but the block flags were never reported
        return AccountSnapshot(
            id="acct-1",
            buying_power=D("1000"),
            cash=D("1000"),
            portfolio_value=D("1000"),
            status="ACTIVE",
        )

    fake.get_account = incomplete
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "paper_account_not_active"
    )


@pytest.mark.asyncio
async def test_a_buy_waits_for_another_executors_open_sell_order():
    fake, adapter = adapter_at(PRE, ask="150")
    await adapter.quote("AAPL")
    fake.fail_submit = None
    # a resting sell (e.g. a ROB-1474 short) from another executor on the shared account
    await fake.submit_order(
        OrderRequest(
            symbol="AAPL",
            qty=D("1"),
            side="sell",
            type="limit",
            time_in_force="day",
            limit_price=D("200"),
            client_order_id="rob1474-other",
        )
    )
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "opposite_open_order"
    )


@pytest.mark.asyncio
async def test_the_iex_window_is_judged_after_the_preflight_reads():
    from datetime import UTC, datetime

    fake, adapter = adapter_at(
        datetime(2026, 12, 3, 21, 59, 59, tzinfo=UTC)
    )  # 16:59:59 ET
    await adapter.quote("AAPL")
    original = fake.get_account

    async def slow_account():
        fake.now = datetime(2026, 12, 3, 22, 0, 1, tzinfo=UTC)  # 17:00:01 ET
        adapter._authorized["AAPL"] = ("us_post", fake.now)  # keep authorization fresh
        return await original()

    fake.get_account = slow_account
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100"), CID) == (
        "outside_iex_quote_window"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["canceled", "expired", "partially_filled", "filled"]
)
async def test_a_missing_cumulative_fill_is_never_a_terminal_zero_fill(status):
    fake, adapter = adapter_at(PRE, ask="150")
    await place(adapter)
    order = fake.orders[CID]
    order.status = status
    order.filled_qty = None
    with pytest.raises(ValueError, match="cumulative fill quantity"):
        await adapter.evidence(
            symbol="AAPL", side="buy", qty=D("2"), price=D("100"), client_order_id=CID
        )


@pytest.mark.asyncio
async def test_a_resting_order_without_filled_qty_is_still_a_zero_fill():
    fake, adapter = adapter_at(PRE, ask="150")
    await place(adapter)
    fake.orders[CID].filled_qty = None  # status stays "accepted"/"new"
    evidence = await adapter.evidence(
        symbol="AAPL", side="buy", qty=D("2"), price=D("100"), client_order_id=CID
    )
    assert evidence.filled_qty == 0 and not evidence.terminal
