"""hk 8024 — held quantities, the run's holdings state and sell reservations (no db)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.candidate_scoring import inputs as scoring_inputs
from app.services.candidate_scoring.inputs import HeldAccount
from app.services.level_plans import readers, scoring

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

CUTOFF = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)
OBSERVED = CUTOFF - timedelta(hours=3)
KIS = "kis:kis_live:" + "a" * 64
TOSS = "toss:toss_live:" + "b" * 64


# ---- inputs.held_quantities ------------------------------------------------


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows


class _Db:
    def __init__(self, rows=None, error: Exception | None = None):
        self.rows = rows or []
        self.error = error
        self.statements: list[str] = []

    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        if self.error:
            raise self.error
        return _Rows(self.rows)

    def begin_nested(self):
        return _Savepoint()


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _snapshot(account, holdings, *, market="kr", reasons=(), observed=OBSERVED):
    return {
        "account": account,
        "market": market,
        "holdings": holdings,
        "reasons": list(reasons),
        "observed_at": observed,
        "last_good_snapshot_at": observed,
    }


def _holding(symbol, quantity, currency="KRW"):
    return {"symbol": symbol, "quantity": quantity, "currency": currency}


async def test_held_quantities_read_each_active_account_as_the_run_does() -> None:
    db = _Db(
        [
            _snapshot(
                KIS,
                [
                    _holding("234567", 120),
                    _holding("111111", "0"),  # zero is no position
                    _holding("999999", 5, currency="USD"),  # another market's holding
                ],
            ),
            _snapshot(TOSS, [_holding("234567", "30.5")]),
        ]
    )
    accounts = await scoring_inputs.held_quantities(db, "kr", CUTOFF)

    by_ref = {account.ref: account for account in accounts}
    assert len(accounts) == 2
    kis = next(a for a in accounts if a.ref.startswith("kis:"))
    toss = next(a for a in accounts if a.ref.startswith("toss:"))
    assert kis.quantities == {"234567": Decimal(120)}
    assert toss.quantities == {"234567": Decimal("30.5")}
    assert all(account.complete for account in accounts)
    assert kis.observed_at == OBSERVED
    assert by_ref  # refs are the same hashed form the run stores
    assert "review.candidate_scoring_holdings" in db.statements[0]


async def test_an_incomplete_snapshot_is_flagged_not_dropped() -> None:
    db = _Db(
        [_snapshot(KIS, [_holding("234567", 10)], reasons=["invalid_broker_holding"])]
    )
    (account,) = await scoring_inputs.held_quantities(db, "kr", CUTOFF)
    assert account.complete is False


async def test_a_binance_market_has_no_spot_holdings_here() -> None:
    db = _Db([_snapshot(KIS, [_holding("234567", 1)])])
    assert await scoring_inputs.held_quantities(db, "binance", CUTOFF) == []
    assert db.statements == []


# ---- scoring.resolve_held ----------------------------------------------------


def _run(board_states, buy=(), sell=("234567",)):
    return scoring.parse_run(
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "market": "kr",
            "cutoff_at": CUTOFF,
            "stored_at": CUTOFF,
            "payload": {
                "buy": list(buy),
                "sell": [{"symbol": s, "rank": None} for s in sell],
                "board_states": board_states,
            },
        }
    )


def _states(**accounts):
    return {
        "sell": {
            "state": "ranked",
            "reason": None,
            "holdings_accounts": accounts,
        }
    }


def _account(ref="kis:aaaaaaaaaaaaaaaa", **overrides):
    base = {
        "ref": ref,
        "observed_at": OBSERVED,
        "complete": True,
        "quantities": {"234567": Decimal(120)},
    }
    base.update(overrides)
    return HeldAccount(**base)


def _stored(ref="kis:aaaaaaaaaaaaaaaa", state="ok", at=OBSERVED):
    return {ref: {"state": state, "last_good_snapshot_at": at.isoformat()}}


def test_matching_accounts_give_the_summed_quantities_per_symbol() -> None:
    run = _run(_states(**_stored(), **_stored("toss:bbbbbbbbbbbbbbbb")))
    accounts = [
        _account(),
        _account("toss:bbbbbbbbbbbbbbbb", quantities={"234567": Decimal("30.5")}),
    ]
    held = scoring.resolve_held(run, accounts)
    assert held.usable and held.reason is None
    assert held.quantities == {"234567": Decimal("150.5")}
    assert held.by_account["234567"] == (
        ("kis:aaaaaaaaaaaaaaaa", Decimal(120)),
        ("toss:bbbbbbbbbbbbbbbb", Decimal("30.5")),
    )


@pytest.mark.parametrize(
    ("states", "accounts", "reason"),
    [
        # the run says the read failed / is stale / is not recorded
        (
            {"sell": {"state": "unavailable", "reason": "holdings_read_failed"}},
            [_account()],
            "holdings_read_failed",
        ),
        (
            {"sell": {"state": "held", "reason": "holdings_snapshot_stale"}},
            [_account()],
            "holdings_unconfirmed",
        ),
        ({}, [_account()], "holdings_not_recorded"),
        # the stored state is ok but cannot be matched to quantities
        (_states(), [_account()], "holdings_accounts_unverified"),
        (_states(**_stored()), [], "holdings_snapshot_mismatch"),
        (
            _states(**_stored()),
            [_account(observed_at=OBSERVED + timedelta(minutes=1))],
            "holdings_snapshot_mismatch",
        ),
        (
            _states(**_stored()),
            [_account(complete=False)],
            "holdings_snapshot_mismatch",
        ),
        # a stale account under a board state that does not say so: still no quantity
        (
            _states(**_stored(state="stale")),
            [_account()],
            "holdings_snapshot_mismatch",
        ),
    ],
    ids=[
        "read_failed",
        "stale",
        "not_recorded",
        "no_accounts",
        "account_missing",
        "other_instant",
        "incomplete",
        "stale_account",
    ],
)
def test_nothing_unconfirmed_becomes_a_quantity(states, accounts, reason) -> None:
    held = scoring.resolve_held(_run(states), accounts)
    assert held.usable is False and held.reason == reason
    assert held.quantities == {} and held.by_account == {}


def test_a_confirmed_empty_read_is_usable_and_empty() -> None:
    run = _run(
        {
            "sell": {
                "state": "empty",
                "reason": "confirmed_empty",
                "holdings_accounts": {
                    "kis:aaaaaaaaaaaaaaaa": {"state": "confirmed_empty"}
                },
            }
        },
        sell=(),
    )
    held = scoring.resolve_held(run, [])
    assert held.usable is True and held.quantities == {}


# ---- readers.sell_reservations ---------------------------------------------


def _row(symbol, remaining):
    return SimpleNamespace(symbol=symbol, remaining=remaining)


class _ReservationDb(_Db):
    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        self.params = params
        if self.error:
            raise self.error
        return SimpleNamespace(all=lambda: list(self.rows))


@pytest.mark.parametrize("market", ["kr", "kr_nxt", "us", "upbit"])
async def test_reservations_sum_the_open_sell_orders_per_symbol(market) -> None:
    db = _ReservationDb([_row("234567", Decimal("15")), _row("234567", Decimal("5"))])
    result = await readers.sell_reservations(db, market, CUTOFF)
    assert result.known and result.reason is None
    assert result.by_symbol == {"234567": Decimal(20)}
    assert db.params["since"] == CUTOFF - timedelta(days=14)


@pytest.mark.parametrize("market", ["binance", "us_day"])
async def test_a_market_without_a_reservation_query_is_unknown_not_empty(
    market,
) -> None:
    result = await readers.sell_reservations(_ReservationDb(), market, CUTOFF)
    assert (result.known, result.reason) == (
        False,
        "sell_reservation_market_unsupported",
    )
    assert result.by_symbol == {}


async def test_a_failed_ledger_read_is_reported_not_taken_as_no_reservations() -> None:
    db = _ReservationDb(error=RuntimeError("relation does not exist"))
    result = await readers.sell_reservations(db, "kr", CUTOFF)
    assert (result.known, result.reason) == (False, "sell_reservation_read_failed")


async def test_an_open_order_without_a_readable_size_makes_the_read_unknown() -> None:
    db = _ReservationDb([_row("234567", Decimal(5)), _row("111111", None)])
    result = await readers.sell_reservations(db, "kr", CUTOFF)
    assert (result.known, result.reason) == (False, "sell_reservation_unreadable")


def test_the_reservation_queries_only_read_open_sell_orders() -> None:
    for market, sql in readers._RESERVATION_SQL.items():
        text = " ".join(sql.split())
        assert text.upper().startswith("SELECT"), market
        assert not re.search(
            r"\b(insert|update|delete|alter|drop|truncate)\b", text, re.I
        )
        # every branch is a sell, bounded in time and in order state
        branches = text.upper().count("SELECT ")
        assert text.count("side = 'sell'") == branches, market
        assert text.count(":since") == branches, market
        assert "'accepted', 'pending', 'partial'" in text
    # an open order with no stored quantity stays NULL: ``greatest`` skips NULLs
    assert "WHEN quantity IS NULL THEN NULL" in readers._REMAINING


async def test_the_holdings_read_runs_in_a_savepoint() -> None:
    entered: list[str] = []

    class _Tracked(_Db):
        def begin_nested(self):
            entered.append("savepoint")
            return _Savepoint()

    db = _Tracked([_snapshot(KIS, [_holding("234567", 120)])])
    (account,) = await readers.held_accounts(db, "kr", CUTOFF)
    assert entered == ["savepoint"]
    assert account.quantities == {"234567": Decimal(120)}
