"""Live settlement stays blocked until authoritative terminal evidence exists."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    Refusal,
)
from app.services.execution_intent_gateway.kis_live_final_fill import (
    NoFinalFill,
    OrderKey,
    ledger_filled_qty,
    read_live_settlement,
    record_final_fill,
)
from app.services.execution_intent_gateway.plan_binding import (
    KisLiveLedgerSettlement,
    intent_unsettled,
    plan_refusal,
)
from tests.services.execution_intent_gateway.support import NOW, intent_snapshot


class Session:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    async def execute(self, statement, params=None):
        # hk 8274: settlement reads only the recorded final-fill fact; ledger
        # status rows are not evidence, so none is ever returned here.
        self.statements.append(str(statement))

        class _Result:
            def all(self_inner):
                return []

        return _Result()


@pytest.mark.asyncio
async def test_live_filled_ledger_alone_cannot_unblock_a_new_plan():
    prior = ChildSnapshot(
        child_id=1,
        idempotency_key="same-key",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=10,
        limit_price_krw=70000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="actual-order",
        result=None,
        created_at=NOW,
    )
    fake_db = Session([_row("same-key", "filled", "actual-order")])
    terminal = await KisLiveLedgerSettlement().terminal(fake_db, ["same-key"])
    current = intent_snapshot(account="kis_live", schema_version=3, plan_version=1)
    assert (
        plan_refusal(
            current,
            action="submit",
            latest_change_seq=1,
            prior_unsettled=intent_unsettled([prior], terminal),
        )
        is Refusal.PRIOR_INTENT_UNSETTLED
    )
    proven_unsent = replace(
        prior, state=ChildState.NOT_SENT, refusal_reason="lower_guard_refused"
    )
    assert not intent_unsettled([proven_unsent], terminal)


def _row(key, status, order_no):
    return {
        "kis_live_order_ledger.idempotency_key": key,
        "kis_live_order_ledger.status": status,
        "kis_live_order_ledger.order_no": order_no,
        "kis_live_order_ledger.symbol": "005930",
        "kis_live_order_ledger.side": "buy",
        "execution_child_requests.broker_order_id": order_no,
        "execution_child_requests.state": "accepted",
        "execution_child_requests.action": "submit",
        "execution_intents.symbol": "005930",
        "execution_intents.side": "buy",
    }


@pytest.mark.asyncio
async def test_live_settlement_does_not_treat_cancel_or_expiry_as_final_fill():
    session = Session(
        [
            _row("a", "filled", "123"),
            _row("b", "cancelled", "456"),
            _row("c", "expired", "789"),
            _row("d", "filled", None),
            _row("e", "pending", "321"),
        ]
    )
    result = await KisLiveLedgerSettlement().terminal(
        session, ["a", "b", "c", "d", "e", "missing"]
    )
    assert result == dict.fromkeys(["a", "b", "c", "d", "e", "missing"], False)
    assert all(
        "kis_live_final_fill_evidence" in statement for statement in session.statements
    )


# --- hk 8353: the ledger total of rule A applies ROB-1379 supersede (hk 8351) --------

FILLED_AT = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)  # 10:00 KST, 2026-12-02
KEY = OrderKey(
    root_key="lps:a",
    order_no="0000777",
    order_day=date(2026, 12, 2),
    symbol="005930",
    side="buy",
    ordered_qty=10,
)


def ledger_row(
    source: str, qty: int, *, order_id: str = "0000777", seq: str = "1"
) -> SimpleNamespace:
    return SimpleNamespace(
        broker="kis",
        account_mode="live",
        instrument_type="equity_kr",
        symbol="005930",
        side="buy",
        currency="KRW",
        broker_order_id=order_id,
        filled_at=FILLED_AT,
        source=source,
        fill_seq=seq,
        filled_qty=Decimal(qty),
    )


class _Scalars:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self.rows)


class LedgerSession:
    """The in-effect ledger rows of the order, the evidence table, and the INSERT."""

    def __init__(self, rows, recorded=()):
        self.rows = rows
        self.recorded = list(recorded)
        self.inserts = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "INSERT INTO review.kis_live_final_fill_evidence" in sql:
            self.inserts.append(params)
            self.recorded.append(
                SimpleNamespace(
                    root_key=params["root_key"],
                    order_no=params["order_no"],
                    order_day=params["order_day"],
                    symbol=params["symbol"],
                    side=params["side"],
                    ordered_qty=params["ordered_qty"],
                    final_filled_qty=params["final"],
                )
            )
            return None
        if "FROM review.kis_live_final_fill_evidence" in sql:

            class _Rows:
                def all(inner):
                    return list(self.recorded)

            return _Rows()
        return _Scalars(self.rows)


async def _inquiry(key):
    row = {
        "odno": "0000777",
        "orgn_odno": "",
        "ord_dt": "20261202",
        "pdno": "005930",
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "10",
        "tot_ccld_qty": "4",
        "rmn_qty": "0",
    }
    return [row], True


@pytest.mark.asyncio
async def test_r4789722445_a_websocket_duplicate_of_a_reconciler_row_is_not_counted():
    # The usual order of events: the websocket tap books the fill first, the
    # reconciler later books its own cumulative row for the same order (another
    # fill_seq). Counted twice the total would be 8, twice the broker's 4.
    session = LedgerSession(
        [ledger_row("websocket", 4, seq="ws"), ledger_row("reconciler", 4, seq="rc")]
    )
    assert await ledger_filled_qty(session, KEY) == 4


@pytest.mark.asyncio
async def test_r4789722445_websocket_fills_no_authoritative_row_covers_still_count():
    # Without an authoritative row the websocket rows are the only evidence: two
    # partial fills of one order add up, and another order's row is not this order's.
    session = LedgerSession(
        [
            ledger_row("websocket", 1, seq="a"),
            ledger_row("websocket", 3, seq="b"),
            ledger_row("reconciler", 9, order_id="0000999", seq="x"),
        ]
    )
    assert await ledger_filled_qty(session, KEY) == 4


@pytest.mark.asyncio
async def test_r4789725829_a_filled_order_with_both_rows_is_recorded_and_settles():
    session = LedgerSession(
        [ledger_row("websocket", 4, seq="ws"), ledger_row("reconciler", 4, seq="rc")]
    )
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    final = await record_final_fill(session, KEY, inquiry=_inquiry, now=now)
    assert final.final_filled_qty == 4
    assert [p["ledger"] for p in session.inserts] == [4]
    # The reader checks the ledger again and still trusts the row.
    settled = await read_live_settlement(session, ["lps:a"])
    assert {root: s.final_filled_qty for root, s in settled.items()} == {"lps:a": 4}


@pytest.mark.asyncio
async def test_r4789725829_a_real_disagreement_is_still_refused():
    # The duplicate is dropped, not the check: a ledger that books 3 of the broker's
    # 4 (reconciler row plus an unrelated websocket row of 0 cover) still disagrees.
    session = LedgerSession([ledger_row("reconciler", 3, seq="rc")])
    with pytest.raises(NoFinalFill) as refused:
        await record_final_fill(
            session,
            KEY,
            inquiry=_inquiry,
            now=datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        )
    assert refused.value.reason == "ledger_disagrees"
    assert session.inserts == []
