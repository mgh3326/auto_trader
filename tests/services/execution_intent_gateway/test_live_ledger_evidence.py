"""Live settlement stays blocked until authoritative terminal evidence exists."""

from dataclasses import replace

import pytest

from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    Refusal,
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
