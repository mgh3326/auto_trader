from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action
from app.services.brokers.binance.usdm_demo_live_pair.planning import (
    DemoBook,
    PlanRefused,
    client_order_id,
    ioc_price,
    parse_filters,
    plan_mirror,
)
from tests.services.brokers.binance.usdm_demo_live_pair.conftest import (
    BASE_MS,
    ENTRY_KEY,
    EXCHANGE_INFO_BTCUSDT,
    EXIT_KEY,
)


def action(
    *,
    side: str = "BUY",
    qty: str = "0.001",
    exit_order: bool = False,
    entry_key: str | None = None,
) -> P4Action:
    return P4Action(
        claim_key=EXIT_KEY if exit_order else ENTRY_KEY,
        signal_id="sig",
        symbol="BTCUSDT",
        side=side,
        qty=Decimal(qty),
        is_exit=exit_order,
        entry_key=entry_key,
        claim_time="2026-11-30T01:00:00+00:00",
        reference=Decimal("60000"),
        limit_price=Decimal("60120"),
        live_status="FILLED",
        live_qty=Decimal(qty),
        live_avg_price=Decimal("60010"),
        live_notional=Decimal("60.01"),
        live_order_id=1,
        live_update_time=BASE_MS,
        live_response_sha256="ab" * 32,
    )


def book(bid: str = "59990", ask: str = "60000", *, age_ms: int = 0) -> DemoBook:
    return DemoBook(bid=Decimal(bid), ask=Decimal(ask), time_ms=BASE_MS - age_ms)


FILTERS = parse_filters(EXCHANGE_INFO_BTCUSDT)


def test_client_order_id_is_deterministic_and_binance_safe() -> None:
    first = client_order_id(ENTRY_KEY)
    assert first == client_order_id(ENTRY_KEY)
    assert first != client_order_id(EXIT_KEY)
    assert len(first) == 32
    assert first.isalnum() and first.islower()


def test_ioc_price_rounds_inside_the_p4_band() -> None:
    tick = Decimal("0.10")
    lo, hi = Decimal("0.10"), Decimal("1000000")
    assert ioc_price("BUY", Decimal("60000"), tick, lo, hi) == Decimal("60120.0")
    assert ioc_price("SELL", Decimal("60000"), tick, lo, hi) == Decimal("59880.0")


def test_ioc_price_outside_filter_is_refused() -> None:
    with pytest.raises(PlanRefused) as caught:
        ioc_price(
            "BUY", Decimal("60000"), Decimal("0.10"), Decimal("0.10"), Decimal("100")
        )
    assert caught.value.reason == "price_outside_filter"


def test_entry_plan_mirrors_side_and_quantity() -> None:
    leg = plan_mirror(
        action(), book=book(), filters=FILTERS, now_ms=BASE_MS, demo_position=Decimal(0)
    )
    assert (leg.side, leg.qty, leg.reduce_only) == ("BUY", Decimal("0.001"), False)
    assert leg.price == Decimal("60120.0")
    assert leg.pair_of == ENTRY_KEY
    assert leg.reference == Decimal("60000")


def test_entry_notional_over_the_locked_cap_is_refused() -> None:
    big = action(qty="0.002")
    with pytest.raises(PlanRefused) as caught:
        plan_mirror(
            big, book=book(), filters=FILTERS, now_ms=BASE_MS, demo_position=Decimal(0)
        )
    assert caught.value.reason == "notional_over_cap"


def test_entry_off_step_is_refused() -> None:
    with pytest.raises(PlanRefused) as caught:
        plan_mirror(
            action(qty="0.0015"),
            book=book(),
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal(0),
        )
    assert caught.value.reason == "qty_off_step"


def test_stale_crossed_and_invalid_books_are_refused() -> None:
    with pytest.raises(PlanRefused) as stale:
        plan_mirror(
            action(),
            book=book(age_ms=6_000),
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal(0),
        )
    assert stale.value.reason == "book_stale"
    with pytest.raises(PlanRefused) as crossed:
        plan_mirror(
            action(),
            book=book(bid="60001", ask="60000"),
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal(0),
        )
    assert crossed.value.reason == "book_crossed"
    with pytest.raises(PlanRefused) as invalid:
        plan_mirror(
            action(),
            book=book(bid="0"),
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal(0),
        )
    assert invalid.value.reason == "book_invalid"


def test_exit_is_reduce_only_and_clipped_to_the_demo_position() -> None:
    exit_action = action(side="SELL", exit_order=True, entry_key=ENTRY_KEY, qty="0.005")
    leg = plan_mirror(
        exit_action,
        book=book(),
        filters=FILTERS,
        now_ms=BASE_MS,
        demo_position=Decimal("0.002"),
    )
    assert (leg.side, leg.qty, leg.reduce_only) == ("SELL", Decimal("0.002"), True)
    assert leg.price == Decimal(
        "59870.10"
    )  # SELL: demo bid 59990 * (1 - 0.002), ceiled


def test_exit_never_opens_exposure() -> None:
    exit_action = action(side="SELL", exit_order=True, entry_key=ENTRY_KEY)
    with pytest.raises(PlanRefused) as flat:
        plan_mirror(
            exit_action,
            book=book(),
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal(0),
        )
    assert flat.value.reason == "no_demo_position_to_exit"
    with pytest.raises(PlanRefused) as short:
        plan_mirror(
            exit_action,
            book=book(),
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal("-0.001"),
        )
    assert short.value.reason == "no_demo_position_to_exit"


def test_parse_filters_refuses_missing_or_nonpositive_fields() -> None:
    broken = {
        **EXCHANGE_INFO_BTCUSDT,
        "filters": [
            {
                "filterType": "LOT_SIZE",
                "minQty": "0",
                "maxQty": "1",
                "stepSize": "0.001",
            }
        ],
    }
    with pytest.raises(PlanRefused) as caught:
        parse_filters(broken)
    assert caught.value.reason == "filters_invalid"


def test_unknown_refusal_reason_cannot_be_constructed() -> None:
    with pytest.raises(ValueError):
        PlanRefused("made_up")


def test_cap_binds_the_ioc_limit_notional_not_the_reference() -> None:
    """Finding 2: qty*reference is under 63 but the 0.2% IOC limit pushes it over."""
    near_cap = DemoBook(bid=Decimal("62940"), ask=Decimal("62950"), time_ms=BASE_MS)
    with pytest.raises(PlanRefused) as caught:
        plan_mirror(
            action(),
            book=near_cap,
            filters=FILTERS,
            now_ms=BASE_MS,
            demo_position=Decimal(0),
        )
    assert caught.value.reason == "notional_over_cap"
