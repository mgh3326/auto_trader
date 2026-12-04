"""manual_paper_orders: manual Alpaca paper ledger orders, one row each, against the contract."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.models.review import AlpacaPaperOrderLedger
from app.services.retro_v1 import RetroReadError, read_manual_paper_orders
from app.services.retro_v1.envelope import MAX_SOURCE_ROWS, make_ref
from tests.services.retro_v1.support import FakeSession, operational_error, validate

pytestmark = pytest.mark.unit

ROUTE = "FROM review.alpaca_paper_order_ledger"
BUY_COID = "rob74-crypto-1111111111111111"
SELL_COID = "rob74-crypto-2222222222222222"
BROKER_BUY_ID = "synthetic-broker-order-buy"
BROKER_SELL_ID = "synthetic-broker-order-sell"
BUY_AT = datetime(2026, 11, 28, 14, 29, tzinfo=UTC)
SELL_AT = datetime(2026, 11, 28, 14, 31, tzinfo=UTC)


def order(
    id_: int,
    cid: str,
    *,
    side: str = "buy",
    at: datetime = BUY_AT,
    account_mode: str = "alpaca_paper_crypto",
    symbol: str = "BTC/USD",
    **kw: object,
) -> AlpacaPaperOrderLedger:
    """A synthetic execution row: a buy or a sell at the post-hk 7195 ledger scale."""
    values: dict[str, object] = {
        "id": id_,
        "client_order_id": cid,
        "lifecycle_correlation_id": cid,
        "record_kind": "execution",
        "broker": "alpaca",
        "account_mode": account_mode,
        "lifecycle_state": "filled",
        "execution_symbol": symbol,
        "execution_venue": "alpaca_paper",
        "instrument_type": "crypto",
        "side": side,
        "order_type": "limit",
        "requested_qty": Decimal("0.2") if side == "buy" else Decimal("0.123456789"),
        "requested_notional": None,
        "requested_price": None,
        "currency": "USD",
        "filled_qty": Decimal("0.2") if side == "buy" else Decimal("0.123456789"),
        "filled_avg_price": (
            Decimal("64000.12345678") if side == "buy" else Decimal("64100.00000001")
        ),
        "broker_order_id": BROKER_BUY_ID if side == "buy" else BROKER_SELL_ID,
        "submitted_at": at,
        "reconciled_at": at,
        "created_at": at,
        "preview_payload": None,
        "fee_amount": None,
    }
    values.update(kw)
    return AlpacaPaperOrderLedger(**values)


def pair_example() -> list[AlpacaPaperOrderLedger]:
    """A synthetic buy and sell with no explicit link: the manual path writes none."""
    return [order(101, BUY_COID), order(102, SELL_COID, side="sell", at=SELL_AT)]


def row_of(response: dict, cid: str) -> dict:
    ref = make_ref("manual_order", cid)
    return next(r for r in response["data"] if r["order_ref"] == ref)


@pytest.mark.asyncio
async def test_two_order_example_shows_both_rows_unpaired_with_fee_unverified():
    response = await read_manual_paper_orders(FakeSession({ROUTE: pair_example()}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] == 2
    buy = row_of(response, BUY_COID)
    sell = row_of(response, SELL_COID)
    for row in (buy, sell):
        assert row["mode"] == "mock"
        assert row["origin"] == "manual"
        assert row["basis"] == "recorded"
        assert row["lifecycle_state"] == "filled"
        assert row["venue"] == "alpaca_paper_crypto"
        assert row["currency"] == "USD"
        assert row["pair_state"] == "unpaired"
        assert row["pair_reason"] == "unpaired_manual_order"
        assert row["paired_order_ref"] is None
        assert row["gross_price_pnl"] is None
        assert row["fee"] is None
        assert row["fee_reason"] == "fee_unverified"
        assert row["net_pnl"] is None
        assert row["net_pnl_reason"] == "fee_unverified"
        assert row["broker_fill_time"] is None
        assert row["broker_fill_time_basis"] is None
    assert buy["requested_quantity"] == "0.2"
    assert buy["filled_quantity"] == "0.2"
    assert buy["average_fill_price"] == "64000.12345678"
    # the sell's stored nine-decimal values are encoded as exact decimal strings
    assert sell["requested_quantity"] == "0.123456789"
    assert sell["filled_quantity"] == "0.123456789"
    assert sell["average_fill_price"] == "64100.00000001"


@pytest.mark.asyncio
async def test_orb_order_row_reports_orb_origin():
    orb = order(
        103,
        "orbp-20261128-QQQ-entry",
        side="buy",
        account_mode="alpaca_paper",
        symbol="QQQ",
        instrument_type="equity_us",
    )
    response = await read_manual_paper_orders(FakeSession({ROUTE: [orb]}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["data"][0]["origin"] == "orb"


@pytest.mark.asyncio
async def test_references_are_opaque_and_no_broker_order_number_is_exposed():
    response = await read_manual_paper_orders(FakeSession({ROUTE: pair_example()}))
    dumped = json.dumps(response)
    assert BROKER_BUY_ID not in dumped
    assert BROKER_SELL_ID not in dumped
    assert BUY_COID not in dumped
    assert SELL_COID not in dumped
    assert all(r["broker_order_bound"] is True for r in response["data"])


@pytest.mark.asyncio
async def test_a_lone_buy_is_unpaired():
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [order(101, BUY_COID)]})
    )
    validate(response, "ManualPaperOrdersResponse")
    (row,) = response["data"]
    assert row["side"] == "buy"
    assert row["pair_state"] == "unpaired"
    assert row["pair_reason"] == "unpaired_manual_order"
    assert row["gross_price_pnl"] is None


@pytest.mark.asyncio
async def test_explicit_link_pairs_both_rows_and_gives_gross_price_pnl_only_then():
    sell = order(
        102,
        SELL_COID,
        side="sell",
        at=SELL_AT,
        preview_payload={"source_buy_client_order_id": BUY_COID},
    )
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [order(101, BUY_COID), sell]})
    )
    validate(response, "ManualPaperOrdersResponse")
    buy = row_of(response, BUY_COID)
    sold = row_of(response, SELL_COID)
    assert buy["pair_state"] == "paired"
    assert buy["pair_reason"] is None
    assert buy["paired_order_ref"] == make_ref("manual_order", SELL_COID)
    assert buy["gross_price_pnl"] is None
    assert sold["pair_state"] == "paired"
    assert sold["paired_order_ref"] == make_ref("manual_order", BUY_COID)
    # (64100.00000001 - 64000.12345678) x min(0.2, 0.123456789), exact
    assert sold["gross_price_pnl"] == "12.33043732359548847"
    assert sold["fee"] is None and sold["net_pnl"] is None


@pytest.mark.asyncio
async def test_a_buy_named_by_two_sells_is_ambiguous_for_all_of_them():
    link = {"source_buy_client_order_id": BUY_COID}
    sells = [
        order(
            88,
            "rob74-crypto-3333333333333333",
            side="sell",
            at=SELL_AT,
            preview_payload=link,
        ),
        order(
            89,
            "rob74-crypto-4444444444444444",
            side="sell",
            at=SELL_AT,
            preview_payload=link,
        ),
    ]
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [order(101, BUY_COID), *sells]})
    )
    validate(response, "ManualPaperOrdersResponse")
    for row in response["data"]:
        assert row["pair_state"] == "unpaired"
        assert row["pair_reason"] == "ambiguous_manual_link"
        assert row["gross_price_pnl"] is None


@pytest.mark.asyncio
async def test_a_link_to_a_missing_or_other_account_buy_is_not_a_pair():
    dangling = order(
        102,
        SELL_COID,
        side="sell",
        at=SELL_AT,
        preview_payload={"source_buy_client_order_id": "rob74-crypto-9999999999999999"},
    )
    other_account = order(
        102,
        SELL_COID,
        side="sell",
        at=SELL_AT,
        preview_payload={"source_buy_client_order_id": BUY_COID},
        account_mode="alpaca_paper",
    )
    for sell in (dangling, other_account):
        response = await read_manual_paper_orders(
            FakeSession({ROUTE: [order(101, BUY_COID), sell]})
        )
        validate(response, "ManualPaperOrdersResponse")
        assert all(r["pair_state"] == "unpaired" for r in response["data"])
        assert row_of(response, SELL_COID)["pair_reason"] == "unpaired_manual_order"


@pytest.mark.asyncio
async def test_rows_outside_the_manual_origin_are_not_listed():
    automated = order(90, "rob842a-crypto-5555555555555555")
    lab = order(91, "rob73-6666666666666666", account_mode="alpaca_paper_lab")
    plan = order(92, "rob73-7777777777777777", record_kind="plan")
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [automated, lab, plan, order(101, BUY_COID)]})
    )
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] == 1
    assert response["data"][0]["order_ref"] == make_ref("manual_order", BUY_COID)


@pytest.mark.asyncio
async def test_a_stored_fee_amount_is_still_not_claimed():
    row = order(101, BUY_COID, fee_amount=Decimal("0.5"))
    response = await read_manual_paper_orders(FakeSession({ROUTE: [row]}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["data"][0]["fee"] is None
    assert response["data"][0]["fee_reason"] == "fee_unverified"


def booked_pair(
    *, sold: str = "0.1995", **changes: object
) -> list[AlpacaPaperOrderLedger]:
    """A linked buy and sell whose fees the ledger service has booked (hk 6890)."""
    buy = order(
        101,
        BUY_COID,
        filled_avg_price=Decimal("64000"),
        fee_amount=Decimal("0.000500000000000000"),
        fee_currency="BTC",
        net_received_qty=Decimal("0.199500000000000000"),
    )
    sell_values: dict[str, object] = {
        "side": "sell",
        "at": SELL_AT,
        "preview_payload": {"source_buy_client_order_id": BUY_COID},
        "filled_qty": Decimal(sold),
        "filled_avg_price": Decimal("65000"),
        # 25 bps of 0.1995 x 65000
        "fee_amount": Decimal("32.42") if sold == "0.1995" else Decimal("16.25"),
        "fee_currency": "USD",
        **changes,
    }
    return [buy, order(102, SELL_COID, **sell_values)]


@pytest.mark.asyncio
async def test_booked_fees_replace_fee_unverified_and_give_net_pnl():
    response = await read_manual_paper_orders(FakeSession({ROUTE: booked_pair()}))
    validate(response, "ManualPaperOrdersResponse")
    buy = row_of(response, BUY_COID)
    sell = row_of(response, SELL_COID)
    assert (buy["fee"], buy["fee_currency"], buy["fee_reason"]) == (
        "0.000500000000000000",
        "BTC",
        "fee_booked",
    )
    assert (sell["fee"], sell["fee_currency"], sell["fee_reason"]) == (
        "32.42",
        "USD",
        "fee_booked",
    )
    # 0.1995 x 65000 - 32.42 - 0.2 x 64000; no USD value for the BTC fee
    assert Decimal(sell["net_pnl"]) == Decimal("135.08")
    assert sell["net_pnl_reason"] == "net_computed"
    assert (buy["net_pnl"], buy["net_pnl_reason"]) == (None, "not_paired_sell")
    assert {"field": "data.0.net_pnl", "reason": "not_applicable"} in (
        response["unknowns"]
    )
    assert not any(
        u["field"] in {"data.0.fee", "data.1.fee", "data.1.net_pnl"}
        for u in response["unknowns"]
    )


@pytest.mark.asyncio
async def test_net_pnl_is_null_with_a_reason_when_the_round_trip_is_partial():
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: booked_pair(sold="0.1")})
    )
    validate(response, "ManualPaperOrdersResponse")
    sell = row_of(response, SELL_COID)
    assert sell["fee"] == "16.25"
    assert (sell["net_pnl"], sell["net_pnl_reason"]) == (
        None,
        "round_trip_incomplete",
    )
    assert {"field": "data.1.net_pnl", "reason": "incomplete_evidence"} in (
        response["unknowns"]
    )


@pytest.mark.asyncio
async def test_one_unbooked_fee_leaves_net_pnl_unverified():
    rows = booked_pair()
    rows[0].fee_amount = None
    response = await read_manual_paper_orders(FakeSession({ROUTE: rows}))
    validate(response, "ManualPaperOrdersResponse")
    sell = row_of(response, SELL_COID)
    assert sell["fee_reason"] == "fee_booked"
    assert (sell["net_pnl"], sell["net_pnl_reason"]) == (None, "fee_unverified")
    assert row_of(response, BUY_COID)["fee_reason"] == "fee_unverified"
    assert "fee_currency" not in row_of(response, BUY_COID)


@pytest.mark.parametrize(
    "changes",
    [
        {"filled_qty": Decimal("0.3")},  # the fill moved after booking
        {"fee_evidence_reason": "fee_pending_eod"},
        {"fee_currency": "BTC"},
        {"account_mode": "alpaca_paper"},
    ],
)
@pytest.mark.asyncio
async def test_a_fee_that_no_longer_matches_its_row_is_not_claimed(changes):
    rows = booked_pair()
    for key, value in changes.items():
        setattr(rows[1], key, value)
    response = await read_manual_paper_orders(FakeSession({ROUTE: rows}))
    validate(response, "ManualPaperOrdersResponse")
    sell = row_of(response, SELL_COID)
    assert (sell["fee"], sell["fee_reason"]) == (None, "fee_unverified")
    assert (sell["net_pnl"], sell["net_pnl_reason"]) == (None, "fee_unverified")
    assert "fee_currency" not in sell


@pytest.mark.asyncio
async def test_a_notional_sized_order_explains_its_null_quantity():
    row = order(
        101,
        BUY_COID,
        requested_qty=None,
        requested_notional=Decimal("500.00"),
    )
    response = await read_manual_paper_orders(FakeSession({ROUTE: [row]}))
    validate(response, "ManualPaperOrdersResponse")
    data = response["data"][0]
    assert data["requested_quantity"] is None
    assert data["requested_notional"] == "500.00"
    assert {"field": "data.0.requested_quantity", "reason": "not_applicable"} in (
        response["unknowns"]
    )


@pytest.mark.asyncio
async def test_venue_filter_and_invalid_venue():
    rows = [
        order(101, BUY_COID),
        order(
            86,
            "rob73-8888888888888888",
            symbol="SPY",
            account_mode="alpaca_paper",
            instrument_type="equity_us",
        ),
    ]
    session = FakeSession({ROUTE: rows})
    response = await read_manual_paper_orders(session, venue="alpaca_paper")
    validate(response, "ManualPaperOrdersResponse")
    assert [r["venue"] for r in response["data"]] == ["alpaca_paper"]
    with pytest.raises(RetroReadError):
        await read_manual_paper_orders(session, venue="kis_live")


@pytest.mark.asyncio
async def test_a_failed_read_is_unknown_not_an_empty_list():
    response = await read_manual_paper_orders(FakeSession({ROUTE: operational_error()}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] is None
    assert response["data"] == []
    fields = {(u["field"], u["reason"]) for u in response["unknowns"]}
    assert ("source.alpaca_paper_order_ledger", "upstream_error") in fields
    assert ("total", "count_unavailable") in fields


@pytest.mark.asyncio
async def test_a_read_at_the_cap_is_cut_off_and_never_counted():
    rows = [order(i + 1, f"rob73-{i:016d}") for i in range(MAX_SOURCE_ROWS + 1)]
    response = await read_manual_paper_orders(FakeSession({ROUTE: rows}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] is None
    assert response["data"] == []
    fields = {(u["field"], u["reason"]) for u in response["unknowns"]}
    assert ("source.alpaca_paper_order_ledger", "unavailable") in fields


@pytest.mark.asyncio
async def test_pagination_pages_the_population_and_rejects_a_foreign_cursor():
    rows = [order(101, BUY_COID), order(102, SELL_COID, side="sell", at=SELL_AT)]
    first = await read_manual_paper_orders(FakeSession({ROUTE: rows}), limit=1)
    validate(first, "ManualPaperOrdersResponse")
    assert first["total"] == 2 and first["truncated"] is True
    second = await read_manual_paper_orders(
        FakeSession({ROUTE: rows}), limit=1, cursor=first["next_cursor"]
    )
    validate(second, "ManualPaperOrdersResponse")
    assert len(second["data"]) == 1
    assert second["data"][0]["order_ref"] != first["data"][0]["order_ref"]
    with pytest.raises(RetroReadError):
        await read_manual_paper_orders(
            FakeSession({ROUTE: rows}),
            venue="alpaca_paper",
            limit=1,
            cursor=first["next_cursor"],
        )


@pytest.mark.asyncio
async def test_a_final_reconciled_order_stays_listed():
    # record_final_reconcile flips the execution row to record_kind=reconcile in place.
    flipped = order(
        101, BUY_COID, record_kind="reconcile", lifecycle_state="final_reconciled"
    )
    response = await read_manual_paper_orders(FakeSession({ROUTE: [flipped]}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] == 1
    (row,) = response["data"]
    assert row["lifecycle_state"] == "final_reconciled"
    assert row["order_ref"] == make_ref("manual_order", BUY_COID)


@pytest.mark.asyncio
async def test_a_key_shared_by_two_rows_withholds_only_that_key():
    flipped = order(
        101, BUY_COID, record_kind="reconcile", lifecycle_state="final_reconciled"
    )
    reinserted = order(103, BUY_COID)
    unrelated = order(
        104,
        "rob73-9999999999999999",
        symbol="SPY",
        account_mode="alpaca_paper",
        instrument_type="equity_us",
    )
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [flipped, reinserted, unrelated]})
    )
    validate(response, "ManualPaperOrdersResponse")
    # the unrelated order survives; the duplicated key is withheld, not guessed
    assert [r["order_ref"] for r in response["data"]] == [
        make_ref("manual_order", "rob73-9999999999999999")
    ]
    assert response["total"] is None
    fields = {(u["field"], u["reason"]) for u in response["unknowns"]}
    assert ("source.alpaca_paper_order_ledger", "incomplete_evidence") in fields


@pytest.mark.asyncio
async def test_a_sell_naming_a_withheld_buy_is_ambiguous_not_unpaired():
    flipped = order(
        101, BUY_COID, record_kind="reconcile", lifecycle_state="final_reconciled"
    )
    reinserted = order(103, BUY_COID)
    sell = order(
        102,
        SELL_COID,
        side="sell",
        at=SELL_AT,
        preview_payload={"source_buy_client_order_id": BUY_COID},
    )
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [flipped, reinserted, sell]})
    )
    validate(response, "ManualPaperOrdersResponse")
    (row,) = response["data"]
    assert row["order_ref"] == make_ref("manual_order", SELL_COID)
    assert row["pair_state"] == "unpaired"
    assert row["pair_reason"] == "ambiguous_manual_link"
    assert row["gross_price_pnl"] is None


@pytest.mark.asyncio
async def test_a_buy_named_by_a_withheld_sell_is_ambiguous_not_paired():
    # A final-reconciled sell names the buy; a re-inserted execution row shares
    # the sell's key, so that key is withheld and the sell proves no pair.
    link = {"source_buy_client_order_id": BUY_COID}
    flipped = order(
        102,
        SELL_COID,
        side="sell",
        at=SELL_AT,
        record_kind="reconcile",
        lifecycle_state="final_reconciled",
        preview_payload=link,
    )
    reinserted = order(103, SELL_COID, side="sell", at=SELL_AT)
    response = await read_manual_paper_orders(
        FakeSession({ROUTE: [order(101, BUY_COID), flipped, reinserted]})
    )
    validate(response, "ManualPaperOrdersResponse")
    (row,) = response["data"]
    assert row["order_ref"] == make_ref("manual_order", BUY_COID)
    assert row["pair_state"] == "unpaired"
    assert row["pair_reason"] == "ambiguous_manual_link"
    assert row["paired_order_ref"] is None
    assert response["total"] is None


@pytest.mark.asyncio
async def test_empty_population_is_a_real_zero():
    response = await read_manual_paper_orders(FakeSession({ROUTE: []}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] == 0
    assert response["data"] == []


@pytest.mark.asyncio
async def test_orb_allowlist_and_explicit_same_session_pair():
    buy_id = "orbp-20261130-QQQ-entry"
    sell_id = "orbp-20261130-QQQ-exit"
    equity = {"account_mode": "alpaca_paper", "symbol": "QQQ"}
    rows = [
        order(101, buy_id, **equity),
        order(
            102,
            sell_id,
            side="sell",
            preview_payload={"source_buy_client_order_id": buy_id},
            **equity,
        ),
        order(103, "orbp-20261130-QQQ-entry-extra", **equity),
        order(104, "orbp-20261131-QQQ-entry", **equity),
        order(105, "orbp-20261129-SPY-entry", **equity),
        order(106, "orbp-20261129-NVDA-entry", **equity),
        order(107, "orbp-20261129-QQQ-exit", side="buy", **equity),
        order(
            108,
            "orbp-20261129-QQQ-entry",
            account_mode="alpaca_paper_crypto",
            symbol="QQQ",
        ),
        order(
            109,
            "orbp-20261129-QQQ-exit",
            side="sell",
            preview_payload={"source_buy_client_order_id": buy_id},
            **equity,
        ),
    ]
    response = await read_manual_paper_orders(FakeSession({ROUTE: rows}))
    validate(response, "ManualPaperOrdersResponse")
    assert response["total"] == 3
    assert row_of(response, sell_id)["paired_order_ref"] == make_ref(
        "manual_order", buy_id
    )
    assert row_of(response, "orbp-20261129-QQQ-exit")["paired_order_ref"] is None
