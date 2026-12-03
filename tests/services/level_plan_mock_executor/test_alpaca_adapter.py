"""Alpaca paper adapter over a fake paper account (hk 8212)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.config import settings
from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperOrderNotFound,
    AlpacaPaperRequestError,
)
from app.services.level_plan_mock_executor.alpaca_adapter import (
    UsVenueRules,
    account_ref_of,
    us_session,
    us_tick,
)
from app.services.mock_strategy.us_broker import PreDispatchRefusal

from .alpaca_helpers import (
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


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)


def adapter_at(now, **kwargs):
    fake = AlpacaFake(now=now, **kwargs)
    return fake, make_adapter(fake, lambda: fake.now)


async def place(adapter, **over):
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


def test_early_close_day_moves_the_post_session_start():
    from datetime import UTC, datetime

    # 2026-11-27 closes at 13:00 ET (18:00Z)
    assert us_session(datetime(2026, 11, 27, 17, 59, tzinfo=UTC)) == "us_regular"
    assert us_session(datetime(2026, 11, 27, 18, 0, tzinfo=UTC)) == "us_post"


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
    ("now", "session"),
    [(PRE, "us_pre"), (REGULAR, "us_regular"), (POST, "us_post"), (NIGHT, "us_closed")],
)
async def test_quote_session_comes_from_the_quote_time(now, session):
    fake, adapter = adapter_at(now)
    quote = await adapter.quote("AAPL")
    assert (quote.session, quote.venue) == (session, "US")
    assert (quote.best_bid, quote.best_ask) == (D("99.5"), D("99.9"))
    assert quote.observed_at == now - timedelta(seconds=1, microseconds=-123456)
    assert quote.bid_depth is None  # round-lot sizes are not share depth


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
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100")) == (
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
async def test_preflight_passes_in_each_tradable_session():
    for now in (PRE, REGULAR, POST):
        _, adapter = adapter_at(now)
        assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100")) is None


@pytest.mark.asyncio
async def test_preflight_refusal_reasons():
    fake, adapter = adapter_at(NIGHT)
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100")) == (
        "us_session_closed"
    )
    fake, adapter = adapter_at(PRE)
    fake.buying_power = D("10")
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100")) == (
        "insufficient_buying_power"
    )
    assert await adapter.send_preflight("AAPL", "sell", D("2"), D("100")) == (
        "insufficient_available_quantity"
    )
    fake.positions["AAPL"] = D("2")
    assert await adapter.send_preflight("AAPL", "sell", D("2"), D("100")) is None
    assert await adapter.send_preflight("AAPL", "sell", D("3"), D("100")) == (
        "insufficient_available_quantity"
    )
    fake.account_status = "ACCOUNT_UPDATED"
    assert await adapter.send_preflight("AAPL", "sell", D("2"), D("100")) == (
        "paper_account_not_active"
    )


@pytest.mark.asyncio
async def test_preflight_regular_session_needs_a_fresh_open_paper_clock():
    fake, adapter = adapter_at(REGULAR)
    clock_now = fake.now
    fake.now = clock_now - timedelta(minutes=5)  # broker clock lags our clock
    adapter._clock = lambda: clock_now
    assert await adapter.send_preflight("AAPL", "buy", D("2"), D("100")) == (
        "paper_clock_stale"
    )
