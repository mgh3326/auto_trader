"""Live settlement requires evidence that the complete order filled."""

import pytest

from app.services.execution_intent_gateway.plan_binding import KisLiveLedgerSettlement


class Session:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    async def execute(self, statement):
        self.statements.append(str(statement))
        return [
            tuple(row[str(column)] for column in statement.selected_columns)
            for row in self.rows
        ]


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
    assert result == {"a": True, "b": False, "c": False, "d": False, "e": False}
    assert "account_mode" in session.statements[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"kis_live_order_ledger.order_no": "unrelated-order"},
        {"kis_live_order_ledger.symbol": "000660"},
        {"kis_live_order_ledger.side": "sell"},
        {"execution_child_requests.state": "uncertain"},
    ],
)
async def test_live_settlement_rejects_ledger_rows_for_another_child_order(change):
    session = Session([_row("same-key", "filled", "actual-order") | change])
    result = await KisLiveLedgerSettlement().terminal(session, ["same-key"])
    assert result.get("same-key") is not True
