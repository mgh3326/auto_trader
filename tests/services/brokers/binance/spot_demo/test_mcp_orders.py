"""hk 8701 — Spot Demo MCP order service, driven through a fake Binance transport."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.services.brokers.binance.spot_demo.execution_client import (
    BinanceSpotDemoExecutionClient,
)
from app.services.brokers.binance.spot_demo.mcp_orders import (
    ABSENCE_MIN_AGE_SECONDS,
    METADATA_SOURCE,
    SpotDemoOrderService,
)
from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import (
    FakeBinance,
    FakeLedger,
    build_service,
    make_row,
)

pytestmark = pytest.mark.unit

ORDER = {
    "symbol": "BTCUSDT",
    "side": "BUY",
    "order_type": "LIMIT",
    "qty": Decimal("0.001"),
    "price": Decimal("50000"),
}


@pytest.fixture
def fake() -> FakeBinance:
    return FakeBinance()


@pytest.fixture
def ledger() -> FakeLedger:
    return FakeLedger()


@pytest.fixture
def clock_box() -> dict[str, datetime]:
    return {"now": datetime(2026, 12, 11, 12, 0, tzinfo=UTC)}


@pytest.fixture
def service(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeBinance,
    ledger: FakeLedger,
    clock_box: dict[str, datetime],
) -> SpotDemoOrderService:
    return build_service(monkeypatch, fake, ledger, clock=lambda: clock_box["now"])


async def _preview(service: SpotDemoOrderService, **over: Any) -> dict[str, Any]:
    return await service.preview(**{**ORDER, **over})


async def _submit_confirmed(
    service: SpotDemoOrderService, **over: Any
) -> dict[str, Any]:
    order = {**ORDER, **over}
    preview = await service.preview(**order)
    assert preview["success"], preview
    return await service.submit(
        **order, approval_hash=preview["approval_hash"], dry_run=False, confirm=True
    )


# ---------------------------------------------------------------- preview
@pytest.mark.asyncio
async def test_preview_validates_and_writes_nothing(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    result = await _preview(service)
    assert result["success"] is True
    assert result["submitted"] is False
    assert result["approval_hash"].startswith("bdm1.")
    assert result["estimated"]["notional_usdt"] == "50.000"
    assert result["balance_check"]["state"] == "sufficient"
    assert ledger.rows == {} and ledger.events == []
    assert fake.post_count() == 0
    # Only read endpoints were touched.
    assert {r.method for r in fake.requests} == {"GET"}


@pytest.mark.asyncio
async def test_preview_never_rounds_qty_up_and_suggests_floor(
    service: SpotDemoOrderService,
) -> None:
    result = await _preview(service, qty=Decimal("0.001234567"))
    assert result["success"] is False
    assert result["error_code"] == "qty_not_step_aligned"
    assert result["suggested_qty"] == "0.00123"


@pytest.mark.asyncio
async def test_preview_min_notional_and_cap_and_tick(
    service: SpotDemoOrderService,
) -> None:
    low = await _preview(service, qty=Decimal("0.00001"))
    assert low["error_code"] == "below_min_notional"
    big = await _preview(service, qty=Decimal("0.5"))
    assert big["error_code"] == "above_notional_cap"
    tick = await _preview(service, price=Decimal("50000.005"))
    assert tick["error_code"] == "price_not_tick_aligned"
    assert tick["suggested_price"] == "50000.00"


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"symbol": "BTCUSD"}, "unsupported_symbol"),
        ({"side": "HOLD"}, "invalid_side"),
        ({"order_type": "STOP_LOSS"}, "invalid_order_type"),
        ({"price": None}, "price_required"),
        ({"qty": Decimal("-1")}, "invalid_number"),
        ({"time_in_force": "XYZ"}, "invalid_time_in_force"),
    ],
)
@pytest.mark.asyncio
async def test_preview_rejects_bad_input(
    service: SpotDemoOrderService, over: dict[str, Any], code: str
) -> None:
    result = await _preview(service, **over)
    assert result["success"] is False
    assert result["error_code"] == code


@pytest.mark.asyncio
async def test_market_order_uses_ticker_reference_and_rejects_price(
    service: SpotDemoOrderService,
) -> None:
    ok = await service.preview(
        symbol="BTCUSDT", side="BUY", order_type="MARKET", qty=Decimal("0.001")
    )
    assert ok["success"] and ok["estimated"]["reference_basis"] == "ticker_price"
    bad = await service.preview(
        symbol="BTCUSDT",
        side="BUY",
        order_type="MARKET",
        qty=Decimal("0.001"),
        price=Decimal("1"),
    )
    assert bad["error_code"] == "price_not_allowed"


# ----------------------------------------------------------------- submit
@pytest.mark.asyncio
async def test_submit_defaults_to_dry_run_sends_nothing(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    result = await service.submit(**ORDER)
    assert result["dry_run"] is True and result["submitted"] is False
    assert ledger.rows == {} and fake.post_count() == 0
    assert not [r for r in fake.requests if r.method in {"POST", "DELETE"}]


@pytest.mark.asyncio
async def test_submit_requires_confirm_and_approval_hash(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    preview = await _preview(service)
    no_confirm = await service.submit(
        **ORDER, approval_hash=preview["approval_hash"], dry_run=False
    )
    assert no_confirm["blocked_reason"] == "confirmation_required"
    no_hash = await service.submit(**ORDER, dry_run=False, confirm=True)
    assert no_hash["error_code"] == "approval_hash_required"
    assert ledger.rows == {} and fake.post_count() == 0


@pytest.mark.asyncio
async def test_approval_hash_is_bound_to_exact_order(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    preview = await _preview(service)
    mismatched = await service.submit(
        **{**ORDER, "qty": Decimal("0.002")},
        approval_hash=preview["approval_hash"],
        dry_run=False,
        confirm=True,
    )
    assert mismatched["error_code"] == "approval_hash_mismatch"
    assert "quantity" in mismatched["diff"]
    garbage = await service.submit(
        **ORDER, approval_hash="nope", dry_run=False, confirm=True
    )
    assert garbage["error_code"] == "invalid_approval_hash"
    assert ledger.rows == {} and fake.post_count() == 0


@pytest.mark.asyncio
async def test_approval_hash_expires(
    service: SpotDemoOrderService,
    fake: FakeBinance,
    clock_box: dict[str, datetime],
) -> None:
    preview = await _preview(service)
    clock_box["now"] += timedelta(seconds=301)
    expired = await service.submit(
        **ORDER, approval_hash=preview["approval_hash"], dry_run=False, confirm=True
    )
    assert expired["error_code"] == "approval_expired"
    assert fake.post_count() == 0


@pytest.mark.asyncio
async def test_claim_is_committed_before_the_post(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    result = await _submit_confirmed(service)
    assert result["success"] is True and result["status"] == "submitted"
    assert result["broker_order_id"] == "777"
    # At the instant of the POST the row was already COMMITTED as validated +
    # sending (so a crash during the POST is still visible as uncertain).
    assert len(fake.at_post) == 1 and fake.at_post[0] is not None
    state, meta = fake.at_post[0]
    assert state == "validated"
    assert meta["send_state"] == "sending"
    assert meta["source"] == METADATA_SOURCE
    # Ledger path: claim → previewed → validated → submitted, in that order.
    lifecycle = [e for e in ledger.events if e not in {"commit", "rollback"}]
    assert lifecycle == ["reserved", "previewed", "validated", "submitted"]
    row = ledger.rows[result["client_order_id"]]
    assert row.lifecycle_state == "submitted" and row.broker_order_id == "777"
    # Fill is NOT booked from the submit response.
    assert "filled_qty" not in row.extra_metadata
    # /order/test ran before the real POST.
    paths = [(r.method, r.url.path) for r in fake.requests]
    assert paths.index(("POST", "/api/v3/order/test")) < paths.index(
        ("POST", "/api/v3/order")
    )


@pytest.mark.asyncio
async def test_timeout_leaves_row_uncertain_and_same_intent_sends_nothing(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    fake.post_mode = "timeout"
    first = await _submit_confirmed(service)
    assert first["status"] == "uncertain" and first["uncertain"] is True
    row = ledger.rows[first["client_order_id"]]
    assert row.lifecycle_state == "validated"
    assert row.extra_metadata["send_state"] == "sending"
    assert fake.post_count() == 1

    fake.post_mode = "ok"  # even a healthy broker must not be asked again
    second = await _submit_confirmed(service)
    assert second["replayed"] is True and second["uncertain"] is True
    assert second["error_code"] == "intent_already_claimed"
    assert fake.post_count() == 1  # nothing was sent the second time


@pytest.mark.parametrize("mode", ["http503", "bad_body"])
@pytest.mark.asyncio
async def test_other_ambiguous_results_stay_uncertain(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger, mode: str
) -> None:
    fake.post_mode = mode
    result = await _submit_confirmed(service)
    assert result["status"] == "uncertain"
    assert ledger.rows[result["client_order_id"]].lifecycle_state == "validated"


@pytest.mark.asyncio
async def test_definite_rejection_closes_row_cancelled(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    fake.post_mode = "reject"
    result = await _submit_confirmed(service)
    assert result["status"] == "rejected" and result["broker_code"] == -2010
    row = ledger.rows[result["client_order_id"]]
    assert row.lifecycle_state == "cancelled"
    assert row.extra_metadata["reject_stage"] == "submit"


@pytest.mark.asyncio
async def test_order_test_failure_never_posts(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    fake.order_test_fails = True
    result = await _submit_confirmed(service)
    assert result["status"] == "rejected_pre_send"
    assert fake.post_count() == 0
    assert ledger.rows[result["client_order_id"]].lifecycle_state == "cancelled"


@pytest.mark.asyncio
async def test_insufficient_balance_refused_before_any_claim(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    fake.balances["USDT"] = ("1", "0")
    result = await _submit_confirmed(service)
    assert result["error_code"] == "balance_not_sufficient"
    assert ledger.rows == {} and fake.post_count() == 0


@pytest.mark.asyncio
async def test_exposure_cap_blocks_second_root_for_same_instrument(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    first = await _submit_confirmed(service)
    assert first["success"] is True
    second = await _submit_confirmed(service, intent_key="again")
    assert second["error_code"] == "exposure_slot_taken"
    assert second["reason"] == "instrument_open_root"
    assert fake.post_count() == 1


# --------------------------------------------------------------- reconcile
@pytest.mark.asyncio
async def test_reconcile_books_filled_only_from_broker_evidence(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    placed = await _submit_confirmed(service)
    cid = placed["client_order_id"]
    # Broker still has it open: nothing to book.
    still_open = await service.reconcile(
        client_order_id=cid, dry_run=False, confirm=True
    )
    assert still_open["results"][0]["reason"] == "order_still_open"
    assert ledger.rows[cid].lifecycle_state == "submitted"

    fake.mark_filled(cid, qty="0.001", price="50000")
    plan = await service.reconcile(client_order_id=cid)  # dry_run default
    assert plan["dry_run"] is True
    assert plan["results"][0]["action"] == "record_filled"
    assert ledger.rows[cid].lifecycle_state == "submitted"  # dry-run wrote nothing

    done = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert done["results"][0]["applied"] is True
    row = ledger.rows[cid]
    assert row.lifecycle_state == "filled"
    assert row.extra_metadata["filled_qty"] == "0.001"
    assert row.extra_metadata["filled_avg_price"] == "50000"
    assert row.extra_metadata["fill_evidence"]["source"] == "order_query+myTrades"
    assert row.extra_metadata["fill_evidence"]["trade_count"] == 1
    assert "fee_usdt" in row.extra_metadata


@pytest.mark.asyncio
async def test_reconcile_requires_confirm_for_writes(
    service: SpotDemoOrderService,
) -> None:
    blocked = await service.reconcile(dry_run=False)
    assert blocked["blocked_reason"] == "confirmation_required"


@pytest.mark.asyncio
async def test_reconcile_refuses_to_book_when_trades_do_not_add_up(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    placed = await _submit_confirmed(service)
    cid = placed["client_order_id"]
    fake.mark_filled(cid, qty="0.001", price="50000")
    fake.trades[0]["qty"] = "0.0004"  # myTrades covers only part of executedQty
    result = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert result["results"][0]["reason"] == "evidence_incomplete"
    assert ledger.rows[cid].lifecycle_state == "submitted"


@pytest.mark.asyncio
async def test_reconcile_resolves_uncertain_send_that_actually_landed(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    fake.post_mode = "timeout"
    uncertain = await _submit_confirmed(service)
    cid = uncertain["client_order_id"]
    # The request had in fact reached the broker.
    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "orderId": 888,
        "clientOrderId": cid,
        "price": "50000",
        "origQty": "0.001",
        "executedQty": "0",
        "cummulativeQuoteQty": "0",
        "status": "NEW",
        "type": "LIMIT",
        "side": "BUY",
    }
    result = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert result["results"][0]["action"] == "record_submitted"
    row = ledger.rows[cid]
    assert row.lifecycle_state == "submitted" and row.broker_order_id == "888"
    assert fake.post_count() == 1


@pytest.mark.asyncio
async def test_reconcile_absence_needs_age_and_no_symbol_trades(
    service: SpotDemoOrderService,
    fake: FakeBinance,
    ledger: FakeLedger,
    clock_box: dict[str, datetime],
) -> None:
    fake.post_mode = "timeout"
    uncertain = await _submit_confirmed(service)
    cid = uncertain["client_order_id"]

    young = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert young["results"][0]["reason"] == "not_found_but_send_too_recent"
    assert ledger.rows[cid].lifecycle_state == "validated"

    clock_box["now"] += timedelta(seconds=ABSENCE_MIN_AGE_SECONDS + 1)
    fake.trades.append({"id": 1, "orderId": 1, "price": "1", "qty": "1"})
    with_trades = await service.reconcile(
        client_order_id=cid, dry_run=False, confirm=True
    )
    assert with_trades["results"][0]["reason"] == "symbol_trades_present_since_send"
    assert ledger.rows[cid].lifecycle_state == "validated"

    fake.trades.clear()
    absent = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert absent["results"][0]["action"] == "record_cancelled"
    assert ledger.rows[cid].lifecycle_state == "cancelled"
    assert fake.post_count() == 1  # still never re-sent


# ------------------------------------------------------------------ cancel
@pytest.mark.asyncio
async def test_cancel_only_targets_ledger_owned_orders(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    unknown = await service.cancel(client_order_id="not-in-ledger-1", confirm=True)
    assert unknown["error_code"] == "not_in_ledger"

    foreign = ledger.seed(
        make_row(
            client_order_id="smoke-row-1",
            lifecycle_state="submitted",
            extra_metadata={"source": "rob-298-smoke"},
        )
    )
    ledger.instruments[1] = type("I", (), {"venue_symbol": "BTCUSDT"})()
    refused = await service.cancel(
        client_order_id=foreign.client_order_id, confirm=True
    )
    assert refused["error_code"] == "not_owned_by_mcp_tool"

    assert not [r for r in fake.requests if r.method == "DELETE"]


@pytest.mark.asyncio
async def test_cancel_owned_order_dry_run_then_confirm(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    placed = await _submit_confirmed(service)
    cid = placed["client_order_id"]

    preview = await service.cancel(client_order_id=cid)
    assert preview["blocked_reason"] == "confirmation_required"
    assert not [r for r in fake.requests if r.method == "DELETE"]

    done = await service.cancel(client_order_id=cid, confirm=True)
    assert done["cancelled"] is True and done["ledger_state"] == "cancelled"
    assert ledger.rows[cid].lifecycle_state == "cancelled"
    deletes = [r for r in fake.requests if r.method == "DELETE"]
    assert len(deletes) == 1 and deletes[0].url.params["origClientOrderId"] == cid


@pytest.mark.asyncio
async def test_cancel_for_filled_order_does_not_touch_ledger(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    placed = await _submit_confirmed(service)
    cid = placed["client_order_id"]
    fake.mark_filled(cid, qty="0.001", price="50000")
    result = await service.cancel(client_order_id=cid, confirm=True)
    assert result["error_code"] == "cancel_rejected_by_broker"
    assert ledger.rows[cid].lifecycle_state == "submitted"


# -------------------------------------------------------------- round trip
@pytest.mark.asyncio
async def test_sell_closes_owned_filled_buy_root_as_child_leg(
    service: SpotDemoOrderService, fake: FakeBinance, ledger: FakeLedger
) -> None:
    buy = await _submit_confirmed(service)
    buy_cid = buy["client_order_id"]
    fake.mark_filled(buy_cid, qty="0.001", price="50000")
    await service.reconcile(client_order_id=buy_cid, dry_run=False, confirm=True)
    assert ledger.rows[buy_cid].lifecycle_state == "filled"

    sell = await _submit_confirmed(
        service, side="SELL", order_type="MARKET", price=None, qty=Decimal("0.001")
    )
    assert sell["success"] is True
    sell_cid = sell["client_order_id"]
    assert ledger.rows[sell_cid].parent_client_order_id == buy_cid

    fake.mark_filled(sell_cid, qty="0.001", price="50100")
    done = await service.reconcile(
        client_order_id=sell_cid, dry_run=False, confirm=True
    )
    assert done["results"][0]["parent"]["closed"] is True
    assert ledger.rows[sell_cid].lifecycle_state == "filled"
    assert ledger.rows[buy_cid].lifecycle_state == "closed"


# ------------------------------------------------------------------- reads
@pytest.mark.asyncio
async def test_get_order_reads_ledger_and_broker(
    service: SpotDemoOrderService, fake: FakeBinance
) -> None:
    placed = await _submit_confirmed(service)
    got = await service.get_order(client_order_id=placed["client_order_id"])
    assert got["broker_state"] == "found"
    assert got["broker_order"]["status"] == "NEW"
    assert got["ledger"]["lifecycle_state"] == "submitted"
    missing = await service.get_order(client_order_id="bdm-nothere")
    assert missing["error_code"] == "not_in_ledger"


@pytest.mark.asyncio
async def test_list_orders_and_balances(
    service: SpotDemoOrderService, fake: FakeBinance
) -> None:
    await _submit_confirmed(service)
    listed = await service.list_orders(include_broker_open_orders=True)
    assert listed["ledger_orders"][0]["owned_by_mcp_tool"] is True
    assert listed["broker_open_orders"][0]["ledger_owned"] is True
    balances = await service.get_balances(assets=["usdt"])
    assert balances["balances"] == [{"asset": "USDT", "free": "100000", "locked": "0"}]


# --------------------------------------------------------------- host rules
@pytest.mark.asyncio
async def test_only_the_demo_host_is_ever_addressed(
    service: SpotDemoOrderService, fake: FakeBinance
) -> None:
    placed = await _submit_confirmed(service)
    await service.get_order(client_order_id=placed["client_order_id"])
    await service.cancel(client_order_id=placed["client_order_id"], confirm=True)
    assert fake.requests
    assert {r.url.host for r in fake.requests} == {"demo-api.binance.com"}


@pytest.mark.asyncio
async def test_gate_off_fails_closed_without_any_request(
    monkeypatch: pytest.MonkeyPatch, ledger: FakeLedger
) -> None:
    from app.services.brokers.binance.spot_demo.mcp_orders import default_client_factory
    from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import (
        FakeBinance as _Fake,
    )

    monkeypatch.delenv("BINANCE_SPOT_DEMO_ENABLED", raising=False)
    monkeypatch.setenv("BINANCE_SPOT_DEMO_API_KEY", "k")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_API_SECRET", "s")
    probe = _Fake()
    svc = build_service(monkeypatch, probe, ledger)
    svc._client_factory = default_client_factory  # the real, env-driven factory
    result = await svc.preview(**ORDER)
    assert result["success"] is False
    assert result["error_code"] == "demo_unavailable"
    assert result["error_class"] == "BinanceSpotDemoDisabled"
    assert probe.requests == []


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.binance.com",
        "https://testnet.binance.vision",
        "https://fapi.binance.com",
        "https://demo-fapi.binance.com",
    ],
)
def test_live_and_other_hosts_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_API_KEY", "k")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_API_SECRET", "s")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_BASE_URL", base_url)
    with pytest.raises(Exception) as err:
        BinanceSpotDemoExecutionClient.from_env()
    assert (
        "Blocked" in type(err.value).__name__ or "Violation" in type(err.value).__name__
    )


@pytest.mark.asyncio
async def test_nonzero_balances_drop_account_level_fields(
    monkeypatch: pytest.MonkeyPatch, fake: FakeBinance
) -> None:
    from tests.services.brokers.binance.spot_demo._mcp_orders_fakes import build_client

    fake.balances = {"USDT": ("5", "1"), "ETH": ("0", "0")}
    client = build_client(monkeypatch, fake)
    try:
        rows = await client.get_nonzero_balances()
    finally:
        await client.aclose()
    assert [(b.asset, b.free, b.locked) for b in rows] == [
        ("USDT", Decimal("5"), Decimal("1"))
    ]


@pytest.mark.parametrize("direct_cancel", [False, True])
@pytest.mark.asyncio
async def test_zero_fill_ioc_keeps_broker_id_after_timeout(
    service: SpotDemoOrderService,
    fake: FakeBinance,
    ledger: FakeLedger,
    direct_cancel: bool,
) -> None:
    client = service._open_client()
    fingerprint = client.credential_fingerprint
    await client.aclose()
    root = "bdm-" + "c" * 24
    instrument_id = await ledger.resolve_or_create_instrument(
        venue="binance",
        product="spot",
        venue_symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
    )
    ledger.seed(
        make_row(
            client_order_id=root,
            instrument_id=instrument_id,
            lifecycle_state="filled",
            broker_order_id="887",
            extra_metadata={
                "source": METADATA_SOURCE,
                "e1_claim": True,
                "credential_fingerprint": fingerprint,
                "base_net_quantity": "0.001",
            },
        )
    )

    cid = "bdm-" + "d" * 24
    ledger.seed(
        make_row(
            client_order_id=cid,
            parent_client_order_id=root,
            instrument_id=instrument_id,
            side="SELL",
            lifecycle_state="validated",
            extra_metadata={
                "source": METADATA_SOURCE,
                "e1_claim": True,
                "credential_fingerprint": fingerprint,
                "send_state": "sending",
            },
        )
    )
    assert ledger.rows[cid].broker_order_id is None
    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "orderId": 888,
        "clientOrderId": cid,
        "side": "SELL",
        "executedQty": "0",
        "status": "NEW" if direct_cancel else "EXPIRED",
    }
    if direct_cancel:
        assert (await service.cancel(client_order_id=cid, confirm=True))["cancelled"]
    else:
        result = await service.reconcile(
            client_order_id=cid, dry_run=False, confirm=True
        )
        assert result["results"][0]["reason"] == "broker_status_expired_without_fill"
    state, metadata = ledger.committed_state(cid)
    assert state == "cancelled" and metadata["cancel_evidence"]["executed_qty"] == "0"
    assert ledger.rows[cid].broker_order_id == "888"
    assert fake.post_count() == 0


@pytest.mark.parametrize(
    "settle_buy",
    [True, False],
    ids=["buy_fee_below_lot", "partial_sell_below_notional"],
)
@pytest.mark.asyncio
async def test_terminal_e1_reconcile_records_proven_dust(
    service: SpotDemoOrderService,
    fake: FakeBinance,
    ledger: FakeLedger,
    settle_buy: bool,
) -> None:
    client = service._open_client()
    fingerprint = client.credential_fingerprint
    await client.aclose()
    instrument_id = await ledger.resolve_or_create_instrument(
        venue="binance",
        product="spot",
        venue_symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
    )
    metadata = {
        "source": METADATA_SOURCE,
        "e1_claim": True,
        "credential_fingerprint": fingerprint,
        "lot_step_size": "0.00001",
    }
    root_id = "bdm-" + "c" * 24
    qty = "0.00001" if settle_buy else "0.002"
    ledger.seed(
        make_row(
            client_order_id=root_id,
            instrument_id=instrument_id,
            qty=Decimal(qty),
            lifecycle_state="submitted" if settle_buy else "filled",
            broker_order_id="888",
            exit_price_ceiling=Decimal("52000"),
            exit_plan_id=19,
            extra_metadata={
                **metadata,
                **({} if settle_buy else {"base_net_quantity": "0.002"}),
            },
        )
    )
    if settle_buy:
        cid = root_id
    else:
        cid = "bdm-" + "d" * 24
        ledger.seed(
            make_row(
                client_order_id=cid,
                instrument_id=instrument_id,
                qty=Decimal(qty),
                parent_client_order_id=root_id,
                side="SELL",
                lifecycle_state="submitted",
                broker_order_id="889",
                extra_metadata=metadata,
            )
        )

    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "clientOrderId": cid,
        "side": "BUY" if settle_buy else "SELL",
        "orderId": 888 if settle_buy else 889,
        "origQty": qty,
    }
    fake.mark_filled(
        cid,
        qty=qty if settle_buy else "0.00198",
        price="52000",
        commission_asset="BTC" if settle_buy else "USDT",
    )
    if not settle_buy:
        fake.orders[cid]["status"] = "EXPIRED"
    evidence = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert evidence["results"][0]["action"] == "record_filled"
    state, root_meta = ledger.committed_state(root_id)
    assert state == "closed"
    if not settle_buy:
        assert Decimal(root_meta["dust_price_ceiling"]) == Decimal("52000")
        assert Decimal(root_meta["dust_exchange_max_price"]) == Decimal("1000000")
        assert root_meta["dust_price_basis"] == "entry_plan_exit_ceiling"
        assert root_meta["dust_exit_plan_id"] == 19
    assert Decimal(root_meta["unsellable_base_dust"]) == Decimal(
        "0.0000099" if settle_buy else "0.00002"
    )


async def _seed_e1_row(service, ledger, **fields):
    client = service._open_client()
    fingerprint = client.credential_fingerprint
    await client.aclose()
    instrument_id = await ledger.resolve_or_create_instrument(
        venue="binance",
        product="spot",
        venue_symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
    )
    metadata = fields.pop("extra_metadata", {})
    return ledger.seed(
        make_row(
            instrument_id=instrument_id,
            client_order_id="bdm-" + "e" * 24,
            extra_metadata={
                "source": METADATA_SOURCE,
                "e1_claim": True,
                "credential_fingerprint": fingerprint,
                **metadata,
            },
            **fields,
        )
    )


@pytest.mark.asyncio
async def test_confirmed_partial_cancel_survives_missing_trades_and_replaced_client_id(
    service,
    fake,
    ledger,
):
    row = await _seed_e1_row(service, ledger, side="SELL", lifecycle_state="validated")
    cid = row.client_order_id
    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "orderId": 888,
        "clientOrderId": cid,
        "side": "SELL",
        "origQty": "0.001",
        "executedQty": "0.0005",
        "cummulativeQuoteQty": "25",
        "status": "PARTIALLY_FILLED",
    }
    answer = await service.cancel(client_order_id=cid, confirm=True)
    assert answer["cancelled"]
    assert ledger.committed[cid].broker_order_id == "888"
    assert ledger.committed[cid].lifecycle_state == "submitted"

    del fake.orders[cid]
    fake.trades.append(
        {
            "id": 42,
            "orderId": 888,
            "symbol": "BTCUSDT",
            "price": "50000",
            "qty": "0.0005",
            "commissionAsset": "USDT",
            "commission": "0.01",
        }
    )
    answer = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert answer["results"][0]["action"] == "record_filled"
    settled = ledger.committed[cid]
    assert settled.lifecycle_state == "filled"
    assert Decimal(settled.extra_metadata["base_net_quantity"]) == Decimal("0.0005")
    assert fake.post_count() == 0


@pytest.mark.parametrize("state", ["planned", "previewed"])
@pytest.mark.asyncio
async def test_aged_e1_pre_send_claim_can_be_recovered_without_a_post(
    service,
    fake,
    ledger,
    clock_box,
    state,
):
    from app.services.brokers.binance.demo.errors import (
        BinanceDemoInvalidStateTransition,
    )

    old = clock_box["now"] - timedelta(seconds=ABSENCE_MIN_AGE_SECONDS + 1)
    row = await _seed_e1_row(
        service,
        ledger,
        side="SELL",
        lifecycle_state=state,
        planned_at=old,
        updated_at=old,
        extra_metadata={"send_state": "claimed"},
    )
    cid = row.client_order_id
    preview = await service.reconcile(client_order_id=cid)
    assert preview["results"][0]["action"] == "record_cancelled"
    assert ledger.committed[cid].lifecycle_state == state

    await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert ledger.committed[cid].lifecycle_state == "cancelled"
    assert ledger.committed[cid].extra_metadata["send_state"] == "rejected_pre_send"
    advance = ledger.record_previewed if state == "planned" else ledger.record_validated
    with pytest.raises(BinanceDemoInvalidStateTransition):
        await advance(client_order_id=cid, now=clock_box["now"])
    assert fake.post_count() == 0


@pytest.mark.parametrize("targeted", [True, False], ids=["targeted", "bulk"])
@pytest.mark.asyncio
async def test_e1_dust_settlement_retries_after_filter_read_recovers(
    service,
    fake,
    ledger,
    monkeypatch,
    targeted,
):
    row = await _seed_e1_row(
        service,
        ledger,
        lifecycle_state="submitted",
        broker_order_id="888",
        qty=Decimal("0.00001"),
    )
    cid = row.client_order_id
    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "orderId": 888,
        "clientOrderId": cid,
        "side": "BUY",
        "origQty": "0.00001",
    }
    fake.mark_filled(cid, qty="0.00001", price="50000")
    rules = service._rules

    async def unavailable(*_):
        raise RuntimeError("exchangeInfo temporarily unavailable")

    monkeypatch.setattr(service, "_rules", unavailable)
    first = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert first["results"][0]["action"] == "record_filled"
    assert ledger.committed[cid].lifecycle_state == "filled"
    trade_snapshot = ledger.committed[cid].extra_metadata["fill_evidence"]

    monkeypatch.setattr(service, "_rules", rules)
    await service.reconcile(
        client_order_id=cid if targeted else None, dry_run=False, confirm=True
    )
    root = ledger.committed[cid]
    assert root.lifecycle_state == "closed"
    assert root.extra_metadata["fill_evidence"] == trade_snapshot
    assert Decimal(root.extra_metadata["unsellable_base_dust"]) == Decimal("0.0000099")


@pytest.mark.asyncio
async def test_recovering_a_claim_paused_in_order_test_refuses_the_resumed_send(
    service,
    fake,
    ledger,
    clock_box,
    monkeypatch,
):
    import asyncio
    from uuid import uuid4

    from app.core.binance_demo_lifecycle import (
        E1Operation,
        OperationState,
    )

    root = await _seed_e1_row(
        service,
        ledger,
        lifecycle_state="filled",
        broker_order_id="1",
        extra_metadata={"base_net_quantity": "0.001"},
    )
    operation = E1Operation(
        uuid4(),
        1,
        "lps:" + "a" * 32,
        root.extra_metadata["credential_fingerprint"],
        root.client_order_id,
    )
    order = dict(ORDER, side="SELL", time_in_force="IOC")
    approval = await service.preview(**order)
    paused, resume = asyncio.Event(), asyncio.Event()

    async def wait_in_order_test(*_, **__):
        paused.set()
        await resume.wait()

    async def authorize(_):
        return None

    monkeypatch.setattr(
        BinanceSpotDemoExecutionClient, "order_test", wait_in_order_test
    )
    send = asyncio.create_task(
        service.submit_e1(
            operation,
            **order,
            approval_hash=approval["approval_hash"],
            confirm=True,
            authorize=authorize,
            pre_send_guard=authorize,
        )
    )
    try:
        await asyncio.wait_for(paused.wait(), timeout=3)
        cid = operation.client_order_id
        assert ledger.committed[cid].lifecycle_state == "previewed"
        clock_box["now"] += timedelta(seconds=ABSENCE_MIN_AGE_SECONDS + 1)
        recovered = await service.reconcile(
            client_order_id=cid, dry_run=False, confirm=True
        )
        assert recovered["results"][0]["reason"] == "aged_pre_send_claim"
        resume.set()
        receipt = await send
        assert receipt.state is OperationState.NOT_SENT
        assert ledger.committed[cid].lifecycle_state == "cancelled"
        assert fake.post_count() == 0
    finally:
        resume.set()
        await asyncio.gather(send, return_exceptions=True)


@pytest.mark.parametrize(
    "exchange_info_unavailable", [False, True], ids=["available", "retry"]
)
@pytest.mark.asyncio
async def test_notional_dust_uses_highest_legal_price_tick(
    service,
    fake,
    ledger,
    monkeypatch,
    exchange_info_unavailable,
):
    from dataclasses import replace

    row = await _seed_e1_row(
        service,
        ledger,
        lifecycle_state="submitted",
        broker_order_id="888",
        qty=Decimal("0.20"),
        exit_price_ceiling=Decimal("45.46"),
        exit_plan_id=19,
    )
    cid = row.client_order_id
    fake.orders[cid] = {
        "symbol": "BTCUSDT",
        "orderId": 888,
        "clientOrderId": cid,
        "side": "BUY",
        "origQty": "0.20",
    }
    fake.mark_filled(cid, qty="0.11", price="45.4", commission_asset="USDT")
    fake.orders[cid]["status"] = "EXPIRED"
    original_rules = service._rules
    available = not exchange_info_unavailable

    async def rules(*args):
        if not available:
            raise RuntimeError("exchangeInfo unavailable")
        return replace(
            await original_rules(*args),
            min_price=Decimal("0.10"),
            tick_size=Decimal("0.10"),
        )

    monkeypatch.setattr(service, "_rules", rules)
    settled = await service.reconcile(client_order_id=cid, dry_run=False, confirm=True)
    assert settled["results"][0]["action"] == "record_filled"
    if exchange_info_unavailable:
        assert ledger.committed[cid].lifecycle_state == "filled"
        assert "unsellable_base_dust" not in ledger.committed[cid].extra_metadata
        assert ledger.committed[cid].extra_metadata["dust_retry_at"] is not None
        available = True
        await service.reconcile(dry_run=False, confirm=True)
    closed = ledger.committed[cid]
    assert closed.lifecycle_state == "closed"
    assert Decimal(closed.extra_metadata["dust_price_ceiling"]) == Decimal("45.40")
    assert Decimal(closed.extra_metadata["dust_price_tick"]) == Decimal("0.10")
    assert Decimal(closed.extra_metadata["unsellable_base_dust"]) == Decimal("0.11")
