from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import operators

from app.core import db
from app.services.kis_futures_mock import reconcile
from app.services.kis_futures_mock.carried import carried_position_unbroken
from app.services.kis_futures_mock.history import _number, terminal_evidence
from app.services.kis_futures_mock.ledger_service import FuturesMockOrderLedgerService
from scripts import kis_futures_mock_order as cli

DAY = "20261126"
PREVIOUS = "20261125"
EARLIER = "20261124"


def order(ledger_id, side, effect, *, broker_order_id=None, day=DAY):
    return SimpleNamespace(
        id=ledger_id,
        broker_order_id=broker_order_id or f"{ledger_id:010d}",
        trading_day=day,
        account_mode="kis_futures_mock",
        operation_kind="place",
        contract_symbol="MF200.2612",
        broker_symbol="A05612",
        side=side,
        position_effect=effect,
        quantity=Decimal(1),
        status="accepted",
        filled_qty=None,
        avg_fill_price=None,
        fee=None,
        realized_pnl_krw=None,
        reconciled_at=None,
        reason=None,
    )


def fill(ledger_id, side_code, time, price, *, day=DAY):
    # KIS official inquire_ccnl output1 row shape.
    return {
        "ord_dt": day,
        "odno": f"{ledger_id:010d}",
        "orgn_odno": "0000000000",
        "sll_buy_dvsn_cd": side_code,
        "trad_dvsn_name": "매매",
        "pdno": "A05612",
        "ord_qty": "1",
        "qty": "0",
        "ord_tmd": time,
        "tot_ccld_qty": "1",
        "avg_idx": price,
        "rjct_qty": "0",
    }


def _matches(row, clause):
    """Evaluate the service's own WHERE clause against an in-memory row."""
    if clause.operator is operators.and_:
        return all(_matches(row, part) for part in clause.clauses)
    value = getattr(row, clause.left.key)
    if clause.operator is operators.is_:
        return value is None
    if clause.operator is operators.is_not:
        return value is not None
    compare = {
        operators.eq: lambda: value == clause.right.value,
        operators.lt: lambda: value < clause.right.value,
        operators.in_op: lambda: value in clause.right.value,
    }
    return compare[clause.operator]()


def is_calendar_day(value):
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


class FakeSession:
    def __init__(self, orders):
        self.orders = orders
        self.commits = 0
        self.queries = []
        self.history_reads = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def _rows(self, query):
        self.queries.append(str(query.compile(dialect=postgresql.dialect())))
        rows = [row for row in self.orders if _matches(row, query.whereclause)]
        return sorted(rows, key=lambda row: row.id)

    async def scalars(self, query):
        rows = self._rows(query)
        return SimpleNamespace(all=lambda: rows)

    async def execute(self, query):
        self.queries.append(str(query.compile(dialect=postgresql.dialect())))

    async def scalar(self, query):
        rows = self._rows(query)
        if "count(" in self.queries[-1]:
            return len(rows)
        return sum((row.realized_pnl_krw for row in rows), Decimal(0))

    async def commit(self):
        self.commits += 1


@pytest.fixture
def run_reconcile(monkeypatch):
    monkeypatch.setenv("KIS_FUTURES_MOCK_ENABLED", "true")
    monkeypatch.setattr(db, "engine", SimpleNamespace(dispose=_noop), raising=False)

    def run(orders, history, *flags, day=DAY, carry=None):
        """``carry`` replaces what a read reaching back before ``day`` returns."""
        session = FakeSession(orders)

        class Client:
            async def daily_history(self, *, account, trading_day, start_day=None):
                assert (account, trading_day) == ("12345678", day)
                start = start_day or trading_day
                session.history_reads.append((start, trading_day))
                if start < day and carry is not None:
                    if isinstance(carry, Exception):
                        raise carry
                    return carry
                # The broker returns the requested order dates; a row whose date
                # is not a calendar day passes through as it came.
                return [
                    row
                    for row in history
                    if not is_calendar_day(row["ord_dt"])
                    or start <= row["ord_dt"] <= day
                ]

            async def close(self):
                pass

        monkeypatch.setattr(
            reconcile,
            "default_deps",
            lambda: SimpleNamespace(
                new_order_client=Client, account_no=lambda: "12345678"
            ),
        )
        monkeypatch.setattr(db, "AsyncSessionLocal", lambda: session)
        iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        assert cli.main(["reconcile", "--day", iso, *flags]) == 0
        return session

    return run


async def _noop():
    pass


@pytest.mark.parametrize(
    ("opening_side", "opening_code", "closing_side", "closing_code", "price"),
    [("buy", "02", "sell", "01", "728.00"), ("sell", "01", "buy", "02", "730.56")],
)
def test_preview_commit_and_rerun(
    run_reconcile, capsys, opening_side, opening_code, closing_side, closing_code, price
):
    opening, closing = order(1, opening_side, "open"), order(2, closing_side, "close")
    orders = [opening, closing]
    history = [
        fill(2, closing_code, "150800", price) | {"fee": "12.5"},
        fill(1, opening_code, "150700", "729.28"),
    ]
    preview = run_reconcile(orders, history)
    assert preview.commits == 0
    assert not any("FOR UPDATE" in query for query in preview.queries)
    assert "would_book" in capsys.readouterr().out
    assert [row.status for row in orders] == ["accepted", "accepted"]
    committed = run_reconcile(orders, history, "--commit")
    assert committed.commits == 1
    assert any("FOR UPDATE" in query for query in committed.queries)
    assert [row.status for row in orders] == ["filled", "filled"]
    assert [row.filled_qty for row in orders] == [1, 1]
    assert [row.avg_fill_price for row in orders] == [Decimal("729.28"), Decimal(price)]
    assert opening.realized_pnl_krw == 0
    assert closing.realized_pnl_krw == Decimal(-64000)
    assert opening.fee is None and closing.fee == Decimal("12.5")
    assert opening.reconciled_at is not None
    before = [vars(row).copy() for row in orders]
    assert run_reconcile(orders, history, "--commit").commits == 0
    assert [vars(row) for row in orders] == before


def test_real_vtto5201r_rows_match_zero_padded_ledger_ids_and_book_round_trip(
    run_reconcile,
):
    opening = order(1, "buy", "open", broker_order_id="0000015155")
    closing = order(2, "sell", "close", broker_order_id="0000015165")
    history = [
        {
            "ord_dt": DAY,
            "odno": "     15155",
            "orgn_odno": "0000000000",
            "sll_buy_dvsn_cd": "02",
            "trad_dvsn_name": "매수",
            "pdno": "A05612",
            "ord_qty": "1",
            "qty": "0",
            "ord_tmd": "150728",
            "tot_ccld_qty": "1",
            "avg_idx": "729.28000000",
            "rjct_qty": "0",
            "fee": None,
        },
        {
            "ord_dt": DAY,
            "odno": "     15165",
            "orgn_odno": "0000000000",
            "sll_buy_dvsn_cd": "01",
            "trad_dvsn_name": "매도",
            "pdno": "A05612",
            "ord_qty": "1",
            "qty": "0",
            "ord_tmd": "150828",
            "tot_ccld_qty": "1",
            "avg_idx": "729.04000000",
            "rjct_qty": "0",
            "fee": None,
        },
    ]

    run_reconcile([opening, closing], history, "--commit")

    assert opening.status == closing.status == "filled"
    assert opening.avg_fill_price == Decimal("729.28")
    assert closing.avg_fill_price == Decimal("729.04")
    assert opening.realized_pnl_krw == 0
    assert closing.realized_pnl_krw == Decimal("-12000")


def test_non_digit_order_number_is_unreadable_and_never_matched(run_reconcile):
    opening = order(1, "buy", "open", broker_order_id="0000015155")
    row = fill(1, "02", "150700", "729.28") | {"odno": "0000015155x"}

    session = run_reconcile([opening], [row], "--commit")

    assert session.commits == 0
    assert opening.status == "accepted"
    assert opening.avg_fill_price is None


@pytest.mark.parametrize("value", ["N/A", "-729.28", "+729.28", "7.2928e2"])
def test_number_rejects_non_numeric_signed_and_exponent_strings(value):
    assert _number(value) is None


@pytest.mark.parametrize(
    "history",
    [
        [],
        [fill(99, "02", "150700", "729.28")],
        [fill(1, "02", "150700", "729.28") | {"ord_dt": "20261125"}],
        [fill(1, "02", "150700", "729.28")] * 2,
        [fill(1, "02", "230700", "729.28")],
        [fill(1, "02", "150700", "729.28") | {"qty": "1"}],
    ],
)
def test_missing_or_ambiguous_evidence_is_noop(run_reconcile, history):
    opening = order(1, "buy", "open")
    before = vars(opening).copy()
    assert run_reconcile([opening], history, "--commit").commits == 0
    assert vars(opening) == before


def test_unmatched_fill_blocks_close_basis(run_reconcile, capsys):
    opening, closing = order(1, "buy", "open"), order(2, "sell", "close")
    history = [
        fill(1, "02", "150700", "729.28"),
        fill(2, "01", "150800", "728"),
        fill(9, "01", "150730", "729"),
    ]
    run_reconcile([opening, closing], history, "--commit")
    assert opening.status == "filled"
    assert closing.status == "accepted"
    assert closing.realized_pnl_krw is None
    assert "entry_fill_unverified" in capsys.readouterr().out


def test_external_close_keeps_open_unsettled_until_attributed(run_reconcile):
    opening = order(1, "buy", "open")
    opening_fill = fill(1, "02", "150700", "729.28")
    closing_fill = fill(2, "01", "150800", "700")
    assert run_reconcile([opening], [opening_fill], "--commit").commits == 1
    assert opening.status == "filled"
    assert opening.realized_pnl_krw is None
    history = [opening_fill, closing_fill]
    assert run_reconcile([opening], history, "--commit").commits == 0
    assert opening.realized_pnl_krw is None

    closing = order(2, "sell", "close")
    assert run_reconcile([opening, closing], history, "--commit").commits == 1
    assert opening.realized_pnl_krw == 0
    assert closing.realized_pnl_krw == Decimal(-1464000)
    assert run_reconcile([opening, closing], history, "--commit").commits == 0


def test_multiple_filled_closes_leave_loss_unsettled(run_reconcile):
    orders = [
        order(1, "buy", "open"),
        order(2, "sell", "close"),
        order(3, "sell", "close"),
    ]
    history = [
        fill(1, "02", "150700", "729.28"),
        fill(2, "01", "150800", "730"),
        fill(3, "01", "150900", "729"),
    ]
    run_reconcile(orders, history, "--commit")
    assert all(row.realized_pnl_krw is None for row in orders)


def test_proven_zero_fill_cancel_does_not_block_round_trip(run_reconcile):
    cancelled = order(1, "buy", "open")
    opening, closing = order(3, "buy", "open"), order(4, "sell", "close")
    original = fill(1, "02", "150500", "0") | {
        "trad_dvsn_name": "취소완료",
        "tot_ccld_qty": "0",
    }
    cancel = original | {
        "odno": "0000000002",
        "orgn_odno": f"     {cancelled.broker_order_id.lstrip('0')}",
    }
    history = [
        original,
        cancel,
        fill(3, "02", "150700", "729.28"),
        fill(4, "01", "150800", "728"),
    ]
    run_reconcile([cancelled, opening, closing], history, "--commit")
    assert cancelled.status == "cancelled"
    assert opening.realized_pnl_krw == 0
    assert closing.realized_pnl_krw == Decimal(-64000)


@pytest.mark.parametrize(
    ("label", "status"),
    [("취소완료", "cancelled"), ("만료", "expired"), ("매매", "accepted")],
)
def test_terminal_no_fill_requires_explicit_evidence(run_reconcile, label, status):
    opening = order(1, "buy", "open")
    history = [
        fill(1, "02", "150700", "0") | {"trad_dvsn_name": label, "tot_ccld_qty": "0"}
    ]
    run_reconcile([opening], history, "--commit")
    assert opening.status == status
    assert opening.realized_pnl_krw is None
    assert opening.filled_qty == (None if status == "accepted" else 0)


def test_uncertain_order_is_preserved(run_reconcile):
    opening = order(1, "buy", "open")
    opening.status = "uncertain"
    history = [fill(1, "02", "150700", "729.28")]
    assert run_reconcile([opening], history, "--commit").commits == 0
    assert opening.status == "uncertain"


# --- several round trips on one contract and day (hk 6752) ------------------------
def test_sequential_round_trips_book_separate_results(run_reconcile):
    orders = [order(1, "buy", "open"), order(2, "sell", "close")]
    history = [
        fill(1, "02", "100000", "729.28"),
        fill(2, "01", "100100", "728.00"),
    ]
    run_reconcile(orders, history, "--commit")
    assert [row.realized_pnl_krw for row in orders] == [0, Decimal(-64000)]
    first_trip = [vars(row).copy() for row in orders]

    # The gate lets the second entry out only after the first trip is booked.
    orders += [order(3, "sell", "open"), order(4, "buy", "close")]
    history += [
        fill(3, "01", "110000", "730.00"),
        fill(4, "02", "110100", "729.00"),
    ]
    assert run_reconcile(orders, history, "--commit").commits == 1
    assert [row.status for row in orders] == ["filled"] * 4
    assert [row.realized_pnl_krw for row in orders[2:]] == [0, Decimal(50000)]
    assert [vars(row) for row in orders[:2]] == first_trip

    orders += [order(5, "buy", "open"), order(6, "sell", "close")]
    history += [
        fill(5, "02", "130000", "729.00"),
        fill(6, "01", "130100", "729.02"),
    ]
    assert run_reconcile(orders, history, "--commit").commits == 1
    assert [row.realized_pnl_krw for row in orders[4:]] == [0, Decimal(1000)]
    assert run_reconcile(orders, history, "--commit").commits == 0


def test_booked_trip_does_not_make_a_double_close_attributable(run_reconcile):
    orders = [order(1, "buy", "open"), order(2, "sell", "close")]
    history = [fill(1, "02", "100000", "729"), fill(2, "01", "100100", "728")]
    run_reconcile(orders, history, "--commit")
    orders += [
        order(3, "buy", "open"),
        order(4, "sell", "close"),
        order(5, "sell", "close"),
    ]
    history += [
        fill(3, "02", "110000", "729"),
        fill(4, "01", "110100", "730"),
        fill(5, "01", "110200", "731"),
    ]
    run_reconcile(orders, history, "--commit")
    assert [row.realized_pnl_krw for row in orders[2:]] == [None, None, None]


@pytest.mark.parametrize("close_time", ["100000", "095959"])
def test_close_not_sent_after_the_open_is_never_paired(run_reconcile, close_time):
    # VTTO5201R has no fill time: a fill order the send order does not force
    # stays unbooked.
    orders = [order(1, "buy", "open"), order(2, "sell", "close")]
    history = [fill(1, "02", "100000", "729"), fill(2, "01", close_time, "730")]
    run_reconcile(orders, history, "--commit")
    assert [row.realized_pnl_krw for row in orders] == [None, None]
    assert orders[1].status == "accepted"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("buy", "open"), ("buy", "close")),
        (("buy", "open"), ("sell", "open")),
        (("buy", "close"), ("sell", "close")),
    ],
    ids=["same-side", "two-opens", "two-closes"],
)
def test_two_fills_that_are_not_an_open_and_its_close_stay_unbooked(
    run_reconcile, first, second
):
    orders = [order(1, *first), order(2, *second)]
    codes = {"buy": "02", "sell": "01"}
    history = [
        fill(1, codes[first[0]], "100000", "729"),
        fill(2, codes[second[0]], "100100", "730"),
    ]
    run_reconcile(orders, history, "--commit")
    assert [row.realized_pnl_krw for row in orders] == [None, None]


# --- history rows that never filled (hk 6752) -------------------------------------
def unfilled(ledger_id, **overrides):
    row = fill(ledger_id, "01", "100030", "0") | {
        "trad_dvsn_name": "매도",
        "tot_ccld_qty": "0",
    }
    return row | overrides


def round_trip():
    orders = [order(1, "buy", "open"), order(2, "sell", "close")]
    history = [fill(1, "02", "100000", "729.28"), fill(2, "01", "100100", "728.00")]
    return orders, history


@pytest.mark.parametrize(
    "row",
    [
        unfilled(9, rjct_qty="1"),
        unfilled(9, rjct_qty="1", qty="1"),
        unfilled(9, trad_dvsn_name="만료", avg_idx=""),
        unfilled(9, avg_idx="        "),  # space-padded blank, like ``odno``
        # Our own cancel: a new order number pointing at an original.
        unfilled(9, orgn_odno="0000000008"),
    ],
    ids=["rejected", "rejected-with-remaining", "expired", "blank-price", "cancel-row"],
)
def test_unmatched_row_that_never_filled_does_not_block_a_close(run_reconcile, row):
    orders, history = round_trip()
    run_reconcile(orders, [*history, row], "--commit")
    assert orders[1].realized_pnl_krw == Decimal(-64000)


@pytest.mark.parametrize(
    "row",
    [
        unfilled(9, qty="1"),  # still working: it can fill
        unfilled(9, tot_ccld_qty=""),
        unfilled(9, tot_ccld_qty="N/A"),
        unfilled(9, tot_ccld_qty="1"),
        unfilled(9, avg_idx="729.00"),  # a price on a zero quantity
        unfilled(9, avg_idx="N/A"),
        unfilled(9, qty="", rjct_qty="0"),
    ],
)
def test_unmatched_row_without_no_fill_proof_still_blocks(run_reconcile, row):
    orders, history = round_trip()
    run_reconcile(orders, [*history, row], "--commit")
    assert orders[1].realized_pnl_krw is None


def test_duplicated_no_fill_row_still_blocks(run_reconcile):
    orders, history = round_trip()
    run_reconcile(orders, [*history, unfilled(9), unfilled(9)], "--commit")
    assert orders[1].realized_pnl_krw is None


def test_own_order_that_never_filled_does_not_block_a_close(run_reconcile):
    # No terminal wording, so the order stays accepted; it still holds no position.
    orders, history = round_trip()
    refused = order(3, "sell", "close")
    run_reconcile([*orders, refused], [*history, unfilled(3, rjct_qty="1")], "--commit")
    assert orders[1].realized_pnl_krw == Decimal(-64000)
    assert refused.status == "accepted" and refused.realized_pnl_krw is None


def test_own_unlabelled_cancel_pair_does_not_block_a_close(run_reconcile):
    orders, history = round_trip()
    cancelled = order(3, "sell", "close")
    history += [unfilled(3), unfilled(4, orgn_odno="0000000003")]
    run_reconcile([*orders, cancelled], history, "--commit")
    assert orders[1].realized_pnl_krw == Decimal(-64000)


@pytest.mark.parametrize(
    ("status", "row"),
    [
        ("accepted", unfilled(3, qty="1")),
        ("accepted", unfilled(3, sll_buy_dvsn_cd="02")),
        ("accepted", unfilled(3, pdno="A05701")),
        ("accepted", None),
        ("partial", unfilled(3)),
        ("uncertain", unfilled(3)),
        ("anomaly", unfilled(3)),
    ],
)
def test_own_unresolved_order_still_blocks_a_close(run_reconcile, status, row):
    orders, history = round_trip()
    other = order(3, "sell", "close")
    other.status = status
    run_reconcile([*orders, other], history + ([row] if row else []), "--commit")
    assert orders[1].realized_pnl_krw is None


# --- carried-over position (hk 6752) ----------------------------------------------
def carried(run_reconcile, *, opening_side="buy", opening_day=PREVIOUS):
    """An opening booked on its own day, then a close accepted on ``DAY``."""
    closing_side = "sell" if opening_side == "buy" else "buy"
    codes = {"buy": "02", "sell": "01"}
    opening = order(1, opening_side, "open", day=opening_day)
    opening_fill = fill(1, codes[opening_side], "150000", "729.28", day=opening_day)
    run_reconcile([opening], [opening_fill], "--commit", day=opening_day)
    assert opening.status == "filled" and opening.realized_pnl_krw is None
    closing = order(2, closing_side, "close")
    closing_fill = fill(2, codes[closing_side], "090000", "728.00")
    return opening, closing, [opening_fill, closing_fill]


@pytest.mark.parametrize(
    ("opening_side", "expected"), [("buy", -64000), ("sell", 64000)]
)
def test_carried_position_closes_against_its_own_opening(
    run_reconcile, capsys, opening_side, expected
):
    opening, closing, history = carried(
        run_reconcile, opening_side=opening_side, opening_day=EARLIER
    )
    booked_at = opening.reconciled_at
    capsys.readouterr()
    before = [vars(opening).copy(), vars(closing).copy()]
    preview = run_reconcile([opening, closing], history)
    assert preview.commits == 0 and "would_book" in capsys.readouterr().out
    assert [vars(opening), vars(closing)] == before
    assert not any("FOR UPDATE" in query for query in preview.queries)

    session = run_reconcile([opening, closing], history, "--commit")
    assert session.commits == 1
    assert session.history_reads == [(DAY, DAY), (EARLIER, DAY)]
    assert sum("FOR UPDATE" in query for query in session.queries) == 2
    assert closing.status == "filled"
    assert closing.realized_pnl_krw == Decimal(expected)
    assert opening.realized_pnl_krw == 0 and opening.reconciled_at == booked_at
    assert '"opening_ledger_id": 1' in capsys.readouterr().out

    rerun = run_reconcile([opening, closing], history, "--commit")
    assert rerun.commits == 0 and rerun.history_reads == [(DAY, DAY)]
    assert (
        run_reconcile([opening, closing], history, "--commit", day=EARLIER).commits == 0
    )


def test_carried_close_then_a_same_day_round_trip(run_reconcile):
    opening, closing, history = carried(run_reconcile)
    run_reconcile([opening, closing], history, "--commit")
    orders = [opening, closing, order(3, "sell", "open"), order(4, "buy", "close")]
    history += [fill(3, "01", "100000", "730"), fill(4, "02", "100100", "729")]
    session = run_reconcile(orders, history, "--commit")
    assert session.history_reads == [(DAY, DAY)]
    assert [row.realized_pnl_krw for row in orders] == [0, -64000, 0, 50000]


def test_carried_proof_accepts_booked_and_unfilled_orders_between(run_reconcile):
    # A trip booked on the opening day before the carried opening, and an order
    # that never filled in between.
    first = [
        order(10, "buy", "open", day=EARLIER),
        order(11, "sell", "close", day=EARLIER),
    ]
    history = [
        fill(10, "02", "100000", "720", day=EARLIER),
        fill(11, "01", "100100", "721", day=EARLIER),
    ]
    run_reconcile(first, history, "--commit", day=EARLIER)
    opening = order(1, "buy", "open", day=EARLIER)
    history.append(fill(1, "02", "150000", "729.28", day=EARLIER))
    run_reconcile([*first, opening], history, "--commit", day=EARLIER)
    expired = order(12, "sell", "close", day=PREVIOUS)
    history.append(unfilled(12, ord_dt=PREVIOUS))
    closing = order(2, "sell", "close")
    history.append(fill(2, "01", "090000", "728.00"))
    run_reconcile([*first, opening, expired, closing], history, "--commit")
    assert closing.realized_pnl_krw == Decimal(-64000)
    assert opening.realized_pnl_krw == 0
    assert expired.status == "accepted"


@pytest.mark.parametrize(
    "extra_history",
    [
        [fill(90, "01", "151000", "700", day=EARLIER)],
        [fill(90, "01", "100000", "700", day=PREVIOUS)],
        [unfilled(90, ord_dt=PREVIOUS, qty="1")],
        [fill(90, "02", "100000", "700", day=PREVIOUS) | {"odno": "x"}],
        [fill(90, "02", "100000", "700", day=PREVIOUS) | {"pdno": ""}],
    ],
    ids=["opening-day", "between", "working", "unreadable-id", "unreadable-symbol"],
)
def test_unexplained_order_between_blocks_the_carried_close(
    run_reconcile, extra_history
):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    session = run_reconcile([opening, closing], history + extra_history, "--commit")
    assert session.commits == 0
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None
    assert closing.status == "accepted"


def test_another_contract_between_does_not_block_the_carried_close(run_reconcile):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    history.append(fill(90, "01", "100000", "700", day=PREVIOUS) | {"pdno": "A05701"})
    run_reconcile([opening, closing], history, "--commit")
    assert closing.realized_pnl_krw == Decimal(-64000)


@pytest.mark.parametrize(
    "status", ["accepted", "uncertain", "anomaly", "requires_manual_review"]
)
def test_unresolved_ledger_order_between_blocks_the_carried_close(
    run_reconcile, status
):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    other = order(3, "sell", "close", day=PREVIOUS)
    other.status = status
    run_reconcile([opening, other, closing], history, "--commit")
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


def test_our_unreconciled_close_between_must_be_reconciled_first(run_reconcile):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    earlier_close = order(3, "sell", "close", day=PREVIOUS)
    history.append(fill(3, "01", "100000", "700", day=PREVIOUS))
    orders = [opening, earlier_close, closing]
    run_reconcile(orders, history, "--commit")
    assert closing.realized_pnl_krw is None and opening.realized_pnl_krw is None
    # Reconciling that day gives the opening to the close that really flattened it.
    run_reconcile(orders, history, "--commit", day=PREVIOUS)
    assert earlier_close.realized_pnl_krw == Decimal(-1464000)
    run_reconcile(orders, history, "--commit")
    assert closing.realized_pnl_krw is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda opening, history: history.pop(0),
        lambda opening, history: history[0].update(avg_idx="729.30"),
        lambda opening, history: history[0].update(tot_ccld_qty="0", avg_idx="0"),
        lambda opening, history: history.insert(0, history[0].copy()),
        lambda opening, history: setattr(opening, "side", "sell"),
        lambda opening, history: setattr(opening, "broker_symbol", "A05701"),
        lambda opening, history: setattr(opening, "contract_symbol", "MF200.2701"),
        lambda opening, history: setattr(opening, "status", "accepted"),
    ],
    ids=[
        "history-missing",
        "price-conflict",
        "no-fill-conflict",
        "history-duplicated",
        "same-side",
        "other-broker-symbol",
        "other-contract",
        "opening-not-reconciled",
    ],
)
def test_carried_close_needs_a_proven_opening(run_reconcile, mutate):
    opening, closing, history = carried(run_reconcile)
    mutate(opening, history)
    run_reconcile([opening, closing], history, "--commit")
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


def test_carried_close_on_the_same_side_as_its_opening_stays_unbooked(run_reconcile):
    opening, closing, history = carried(run_reconcile)
    closing.side, history[1]["sll_buy_dvsn_cd"] = "buy", "02"
    run_reconcile([opening, closing], history, "--commit")
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


def test_a_fill_on_an_order_booked_as_cancelled_blocks_the_carried_close(
    run_reconcile,
):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    cancelled = order(3, "sell", "close", day=PREVIOUS)
    cancelled.status = "cancelled"
    history.append(fill(3, "01", "100000", "700", day=PREVIOUS))
    run_reconcile([opening, cancelled, closing], history, "--commit")
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


def test_a_duplicated_row_between_blocks_the_carried_close(run_reconcile):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    history += [unfilled(90, ord_dt=PREVIOUS), unfilled(90, ord_dt=PREVIOUS)]
    run_reconcile([opening, closing], history, "--commit")
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


@pytest.mark.parametrize("field", ["odno", "ord_dt"])
def test_carried_proof_rejects_an_unreadable_row_identity(run_reconcile, field):
    opening, closing, history = carried(run_reconcile)

    def proof(rows):
        return carried_position_unbroken(
            opening=opening,
            closing=closing,
            closing_proof=terminal_evidence(
                history[1],
                broker_symbol=closing.broker_symbol,
                side=closing.side,
                quantity=closing.quantity,
            ),
            ledger_rows=[opening, closing],
            history=rows,
        )

    assert proof(history) is True
    assert proof([*history, unfilled(90) | {field: "x"}]) is False


def test_two_unpaired_openings_leave_the_carried_close_unbooked(run_reconcile):
    opening, closing, history = carried(run_reconcile)
    stale = order(3, "buy", "open", day=EARLIER)
    stale.status, stale.filled_qty = "filled", Decimal(1)
    stale.avg_fill_price, stale.reconciled_at = Decimal("700"), opening.reconciled_at
    history.insert(0, fill(3, "02", "100000", "700", day=EARLIER))
    run_reconcile([stale, opening, closing], history, "--commit")
    assert [row.realized_pnl_krw for row in (stale, opening, closing)] == [None] * 3


def test_carried_close_needs_history_back_to_the_opening(run_reconcile):
    opening, closing, history = carried(run_reconcile)
    session = FakeSession([opening, closing])
    service = FuturesMockOrderLedgerService(session)
    for carry_history, carry_from in (
        (None, None),
        (None, PREVIOUS),
        (history, None),
        (history, DAY),
    ):
        (verdict,) = asyncio.run(
            service.reconcile_day(
                trading_day=DAY,
                history=history[1:],
                commit=True,
                carry_history=carry_history,
                carry_from=carry_from,
            )
        )
        # The planner says how far back the evidence has to reach.
        assert verdict["carry_from"] == PREVIOUS
    assert session.commits == 0 and closing.realized_pnl_krw is None


def test_double_close_of_a_carried_position_stays_unbooked(run_reconcile):
    opening, closing, history = carried(run_reconcile)
    second = order(3, "sell", "close")
    history.append(fill(3, "01", "090100", "727"))
    run_reconcile([opening, closing, second], history, "--commit")
    assert [row.realized_pnl_krw for row in (opening, closing, second)] == [None] * 3


# --- rows that do not positively name another contract (PR #2734 review) -----------
UNIDENTIFIED_OR_PADDED = ["   ", "A05612 ", "  A05612", "a05612", "?", "", None]


@pytest.mark.parametrize("pdno", UNIDENTIFIED_OR_PADDED)
def test_outside_fills_with_an_unclear_symbol_block_the_carried_close(
    run_reconcile, pdno
):
    # An outside close and re-open: the later close flattened a different position.
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    history += [
        fill(90, "01", "100000", "700", day=PREVIOUS) | {"pdno": pdno},
        fill(91, "02", "100100", "701", day=PREVIOUS) | {"pdno": pdno},
    ]
    session = run_reconcile([opening, closing], history, "--commit")
    assert session.commits == 0
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


@pytest.mark.parametrize("pdno", UNIDENTIFIED_OR_PADDED)
def test_an_outside_fill_with_an_unclear_symbol_blocks_a_same_day_close(
    run_reconcile, pdno
):
    orders, history = round_trip()
    history.append(fill(9, "01", "100030", "729") | {"pdno": pdno})
    run_reconcile(orders, history, "--commit")
    assert orders[1].realized_pnl_krw is None


@pytest.mark.parametrize("pdno", ["A05701", "A05701 ", "201W09320"])
def test_a_named_other_contract_does_not_block_a_same_day_close(run_reconcile, pdno):
    orders, history = round_trip()
    history.append(fill(9, "01", "100030", "729") | {"pdno": pdno})
    run_reconcile(orders, history, "--commit")
    assert orders[1].realized_pnl_krw == Decimal(-64000)


# --- an order date that is not a calendar day (PR #2734 review) --------------------
NOT_CALENDAR_DAYS = ["20261131", "20260229", "20261301", "00000000", "99999999"]


@pytest.mark.parametrize("ord_dt", NOT_CALENDAR_DAYS)
def test_a_fill_without_a_calendar_date_blocks_the_carried_close(run_reconcile, ord_dt):
    opening, closing, history = carried(run_reconcile, opening_day=EARLIER)
    history.append(fill(90, "01", "100000", "700", day=ord_dt))
    session = run_reconcile([opening, closing], history, "--commit")
    assert session.commits == 0
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


@pytest.mark.parametrize("ord_dt", NOT_CALENDAR_DAYS)
def test_a_fill_without_a_calendar_date_blocks_a_same_day_close(run_reconcile, ord_dt):
    orders, history = round_trip()
    history.append(fill(9, "01", "100030", "729", day=ord_dt))
    run_reconcile(orders, history, "--commit")
    assert orders[1].realized_pnl_krw is None


# --- day evidence first, carry evidence only when needed (PR #2734 review) ---------
CARRY_FAILURES = [RuntimeError("page limit"), TimeoutError()]


def stale_opening(run_reconcile):
    """An opening flattened outside the lane: it stays unpaired."""
    stale = order(10, "buy", "open", day=EARLIER)
    row = fill(10, "02", "100000", "700", day=EARLIER)
    run_reconcile([stale], [row], "--commit", day=EARLIER)
    return stale, row


@pytest.mark.parametrize("failure", CARRY_FAILURES)
def test_a_same_day_round_trip_never_depends_on_the_earlier_history(
    run_reconcile, failure
):
    stale, stale_row = stale_opening(run_reconcile)
    orders, history = round_trip()
    session = run_reconcile(
        [stale, *orders], [stale_row, *history], "--commit", carry=failure
    )
    assert session.history_reads == [(DAY, DAY)]
    assert [row.realized_pnl_krw for row in orders] == [0, -64000]
    assert stale.realized_pnl_krw is None


@pytest.mark.parametrize("failure", CARRY_FAILURES)
def test_a_failed_carry_read_holds_only_the_carried_close(
    run_reconcile, capsys, failure
):
    opening, closing, history = carried(run_reconcile)
    cancelled = order(3, "sell", "close")
    history.append(unfilled(3, trad_dvsn_name="취소완료"))
    capsys.readouterr()
    session = run_reconcile(
        [opening, closing, cancelled], history, "--commit", carry=failure
    )
    output = capsys.readouterr().out
    assert session.history_reads == [(DAY, DAY), (PREVIOUS, DAY)]
    assert cancelled.status == "cancelled"
    assert closing.status == "accepted" and closing.realized_pnl_krw is None
    assert opening.realized_pnl_krw is None
    assert "entry_fill_unverified" in output
    assert f'"carry_history_unavailable": "{type(failure).__name__}"' in output
    assert "page limit" not in output


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: rows.pop(),
        lambda rows: rows[-1].update(avg_idx="727.00"),
        lambda rows: rows[-1].update(tot_ccld_qty="0", avg_idx="0"),
        lambda rows: rows.append(rows[-1].copy()),
    ],
    ids=["missing", "other-price", "no-fill", "duplicated"],
)
def test_the_carry_history_must_show_the_same_close(run_reconcile, change):
    opening, closing, history = carried(run_reconcile)
    wider = [row.copy() for row in history]
    change(wider)
    run_reconcile([opening, closing], history, "--commit", carry=wider)
    assert opening.realized_pnl_krw is None and closing.realized_pnl_krw is None


def test_a_commit_takes_the_lane_lock_before_any_row_lock(run_reconcile):
    opening, closing, history = carried(run_reconcile)
    preview = run_reconcile([opening, closing], history)
    assert not any("pg_advisory_xact_lock" in query for query in preview.queries)
    session = run_reconcile([opening, closing], history, "--commit")
    locks = [
        index
        for index, query in enumerate(session.queries)
        if "pg_advisory_xact_lock" in query
    ]
    rows = [i for i, query in enumerate(session.queries) if "FOR UPDATE" in query]
    assert len(locks) == 1 and rows and locks[0] < min(rows)


# --- daily-loss gate after reconcile (hk 6752, comment 36250) ---------------------
def loss_state(session, day=DAY):
    return asyncio.run(
        FuturesMockOrderLedgerService(session).daily_loss_state(trading_day=day)
    )


def test_a_carried_close_leaves_its_day_unverified_for_new_entries(run_reconcile):
    # The gain includes the earlier day's move; it must not offset today's losses.
    opening, closing, history = carried(run_reconcile, opening_side="sell")
    session = run_reconcile([opening, closing], history, "--commit")
    assert closing.realized_pnl_krw == Decimal(64000)
    assert closing.reason == "carried_close" and opening.reason is None
    assert loss_state(session).unverified is True
    assert loss_state(session, PREVIOUS).unverified is False
    assert run_reconcile([opening, closing], history, "--commit").commits == 0
    assert loss_state(session).unverified is True


def test_a_same_day_round_trip_verifies_its_day(run_reconcile):
    orders, history = round_trip()
    session = run_reconcile(orders, history, "--commit")
    assert [row.reason for row in orders] == [None, None]
    state = loss_state(session)
    assert state.unverified is False and state.realized_loss_krw == Decimal(64000)


def test_booked_opening_without_pnl_keeps_the_day_unverified(run_reconcile):
    opening = order(1, "buy", "open")
    session = run_reconcile([opening], [fill(1, "02", "150700", "729.28")], "--commit")
    assert opening.status == "filled" and opening.realized_pnl_krw is None
    state = asyncio.run(
        FuturesMockOrderLedgerService(session).daily_loss_state(trading_day=DAY)
    )
    assert state.unverified is True
