"""Order records read from each journal and ledger (pure, hk 8468)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services.candidate_outcomes import records
from tests.services.candidate_outcomes import _fixtures as fx

AT = datetime(2026, 12, 3, 0, 10, tzinfo=UTC)


def ledger_fill(source, qty, price, *, broker="kis", mode="mock", basis=None, **kw):
    base = {
        "broker": broker,
        "account_mode": mode,
        "instrument_type": "equity_kr",
        "symbol": "123456",
        "side": "buy",
        "broker_order_id": "0000012345",
        "currency": "KRW",
        "filled_at": AT,
        "filled_at_basis": basis,
        "filled_qty": Decimal(qty),
        "filled_price": Decimal(price),
        "fee_basis": "not_provided",
        "fee_amount": Decimal(0),
        "fee_currency": "KRW",
        "tax_amount": None,
        "source": source,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_two_websocket_notices_of_one_kis_order_are_never_added():
    found = records.execution_evidence(
        [ledger_fill("websocket", 5, 100), ledger_fill("websocket", 5, 100)]
    )
    assert found.quantity == Decimal(5)
    assert found.fee is None


def test_the_reconciler_cumulative_row_wins_over_websocket_notices():
    found = records.execution_evidence(
        [ledger_fill("websocket", 4, 100), ledger_fill("reconciler", 10, 101)]
    )
    assert (found.quantity, found.price) == (Decimal(10), Decimal(101))


def test_an_order_number_is_matched_without_leading_zeros_and_per_kst_day():
    key = records.order_key(
        broker="kis",
        account_mode="mock",
        symbol="123456",
        side="buy",
        currency="KRW",
        order_no="12345",
        sent_at=AT,
    )
    assert key == records.row_key(ledger_fill("websocket", 1, 100))
    other_day = ledger_fill(
        "websocket", 1, 100, filled_at=datetime(2026, 12, 4, 0, 10, tzinfo=UTC)
    )
    assert key != records.row_key(other_day)


def mock_row(status="accepted", filled=None, opened_at=None, **meta):
    base = {"plan_id": "812", "recorded_at": fx.SENT.isoformat(), **meta}
    if filled is not None:
        base["filled_qty"] = filled
    return {
        "id": 71,
        "strategy_id": "level_plan.synthetic-rule",
        "venue": "kis_mock",
        "symbol": "123456",
        "side": "buy",
        "qty": Decimal(10),
        "status": status,
        "opened_at": opened_at,
        "entry_price": Decimal(10000) if filled not in (None, "0") else None,
        "meta": base,
    }


def proven(quantity, price="10050", **changes):
    return records.execution_evidence([fx.execution(quantity, price, **changes)])


def test_a_ledger_ahead_of_the_journal_replaces_it_and_is_never_added_to_it():
    row = mock_row("partially_filled", filled="4", opened_at=fx.FILLED)
    found = records.mock_record(row, proven(10))
    assert (found.filled_qty, found.price) == (Decimal(10), Decimal(10050))
    assert found.terminal and found.fill_at == fx.FILLED
    behind = records.mock_record(row, proven(2))
    assert (behind.filled_qty, behind.price) == (Decimal(4), Decimal(10000))


def test_a_ledger_beyond_the_order_leaves_the_quantity_unproven():
    found = records.mock_record(mock_row(), proven(11))
    assert (found.filled_qty, found.price, found.fill_at) == (None, None, None)


def test_the_first_observation_is_the_fill_time_not_the_last_one():
    later = fx.FILLED + timedelta(minutes=15)
    row = mock_row(
        "filled", filled="10", opened_at=fx.FILLED, fill_observed_at=later.isoformat()
    )
    found = records.mock_record(row, None)
    assert (found.fill_at, found.fill_time_basis) == (fx.FILLED, "observed_at")
    unseen = records.mock_record(
        mock_row("filled", filled="10", fill_observed_at=later.isoformat()), None
    )
    assert unseen.fill_at is None


def test_a_venue_rejection_through_the_gateway_is_not_a_local_refusal():
    def refusal(reason):
        child = {"state": "not_sent", "refusal_reason": reason}
        return fx.e1(child).refusal

    assert refusal("broker_rejected") == "rejected_by_venue"
    assert refusal("session_closed") == "refused_before_send"


def test_an_expired_kis_live_order_is_closed():
    live = {"account": "kis_live"}
    expired = {"status": "expired", "filled_qty": Decimal(0)}
    unfilled = fx.e1(live, expired)
    assert unfilled.terminal and unfilled.filled_qty == 0
    partial = fx.e1(live, {"status": "expired", "filled_qty": Decimal(4)})
    assert partial.terminal and partial.filled_qty == 4


def upbit(*events):
    claim = {
        "key": "k",
        "kind": "claim",
        "level_plan_id": 812,
        "side": "buy",
        "quantity": "0.5",
        "at": fx.SENT.isoformat(),
    }
    rows = [claim] + [{"key": "k", "at": fx.SENT.isoformat(), **e} for e in events]
    (found,) = records.upbit_pilot_records(list(enumerate(rows, start=1)))
    return found


def test_an_upbit_venue_rejection_is_a_refusal():
    found = upbit(
        {"kind": "send_entered"},
        {
            "kind": "terminal",
            "state": "rejected",
            "quantity": "0",
            "reason": "insufficient_funds_bid",
        },
    )
    assert (found.sent, found.refused, found.refusal) == (
        False,
        True,
        "rejected_by_venue",
    )
    assert found.reason == "insufficient_funds_bid"


def test_an_accepted_upbit_order_is_working_not_unresolved():
    found = upbit({"kind": "send_entered"}, {"kind": "submitted"})
    assert (found.state, found.sent, found.unresolved, found.terminal) == (
        "submitted",
        True,
        False,
        False,
    )
    assert upbit({"kind": "send_entered"}, {"kind": "uncertain"}).unresolved
