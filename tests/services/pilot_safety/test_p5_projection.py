from decimal import Decimal

import pytest

from app.services.pilot_safety.journal_pnl import p5_ledger


class Rows(list):
    def all(self):
        return self

    async def execute(self, statement, params=None):
        return self


def fill(key, side, funds, kind="terminal", state="done"):
    return [
        (key, "claim", {"market": "KRW-BTC", "side": side, "basis": "100"}),
        (
            key,
            kind,
            {
                "executed_quantity": "1",
                "executed_funds": funds,
                "paid_fee": "0",
                "state": state,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_closed_basis_is_removed_before_a_new_buy():
    ledger = await p5_ledger(
        Rows(
            fill("buy", "bid", "100")
            + fill("sell", "ask", "100")
            + fill("rebuy", "bid", "150")
        )
    )
    assert ledger.open_lots[0].entry_price == Decimal(150)


@pytest.mark.asyncio
async def test_partial_query_counts_once_and_unresolved_exposure_is_unknown():
    events = fill("buy", "bid", "100", "query", "wait")
    ledger = await p5_ledger(Rows(events + [events[-1]]))
    assert ledger.open_lots[0].quantity == Decimal(1)
    assert ledger.realized is None


@pytest.mark.asyncio
@pytest.mark.parametrize("net_cost", ["-5", None])
async def test_p4_includes_net_income_and_requires_complete_coverage(net_cost):
    from datetime import UTC, datetime

    from app.services.pilot_safety.journal_pnl import p4_ledger

    start = "2026-11-30T00:00:00+00:00"
    ledger = await p4_ledger(
        Rows(
            [
                (
                    "claim:entry",
                    {"key": "entry", "time": start, "symbol": "BTCUSDT", "side": "BUY"},
                ),
                ("outcome:entry", {"qty": "1", "avg_price": "100"}),
                (
                    "income:latest",
                    {
                        "since": start,
                        "through": max(
                            datetime.now(UTC), datetime.fromisoformat(start)
                        ).isoformat(),
                        "net_cost": net_cost,
                    },
                ),
            ]
        ),
        fingerprint="a" * 64,
    )
    assert ledger.realized == (Decimal(net_cost) if net_cost else None)
