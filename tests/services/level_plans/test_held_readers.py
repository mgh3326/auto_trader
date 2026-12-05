"""hk 8024 — held quantities, the run's holdings state and sell reservations (no db)."""

from __future__ import annotations

import re
import sqlite3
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


# ---- the issuer's own resting reduce order is not a reservation (hk 8063) ---------


class SqliteReservationDb(_Db):
    """The reader's real SQL text, run on sqlite3 with a ``review`` schema attached.

    Only the two tables the kis_mock reservation reads exist. ``str(statement)`` is the
    exact text the reader sends to PostgreSQL; ``||``, ``CAST`` and the LEFT JOIN mean
    the same thing in both.
    """

    def __init__(self, ledger=(), intents=()):
        super().__init__()
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("ATTACH DATABASE ':memory:' AS review")
        self.conn.execute(
            "CREATE TABLE review.kis_mock_order_ledger (symbol TEXT, side TEXT, "
            "currency TEXT, created_at TEXT, lifecycle_state TEXT, quantity INTEGER, "
            "correlation_id TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE review.execution_intents (id TEXT, level_plan_side TEXT)"
        )
        for row in ledger:
            self.conn.execute(
                "INSERT INTO review.kis_mock_order_ledger VALUES (?, 'sell', 'KRW', "
                "?, ?, ?, ?)",
                (
                    row["symbol"],
                    row.get("created_at", CUTOFF.isoformat()),
                    row.get("lifecycle_state", "accepted"),
                    row["quantity"],
                    row.get("correlation_id"),
                ),
            )
        for intent_id, side in intents:
            self.conn.execute(
                "INSERT INTO review.execution_intents VALUES (?, ?)",
                (str(intent_id), side),
            )

    async def execute(self, statement, params=None):
        bound = {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in (params or {}).items()
        }
        cursor = self.conn.execute(str(statement), bound)
        names = [column[0] for column in cursor.description]
        return _Rows(
            [
                SimpleNamespace(**dict(zip(names, row, strict=True)))
                for row in cursor.fetchall()
            ]
        )


#: The query this reader ran before hk 8063: every open mock sell counts.
_BEFORE_HK8063 = """
    SELECT symbol, quantity AS remaining
      FROM review.kis_mock_order_ledger
     WHERE side = 'sell' AND currency = 'KRW' AND created_at >= :since
       AND lifecycle_state IN ('accepted', 'pending', 'partial')
"""

REDUCE_INTENT = "11111111-2222-3333-4444-555555555555"
BUY_INTENT = "66666666-7777-8888-9999-000000000000"
OURS = f"intent-gateway:lps:{REDUCE_INTENT}"


def _ledger():
    return [
        # the issuer's resting take-profit for a reduce intent
        {"symbol": "234567", "quantity": 100, "correlation_id": OURS},
        # an order from another origin on the same symbol: still a reservation
        {"symbol": "234567", "quantity": 20, "correlation_id": "manual-1"},
        # a gateway order of a *buy* level plan intent: not ours to ignore
        {
            "symbol": "234567",
            "quantity": 7,
            "correlation_id": f"intent-gateway:lps:{BUY_INTENT}",
        },
        # an order with no correlation at all
        {"symbol": "345678", "quantity": 3, "correlation_id": None},
        # ours but terminal: not open either way
        {
            "symbol": "234567",
            "quantity": 50,
            "correlation_id": OURS,
            "lifecycle_state": "cancelled",
        },
    ]


async def test_the_issuers_own_resting_reduce_order_is_not_a_reservation() -> None:
    db = SqliteReservationDb(
        _ledger(), intents=[(REDUCE_INTENT, "reduce"), (BUY_INTENT, "buy")]
    )
    result = await readers.sell_reservations(db, "kr", CUTOFF, kis_mock_only=True)
    assert result.known and result.reason is None
    # 20 from another origin and 7 from a buy intent's order; the 100 is ours
    assert result.by_symbol == {"234567": Decimal(27), "345678": Decimal(3)}


async def test_the_reader_before_hk8063_counted_the_whole_position_on_our_order() -> (
    None
):
    """The control: the old text, same data. Its answer is what stranded the stop."""
    db = SqliteReservationDb(
        _ledger(), intents=[(REDUCE_INTENT, "reduce"), (BUY_INTENT, "buy")]
    )
    rows = (await db.execute(_BEFORE_HK8063, {"since": CUTOFF})).all()
    assert sum(r.remaining for r in rows if r.symbol == "234567") == 100 + 20 + 7


async def test_a_gateway_order_whose_intent_is_not_stored_still_counts() -> None:
    """Without an intent row there is nothing to prove the order is a reduce leg."""
    db = SqliteReservationDb(_ledger(), intents=[])
    result = await readers.sell_reservations(db, "kr", CUTOFF, kis_mock_only=True)
    assert result.by_symbol["234567"] == Decimal(100 + 20 + 7)


def test_the_live_kr_union_uses_the_same_exclusion() -> None:
    assert readers._KIS_MOCK_OPEN_SELLS in readers._RESERVATION_SQL["kr"]
    assert readers._KIS_MOCK_RESERVATION_SQL == readers._KIS_MOCK_OPEN_SELLS
    assert "level_plan_side = 'reduce'" in readers._KIS_MOCK_OPEN_SELLS


async def test_a_plan_rebuilt_beside_our_resting_order_keeps_its_row_and_version() -> (
    None
):
    """The chain the finding names: take-profit rests -> the plan is rebuilt.

    With the reader of this PR the rebuild still plans a reduce row, so the producer
    keeps the version and the stop leg stays issuable. With the old text the whole
    position sits on our own order and the rebuild is a watch row, a new version.
    """
    from app.services.level_plans import held as held_plans
    from tests.services.level_plans.test_held import _held, _request

    other_origin = [{"symbol": "234567", "quantity": 20, "correlation_id": "manual-1"}]
    resting = {"symbol": "234567", "quantity": 100, "correlation_id": OURS}
    db = SqliteReservationDb(
        other_origin + [resting], intents=[(REDUCE_INTENT, "reduce")]
    )

    reserved = (
        await readers.sell_reservations(db, "kr", CUTOFF, kis_mock_only=True)
    ).by_symbol["234567"]
    before = (await db.execute(_BEFORE_HK8063, {"since": CUTOFF})).all()
    reserved_before = sum(Decimal(r.remaining) for r in before)
    assert (reserved, reserved_before) == (Decimal(20), Decimal(120))

    planned = held_plans.plan_held(_request(), _held(reserved_quantity=reserved)).plan
    assert planned.state == "active" and planned.quantity == Decimal(100)
    stranded = held_plans.plan_held(
        _request(), _held(reserved_quantity=reserved_before)
    ).plan
    assert (stranded.state, stranded.reason_code) == ("watch", "held_fully_reserved")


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


async def test_report_age_partition_checks_older_open_sells() -> None:
    cutoff = CUTOFF - timedelta(days=14)
    ledger = [
        {"symbol": "123456", "quantity": 1, "created_at": cutoff.isoformat()},
        {
            "symbol": "234567",
            "quantity": 2,
            "created_at": (cutoff - timedelta(seconds=1)).isoformat(),
        },
        {
            "symbol": "345678",
            "quantity": 3,
            "lifecycle_state": "cancelled",
            "created_at": (cutoff - timedelta(seconds=1)).isoformat(),
        },
    ]
    db = SqliteReservationDb(ledger)
    recent = await readers.sell_reservations(db, "kr", CUTOFF, kis_mock_only=True)
    older = await readers.sell_reservations(
        db, "kr", CUTOFF, kis_mock_only=True, older_open_orders=True
    )
    assert recent.by_symbol == {"123456": Decimal(1)}
    assert older.by_symbol == {"234567": Decimal(2)}


class SqliteUpbitReservationDb(_Db):
    """The Upbit reservation SQL text on sqlite3 (``greatest`` registered)."""

    def __init__(self, ledger, intents):
        super().__init__()
        self.conn = sqlite3.connect(":memory:")
        self.conn.create_function("greatest", -1, max)
        self.conn.execute("ATTACH DATABASE ':memory:' AS review")
        self.conn.execute(
            "CREATE TABLE review.live_order_ledger (market_symbol TEXT, side TEXT, "
            "market TEXT, created_at TEXT, status TEXT, lifecycle_state TEXT, "
            "quantity REAL, filled_qty REAL, reason TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE review.execution_intents "
            "(id TEXT, account TEXT, level_plan_side TEXT)"
        )
        for symbol, quantity, reason in ledger:
            self.conn.execute(
                "INSERT INTO review.live_order_ledger VALUES "
                "(?, 'sell', 'crypto', ?, 'accepted', 'accepted', ?, 0, ?)",
                (symbol, CUTOFF.isoformat(), quantity, reason),
            )
        for row in intents:
            self.conn.execute(
                "INSERT INTO review.execution_intents VALUES (?, ?, ?)", row
            )

    async def execute(self, statement, params=None):
        bound = {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in (params or {}).items()
        }
        cursor = self.conn.execute(str(statement), bound)
        names = [column[0] for column in cursor.description]
        return _Rows(
            [
                SimpleNamespace(**dict(zip(names, row, strict=True)))
                for row in cursor.fetchall()
            ]
        )


async def test_an_upbit_plan_reduce_order_does_not_reserve_its_own_position() -> None:
    """hk 8500: a resting v3 target must not turn the next build into a watch row."""
    reduce_id, buy_id = "11111111-1111-1111-1111-111111111111", "22"
    db = SqliteUpbitReservationDb(
        ledger=[
            ("KRW-BTC", 0.01, f"intent_gateway:{reduce_id}"),  # our resting target
            ("KRW-BTC", 0.002, "manual"),  # someone else's sell
            ("KRW-BTC", 0.003, f"intent_gateway:{buy_id}"),  # not a reduce intent
        ],
        intents=[
            (reduce_id, "upbit_live", "reduce"),
            (buy_id, "upbit_live", "buy"),
        ],
    )
    result = await readers.sell_reservations(db, "upbit", CUTOFF)
    assert result.known
    assert round(result.by_symbol["KRW-BTC"], 8) == Decimal("0.005")
