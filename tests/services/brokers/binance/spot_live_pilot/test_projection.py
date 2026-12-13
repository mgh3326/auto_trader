"""Projection uses only proven pilot fills and conservative reservations."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.services.brokers.binance.spot_live_pilot.projection import (
    ProjectionError,
    project,
)

NOW = datetime(2027, 1, 2, 0, 0, 1, tzinfo=UTC)
WHEN = 1798848000000  # 2027-01-02 00:00:00 UTC


def claim(event_id, key, *, side="BUY", symbol="BTCUSDT", price="100", quantity="1"):
    return {
        "id": event_id,
        "event_key": key,
        "kind": "claim",
        "recorded_at": NOW - timedelta(seconds=2),
        "symbol": symbol,
        "side": side,
        "limit_price": D(price),
        "quantity": D(quantity),
        "details": {},
    }


def dispatch(event_id, key):
    return {
        "id": event_id,
        "event_key": key,
        "kind": "dispatch",
        "recorded_at": NOW - timedelta(seconds=1),
        "details": {},
    }


def fill(
    event_id,
    key,
    *,
    side="BUY",
    symbol="BTCUSDT",
    qty="1",
    quote="100",
    fee="0",
    asset="USDT",
    trade="1",
    when=WHEN,
):
    return {
        "id": event_id,
        "event_key": key,
        "kind": "fill",
        "symbol": symbol,
        "trade_id": trade,
        "details": {
            "trade_id": trade,
            "order_id": 10,
            "side": side,
            "quantity": qty,
            "price": "100",
            "quote_quantity": quote,
            "commission": fee,
            "commission_asset": asset,
            "time_ms": when,
        },
    }


def observation(
    event_id, key, *, symbol="BTCUSDT", qty="1", quote="100", status="FILLED"
):
    return {
        "id": event_id,
        "event_key": key,
        "kind": "observation",
        "symbol": symbol,
        "details": {
            "status": status,
            "executed_quantity": qty,
            "quote_quantity": quote,
            "order_id": 10,
            "order_time_ms": WHEN,
        },
    }


def test_proven_buy_subtracts_base_commission():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        fill(3, "b", fee="0.001", asset="BTC"),
        observation(4, "b"),
    ]
    result = project(events, now=NOW)
    assert result.held_base["BTCUSDT"] == D("0.999")
    assert result.held_cost_usdt == D("100")
    assert result.realized_pnl_today_usdt == 0
    assert result.realized_pnl_lifetime_usdt == D("-0.1")


def test_buy_usdt_commission_counts_at_fill_without_waiting_for_exit():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        fill(3, "b", fee="1"),
        observation(4, "b"),
    ]
    result = project(events, now=NOW)
    assert result.held_cost_usdt == D("101")
    assert result.realized_pnl_lifetime_usdt == D("-1")


def test_sell_realizes_fifo_cost_with_commissions():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        fill(3, "b", fee="1"),
        observation(4, "b"),
        claim(5, "s", side="SELL", price="90"),
        dispatch(6, "s"),
        fill(7, "s", side="SELL", quote="90", fee="1", trade="2", when=WHEN + 1000),
        observation(8, "s", quote="90"),
    ]
    result = project(events, now=NOW)
    assert result.held_base["BTCUSDT"] == 0
    assert result.held_cost_usdt == 0
    assert result.realized_pnl_today_usdt == D("-12")
    assert result.realized_pnl_lifetime_usdt == D("-12")


def test_lifetime_fees_and_partial_exits_consume_two_fifo_lots_once():
    def trade(event_id, key, *, price, **kwargs):
        row = fill(event_id, key, **kwargs)
        row["details"]["price"] = price
        return row

    events = [
        claim(1, "b1", price="50", quantity="2"),
        dispatch(2, "b1"),
        trade(3, "b1", price="50", qty="2", quote="100", fee="1"),
        observation(4, "b1", qty="2"),
        claim(5, "b2"),
        dispatch(6, "b2"),
        trade(7, "b2", price="100", fee="0.1", asset="BTC", trade="2", when=WHEN + 1),
        observation(8, "b2"),
        claim(9, "s1", side="SELL", price="60", quantity="1.5"),
        dispatch(10, "s1"),
        trade(
            11,
            "s1",
            side="SELL",
            price="60",
            qty="1.5",
            quote="90",
            trade="3",
            when=WHEN + 2,
        ),
        observation(12, "s1", qty="1.5", quote="90"),
        claim(13, "s2", side="SELL", price="80"),
        dispatch(14, "s2"),
        trade(
            15,
            "s2",
            side="SELL",
            price="80",
            quote="80",
            fee="1",
            trade="4",
            when=WHEN + 3,
        ),
        observation(16, "s2", quote="80"),
    ]
    partial = project(events, now=NOW)
    assert partial.held_base["BTCUSDT"] == D("0.4")
    assert partial.realized_pnl_lifetime_usdt == D("8")

    events += [
        claim(17, "s3", side="SELL", price="90", quantity="0.39"),
        dispatch(18, "s3"),
        trade(
            19,
            "s3",
            side="SELL",
            price="90",
            qty="0.39",
            quote="35.1",
            fee="0.01",
            asset="BTC",
            trade="5",
            when=WHEN + 4,
        ),
        observation(20, "s3", qty="0.39", quote="35.1"),
    ]
    complete = project(events, now=NOW)
    assert complete.held_base["BTCUSDT"] == 0
    assert complete.realized_pnl_lifetime_usdt == D("3.10")


def test_open_sell_reserves_only_unfilled_pilot_quantity_and_loss_is_unknown():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        fill(3, "b"),
        observation(4, "b"),
        claim(5, "s", side="SELL", price="100"),
        dispatch(6, "s"),
        observation(7, "s", qty="0", quote="0", status="NEW"),
    ]
    result = project(events, now=NOW)
    assert result.held_base["BTCUSDT"] == D("1")
    assert result.open_sell_base["BTCUSDT"] == D("1")
    assert result.realized_pnl_today_usdt is None
    assert result.realized_pnl_lifetime_usdt is None


def test_unresolved_claim_blocks_its_symbol_and_keeps_reservation():
    result = project([claim(1, "b"), dispatch(2, "b")], now=NOW)
    assert result.uncertain_symbols == {"BTCUSDT"}
    assert result.open_buy_cost_usdt == D("100")
    assert result.held_cost_usdt is None
    assert result.realized_pnl_lifetime_usdt is None


def test_pre_dispatch_claim_is_not_an_unknown_shared_realized_loss():
    result = project([claim(1, "b")], now=NOW)
    assert result.realized_pnl_lifetime_usdt == 0


def test_dispatch_and_exchange_order_day_count_across_kst_midnight():
    midnight = datetime(2027, 1, 1, 15, 0, tzinfo=UTC)
    prior = claim(1, "b") | {"recorded_at": midnight - timedelta(seconds=2)}
    sent = dispatch(2, "b") | {"recorded_at": midnight - timedelta(seconds=1)}
    observed = observation(3, "b", qty="0", quote="0", status="CANCELED")
    observed["details"]["order_time_ms"] = int(
        (midnight + timedelta(seconds=1)).timestamp() * 1000
    )
    result = project([prior, sent, observed], now=midnight + timedelta(seconds=2))
    assert result.orders_today == 1


def test_unresolved_prior_day_dispatch_reserves_slot_and_old_reconcile_does_not():
    midnight = datetime(2027, 1, 1, 15, 0, tzinfo=UTC)
    prior = claim(1, "b") | {"recorded_at": midnight - timedelta(seconds=2)}
    sent = dispatch(2, "b") | {"recorded_at": midnight - timedelta(seconds=1)}
    now = midnight + timedelta(seconds=2)
    assert project([prior, sent], now=now).orders_today == 1
    observed = observation(3, "b", qty="0", quote="0", status="CANCELED")
    observed["details"]["order_time_ms"] = int(
        (midnight - timedelta(seconds=1)).timestamp() * 1000
    )
    assert project([prior, sent, observed], now=now).orders_today == 0


def test_third_asset_fee_is_not_given_a_fabricated_value():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        fill(3, "b", fee="0.01", asset="BNB"),
        observation(4, "b"),
    ]
    result = project(events, now=NOW)
    assert result.held_base["BTCUSDT"] == D("1")
    assert result.held_cost_usdt is None
    assert result.realized_pnl_today_usdt is None
    assert result.realized_pnl_lifetime_usdt is None


def test_same_millisecond_cross_asset_fee_reduces_pilot_bnb():
    events = [
        claim(1, "bnb", symbol="BNBUSDT"),
        dispatch(2, "bnb"),
        fill(3, "bnb", symbol="BNBUSDT", asset="USDT"),
        observation(4, "bnb", symbol="BNBUSDT"),
        claim(5, "btc"),
        dispatch(6, "btc"),
        fill(7, "btc", fee="0.1", asset="BNB", trade="2"),
        observation(8, "btc"),
    ]
    result = project(events, now=NOW)
    assert result.held_base["BNBUSDT"] == D("0.9")
    assert result.held_cost_usdt is None


def test_missing_or_conflicting_fill_evidence_is_not_zero():
    events = [claim(1, "b"), dispatch(2, "b"), observation(3, "b")]
    with pytest.raises(ProjectionError, match="observation_fill_mismatch"):
        project(events, now=NOW)


def test_observation_without_dispatch_cannot_authorize_a_position():
    with pytest.raises(ProjectionError, match="observation_without_dispatch"):
        project(
            [claim(1, "b"), observation(2, "b", qty="0", quote="0", status="NEW")],
            now=NOW,
        )


def test_observation_must_match_ack_bound_order_id():
    outcome = {
        "id": 3,
        "event_key": "b",
        "kind": "outcome",
        "details": {"status": "accepted", "order_id": 11},
    }
    with pytest.raises(ProjectionError, match="observation_order_invalid"):
        project(
            [
                claim(1, "b"),
                dispatch(2, "b"),
                outcome,
                observation(4, "b", qty="0", quote="0", status="NEW"),
            ],
            now=NOW,
        )


def test_legacy_accepted_outcome_without_bound_id_still_projects_proven_fill():
    outcome = {
        "id": 3,
        "event_key": "b",
        "kind": "outcome",
        "details": {"status": "accepted"},
    }
    result = project(
        [claim(1, "b"), dispatch(2, "b"), outcome, fill(4, "b"), observation(5, "b")],
        now=NOW,
    )
    assert result.held_base["BTCUSDT"] == D("1")


@pytest.mark.parametrize("order_id", [None, True, -1])
def test_invalid_ack_bound_order_id_is_unknown(order_id):
    outcome = {
        "id": 3,
        "event_key": "b",
        "kind": "outcome",
        "details": {"status": "accepted", "order_id": order_id},
    }
    with pytest.raises(ProjectionError, match="outcome_order_invalid"):
        project([claim(1, "b"), dispatch(2, "b"), outcome], now=NOW)


def test_unknown_outcome_status_is_not_treated_as_evidence():
    outcome = {
        "id": 3,
        "event_key": "b",
        "kind": "outcome",
        "details": {"status": "invalid"},
    }
    with pytest.raises(ProjectionError, match="outcome_status_unknown"):
        project([claim(1, "b"), dispatch(2, "b"), outcome], now=NOW)


@pytest.mark.parametrize("status", ["accepted", "uncertain"])
def test_sent_outcome_without_dispatch_cannot_be_zero_loss(status):
    outcome = {
        "id": 2,
        "event_key": "b",
        "kind": "outcome",
        "details": {"status": status},
    }
    with pytest.raises(ProjectionError, match="outcome_without_dispatch"):
        project([claim(1, "b"), outcome], now=NOW)


def test_terminal_evidence_cannot_regress_to_open():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        observation(3, "b", qty="0", quote="0", status="CANCELED"),
        observation(4, "b", qty="0", quote="0", status="NEW"),
    ]
    with pytest.raises(ProjectionError, match="order_observation_regressed"):
        project(events, now=NOW)


def test_pre_wire_cancel_proof_releases_cancel_reservation():
    events = [
        claim(1, "b"),
        dispatch(2, "b"),
        observation(3, "b", qty="0", quote="0", status="NEW"),
        {
            "id": 4,
            "event_key": "c",
            "kind": "cancel_claim",
            "details": {"order_key": "b"},
        },
        {"id": 5, "event_key": "c", "kind": "cancel_dispatch", "details": {}},
        {
            "id": 6,
            "event_key": "c",
            "kind": "cancel_outcome",
            "details": {"status": "not_sent", "proof": "client_pre_wire"},
        },
    ]
    assert project(events, now=NOW).uncertain_symbols == frozenset()
    events[-1]["details"].pop("proof")
    with pytest.raises(ProjectionError, match="cancel_not_sent_conflict"):
        project(events, now=NOW)


def test_preexisting_account_holdings_do_not_create_pilot_inventory():
    with pytest.raises(ProjectionError, match="pilot_inventory_conflict"):
        project(
            [
                claim(1, "s", side="SELL"),
                dispatch(2, "s"),
                fill(3, "s", side="SELL"),
                observation(4, "s"),
            ],
            now=NOW,
        )


@pytest.mark.asyncio
async def test_shared_p7_ledger_reads_lifetime_realized_from_proven_events():
    from app.services.pilot_safety.journal_pnl import p7_ledger

    now = datetime.now(UTC)
    old = now - timedelta(seconds=10)
    when = int(old.timestamp() * 1000)
    events = [
        claim(1, "b") | {"recorded_at": old},
        dispatch(2, "b") | {"recorded_at": old},
        fill(3, "b", fee="1", when=when),
        observation(4, "b"),
        claim(5, "s", side="SELL", price="90") | {"recorded_at": old},
        dispatch(6, "s") | {"recorded_at": old},
        fill(7, "s", side="SELL", quote="90", fee="1", trade="2", when=when + 1),
        observation(8, "s", quote="90"),
    ]
    for event in events:
        event["fingerprint"] = "a" * 64
        if event["kind"] == "observation":
            event["details"]["order_time_ms"] = when

    class Result:
        def mappings(self):
            return self

        def all(self):
            return events

    class Session:
        async def execute(self, _statement, _params):
            return Result()

    ledger = await p7_ledger(Session())
    assert ledger.realized == D("-12") and ledger.currency == "USDT"
