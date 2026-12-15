"""A synthetic Upbit scoring build with held coins (hk 8467).

The database fake answers only the queries listed here and fails on any other
one, so a build that read a fill, order-test or virtual-fill source would fail.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services.candidate_scoring import build, early_store, inputs
from app.services.candidate_scoring.build import build_run
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.price_factors import Bar
from app.services.candidate_scoring.runs import read_run

CUTOFF = datetime(2026, 12, 4, 12, tzinfo=UTC)
ACCOUNT = "upbit:upbit:" + "c" * 64
REF = inputs._account_ref(ACCOUNT)

# symbol: (run price, held quantity)
HELD = {
    "KRW-ETH": ("4000000", "0.1"),
    "KRW-SOL": ("200000", "2"),
    "KRW-XRP": ("1500", "1000"),
    "KRW-LINK": ("20000", "10"),
}
# symbol: (ceiling, support, quantity, stop, invalidation)
PLANS = {
    "KRW-ETH": ("3900000", "3800000", "0.1", "3500000", "3600000"),
    "KRW-SOL": ("195000", "190000", "1", "175000", "180000"),
    "KRW-XRP": ("1450", "1420", "100", "1300", "1350"),
    "KRW-LINK": ("19500", "19000", "5", "17500", "18000"),
}
# LINK has no stored book: its quote is not verified.
BIDS = {"KRW-ETH": "3995000", "KRW-SOL": "199800", "KRW-XRP": "1499"}


def book(symbol, bid, *, reasons=()):
    return {
        "symbol": symbol,
        "executable": not reasons,
        "reasons": list(reasons),
        "best_bid": Decimal(bid) if bid is not None else None,
        "book_received_at": CUTOFF - timedelta(seconds=10),
    }


def loss_cut(symbol, stop):
    return {
        "symbol": symbol,
        "mode": "shadow",
        "session": date(2026, 12, 3),
        "stop_price": Decimal(stop),
        "evaluated_at": CUTOFF - timedelta(hours=12),
    }


def buy_plan(symbol, values):
    upper, lower, quantity, stop, invalidation = (Decimal(item) for item in values)
    return {
        "symbol": symbol,
        "state": "active",
        "price_method": "limit_at_plan",
        "price_upper": upper,
        "price_lower": lower,
        "quantity": quantity,
        "stop_price": stop,
        "invalidation_price": invalidation,
        "valid_until": CUTOFF + timedelta(hours=1),
    }


def reduce_plan(symbol, stop, invalidation):
    return {
        "symbol": symbol,
        "thesis_state": "intact",
        "stop_price": Decimal(stop),
        "invalidation_price": Decimal(invalidation),
        "valid_until": CUTOFF + timedelta(hours=1),
    }


class _Rows(list):
    def all(self):
        return self


def _result(rows):
    return SimpleNamespace(mappings=lambda: _Rows(rows))


async def build_upbit_run(
    monkeypatch,
    *,
    cash=None,
    reasons=(),
    holdings_age=timedelta(hours=1),
    held=HELD,
    plans=PLANS,
    books=None,
    loss_cuts=(),
    reduce_plans=(),
    falling=(),
):
    """Run the real builder over the fixture and read the stored run back."""
    if books is None:
        books = [book(symbol, bid) for symbol, bid in BIDS.items()]
    snapshot = {
        "account": ACCOUNT,
        "market": "crypto",
        "observed_at": CUTOFF - holdings_age,
        "reasons": list(reasons),
        "cash": {"KRW": "7500000"} if cash is None else cash,
        "holdings": [
            {"symbol": symbol, "currency": "KRW", "quantity": quantity}
            for symbol, (_price, quantity) in held.items()
        ],
    }
    stored = {}

    async def execute(statement, params):
        sql = str(statement)
        if "operator_watchlist_history" in sql:
            return _result([])
        if "candidate_scoring_holdings_publications" in sql:
            assert "s.cash" in sql
            return _result([snapshot])
        if "ORDER BY turnover DESC NULLS LAST" in sql:
            return SimpleNamespace(scalars=lambda: ["KRW-BTC"])
        if "p.side = 'buy'" in sql:
            assert "p.quantity" in sql
            return _result([buy_plan(*item) for item in plans.items()])
        if "p.side = 'reduce'" in sql:
            return _result(list(reduce_plans))
        if "upbit_exec_candidate_rows" in sql:
            assert params["cutoff"] == CUTOFF
            assert params["floor"] == CUTOFF - timedelta(seconds=30)
            return _result(books)
        if "mechanical_loss_cut_decisions" in sql:
            assert params["cutoff"] == CUTOFF
            return _result(list(loss_cuts))
        if "WHERE account IN" in sql:
            return _result([])
        if "INSERT INTO review.candidate_scoring_runs" in sql:
            stored.update(params, stored_at=CUTOFF)
            return None
        if "FROM review.candidate_scoring_runs" in sql:
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(one_or_none=lambda: stored)
            )
        raise AssertionError(sql)

    async def daily_bars(_db, _market, symbols, *_args):
        result = {}
        for symbol in symbols:
            price = Decimal(held.get(symbol, HELD.get(symbol, ("100",)))[0])
            if symbol == "KRW-DUST":
                continue
            series = []
            for age in range(20, 0, -1):
                close = price
                if symbol in falling:
                    close = price * (1 + Decimal(age - 1) / 20)
                observed = CUTOFF - timedelta(days=age)
                series.append(
                    Bar(
                        close,
                        close * Decimal("0.95"),
                        Decimal(500),
                        observed,
                        observed,
                        "fixture",
                    )
                )
            result[symbol] = series
        return result

    monkeypatch.setattr(inputs, "daily_bars", daily_bars)
    monkeypatch.setattr(inputs, "add_provisional_factors", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "read_chart_patterns", AsyncMock(return_value=({}, {})))
    monkeypatch.setattr(inputs, "add_non_price", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "_asset_exclusions", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "_upbit_exclusions", AsyncMock(return_value={}))
    monkeypatch.setattr(early_store, "session_bounds", lambda *_: None)
    monkeypatch.setattr(build, "receipt_digests", AsyncMock(return_value={}))
    db = SimpleNamespace(execute=execute)
    run_id = await build_run(db, "upbit", CUTOFF, load_policy(), {"kind": "schedule"})
    run = await read_run(db, "upbit", run_id)
    return run, stored["payload"]


def add_on_plans(run):
    return {
        row["symbol"]: row["add_on_plan"]
        for row in run["buy"]
        if row.get("row_kind") == "add_on"
    }
