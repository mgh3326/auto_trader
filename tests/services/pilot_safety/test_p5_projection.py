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
        (
            key,
            "claim",
            {
                "market": "KRW-BTC",
                "side": side,
                "basis": "100",
                "inventory_total_before": "1",
            },
        ),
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


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot", ["p2", "p6"])
@pytest.mark.parametrize("terminal", [None, "cancelled", "rejected"])
async def test_equity_claim_without_terminal_evidence_is_unknown(pilot, terminal):
    from app.services.pilot_safety.journal_pnl import p2_ledger, p6_ledger

    rows = Rows([("buy", "claim", None, {"side": "buy"})])
    if terminal is not None:
        rows.append(("buy", terminal, None, {}))
    reader = p2_ledger if pilot == "p2" else p6_ledger
    ledger = await reader(rows)
    assert ledger.realized == (None if terminal is None else Decimal(0))


@pytest.mark.asyncio
async def test_p4_replays_opening_lot_and_ignores_later_zero_execution():
    from datetime import UTC, datetime

    from app.services.pilot_safety.journal_pnl import p4_ledger

    ledger = await p4_ledger(
        Rows(
            [
                (
                    "claim:entry",
                    {
                        "key": "entry",
                        "time": "2026-11-29T23:00:00+00:00",
                        "symbol": "BTCUSDT",
                        "side": "BUY",
                    },
                ),
                ("outcome:entry", {"qty": "1", "avg_price": "100"}),
                (
                    "income:latest",
                    {
                        "since": "2026-11-30T00:00:00+00:00",
                        "through": datetime.now(UTC).isoformat(),
                        "net_cost": "-1",
                    },
                ),
                (
                    "claim:empty",
                    {
                        "key": "empty",
                        "time": datetime.now(UTC).isoformat(),
                        "symbol": "ETHUSDT",
                        "side": "BUY",
                    },
                ),
                ("outcome:empty", {"qty": "0"}),
            ]
        ),
        fingerprint="a" * 64,
    )
    assert ledger.realized == Decimal(-1)
    assert ledger.open_lots[0].entry_price == Decimal(100)


@pytest.mark.asyncio
async def test_legacy_sale_without_open_pilot_lot_uses_verified_basis():
    rows = fill("sale", "ask", "110")
    rows[0][2].pop("inventory_total_before")
    ledger = await p5_ledger(Rows(rows))
    assert ledger.realized == Decimal(10)
    assert ledger.open_lots == ()


@pytest.mark.asyncio
async def test_flat_p4_prior_day_coverage_is_accepted(monkeypatch):
    from datetime import UTC, datetime

    from app.services.pilot_safety import journal_pnl

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(journal_pnl, "datetime", Clock)

    ledger = await journal_pnl.p4_ledger(
        Rows(
            [
                (
                    "income:latest",
                    {
                        "since": "2026-11-30T00:00:00+00:00",
                        "through": "2026-11-30T23:59:59+00:00",
                        "net_cost": "-1",
                    },
                ),
            ]
        ),
        fingerprint="a" * 64,
    )
    assert ledger.open_lots == ()
    assert ledger.realized == Decimal(-1)


@pytest.mark.asyncio
async def test_incomplete_p4_cost_refresh_keeps_covering_snapshot():
    from datetime import UTC, datetime, timedelta

    from app.services.pilot_safety.journal_pnl import p4_ledger

    now = datetime.now(UTC)
    start = "2026-11-30T00:00:00+00:00"
    ledger = await p4_ledger(
        Rows(
            [
                (
                    "income:previous",
                    {
                        "since": start,
                        "through": (now - timedelta(seconds=1)).isoformat(),
                        "net_cost": "-5",
                    },
                ),
                (
                    "income:latest",
                    {"since": start, "through": now.isoformat(), "net_cost": None},
                ),
            ]
        ),
        fingerprint="a" * 64,
    )
    assert ledger.realized == Decimal(-5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "age_minutes, reason",
    [(29, "p4_income_refresh_pending"), (30, "p4_income_coverage_unknown")],
)
async def test_p4_income_grace_expires_at_thirty_minutes(
    age_minutes, reason, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from app.services.pilot_safety import journal_pnl

    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    fill_at = now - timedelta(minutes=age_minutes)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(journal_pnl, "datetime", Clock)
    ledger = await journal_pnl.p4_ledger(
        Rows(
            [
                (
                    "claim:buy",
                    {
                        "key": "buy",
                        "side": "BUY",
                        "symbol": "BTCUSDT",
                        "time": fill_at.isoformat(),
                    },
                ),
                (
                    "outcome:buy",
                    {
                        "qty": "1",
                        "avg_price": "100",
                        "updateTime": int(fill_at.timestamp() * 1000),
                    },
                ),
            ]
        ),
        fingerprint="a" * 64,
    )
    assert ledger.unknown_reasons == (reason,)


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot, expected", [("p2", "94"), ("p6", "99.9")])
async def test_realized_net_prefers_recorded_broker_costs(pilot, expected):
    from app.services.pilot_safety.journal_pnl import p2_ledger, p6_ledger

    claim = {"side": "sell", "entry_price": "100"}
    fill = {
        "fill_price": "200",
        "gross_realized_pnl": "100",
        "broker_fee": "0.1" if pilot == "p6" else "5",
        "broker_tax": "1",
        "loss_gate_cost": "10",
    }
    reader = p2_ledger if pilot == "p2" else p6_ledger
    ledger = await reader(
        Rows([("sale", "claim", None, claim), ("sale", "filled", None, fill)])
    )
    assert ledger.realized == Decimal(expected)


@pytest.mark.asyncio
async def test_p4_recovered_fill_uses_earlier_covering_income_snapshot():
    from datetime import UTC, datetime, timedelta

    from app.services.pilot_safety.journal_pnl import p4_ledger

    now = datetime.now(UTC)
    start = "2026-11-30T00:00:00+00:00"
    fill = now - timedelta(minutes=40)
    ledger = await p4_ledger(
        Rows(
            [
                (
                    "claim:buy",
                    {
                        "key": "buy",
                        "side": "BUY",
                        "symbol": "BTCUSDT",
                        "time": fill.isoformat(),
                    },
                ),
                (
                    "income:covered",
                    {
                        "since": start,
                        "through": (fill + timedelta(minutes=5)).isoformat(),
                        "net_cost": "-5",
                    },
                ),
                (
                    "outcome:buy",
                    {
                        "qty": "1",
                        "avg_price": "100",
                        "updateTime": int(fill.timestamp() * 1000),
                    },
                ),
            ]
        ),
        fingerprint="a" * 64,
    )
    assert ledger.realized == Decimal(-5)


@pytest.mark.asyncio
async def test_p6_realized_scales_gross_and_reserved_cost_with_the_claim_quantity():
    """hk 8217: a multi-share P6 round trip counts all of its shares."""
    from app.services.kis_us_daymarket_pilot.limits import reserve_leg_cost
    from app.services.pilot_safety.journal_pnl import p6_ledger

    buy = {"side": "buy", "quantity": 8}
    sell = {"side": "sell", "quantity": 8, "entry_price": "181.15"}
    ledger = await p6_ledger(
        Rows(
            [
                ("b", "claim", None, buy),
                ("b", "filled", None, {"fill_price": "181.15"}),
                ("s", "claim", None, sell),
                ("s", "filled", None, {"fill_price": "181.25"}),
            ]
        )
    )
    costs = (
        reserve_leg_cost(
            side="buy", fill_price=Decimal("181.15"), quantity=8
        ).loss_gate_cost
        + reserve_leg_cost(
            side="sell", fill_price=Decimal("181.25"), quantity=8
        ).loss_gate_cost
    )
    # Gross (181.25 - 181.15) x 8, not x 1.
    assert ledger.realized == Decimal("0.80") - costs
    one_share = await p6_ledger(
        Rows(
            [
                ("b", "claim", None, {"side": "buy"}),
                ("b", "filled", None, {"fill_price": "181.15"}),
                ("s", "claim", None, {"side": "sell", "entry_price": "181.15"}),
                ("s", "filled", None, {"fill_price": "181.25"}),
            ]
        )
    )
    # A claim written before hk 8217 carries no quantity and counts one share.
    assert one_share.realized == Decimal("0.10") - (
        reserve_leg_cost(side="buy", fill_price=Decimal("181.15")).loss_gate_cost
        + reserve_leg_cost(side="sell", fill_price=Decimal("181.25")).loss_gate_cost
    )
