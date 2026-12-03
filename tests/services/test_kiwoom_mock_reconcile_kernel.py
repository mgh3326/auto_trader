"""hk 4722 / hk 4734 / hk 4802 — Kiwoom mock reconcile kernel (unit).

The ledger service is replaced by a recorder, the execution-ledger repository by
a run recorder, the broker by a fake reader and the journal tables by an
in-memory ``TradeJournal`` store on the fake session, so the kernel's contract
is proven without a database or network:

* dry run issues zero writes;
* terminal-only applies only expired/cancelled/rejected and uncertain→accepted;
* terminal-only is impossible without the exact-true gate;
* full mode needs both exact-true gates and refuses before any read otherwise;
* full mode books each broker-evidence delta **and journals it in the same
  transaction** (hk 4802): a buy delta creates or grows the order's lot at the
  delta's implied price, a sell delta FIFO-closes lots (split on a partial
  sell) with realized P&L, and ``journaled_qty``/``journaled_avg`` progress
  commits with it so a retried or overlapping run never journals twice;
* a sell delta that outruns the lots journals only the matched part, leaves a
  manual-review reason and is completed by a later run;
* a fill-carrying terminal verdict books and journals its delta first and then
  closes once the row's booked quantity equals the verdict's;
* terminal_only and US keep ``deferred_fill_booking`` and write no journal;
* overlapping full runs still serialize on the run lock, and a re-run of the
  same evidence books nothing new;
* unknown rows never transition; paged listings are followed, and a page cap is
  incomplete evidence.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.trade_journal import JournalStatus, TradeJournal
from app.models.trading import InstrumentType
from app.services import kiwoom_mock_reconcile as kernel
from app.services.kiwoom_mock_order_ledger_service import (
    FillBooking,
    KiwoomMockOrderLedgerService,
    KiwoomMockTransitionRefused,
    journaled_progress,
    unmatched_sell_since,
)
from app.services.kiwoom_mock_reconcile import (
    FULL_GATE_ENVS,
    TERMINAL_GATE_ENV,
    kiwoom_mock_reconcile_orders_impl,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]

TODAY = "20261116"
NOW = datetime(2026, 11, 16, 3, tzinfo=UTC)  # 12:00 KST


def _continuation(cont_yn: str = "N", next_key: str = "") -> dict[str, str]:
    return {"cont_yn": cont_yn, "next_key": next_key}


def _status_payload(*rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "return_code": 0,
        "continuation": _continuation(),
        "acnt_ord_cntr_prst_array": list(rows),
    }


def _detail_payload(*rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "return_code": 0,
        "continuation": _continuation(),
        "acnt_ord_cntr_prps_dtl": list(rows),
    }


def _detail_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ord_no": "0001",
        "stk_cd": "005930",
        "ord_qty": "10",
        "cntr_qty": "0",
        "ord_remnq": "10",
        "ord_uv": "70000",
        "cntr_uv": "0",
        "mdfy_cncl": "",
        "dmst_stex_tp": "KRX",
    }
    row.update(overrides)
    return row


def _row(
    ledger_id: int,
    *,
    broker_order_id: str = "0001",
    status: str = "accepted",
    trading_day: str = TODAY,
    symbol: str = "005930",
    filled_qty: int | None = None,
    side: str = "buy",
    avg_fill_price: int | None = None,
    journal_id: int | None = None,
    trade_id: int | None = None,
    journaled_qty: Decimal | None = None,
    journaled_avg: Decimal | None = None,
) -> SimpleNamespace:
    detail: dict[str, Any] | None = None
    if journaled_qty is not None:
        detail = {"journaled_qty": str(journaled_qty)}
        if journaled_avg is not None:
            detail["journaled_avg"] = str(journaled_avg)
    return SimpleNamespace(
        id=ledger_id,
        client_order_id=f"kwoomm-{ledger_id}",
        status=status,
        broker_order_id=broker_order_id,
        quantity=Decimal(10),
        filled_qty=None if filled_qty is None else Decimal(filled_qty),
        avg_fill_price=None if avg_fill_price is None else Decimal(avg_fill_price),
        symbol=symbol,
        side=side,
        trading_day=trading_day,
        trade_date=NOW,
        last_reconcile_detail=detail,
        instrument_type="equity_kr",
        currency="KRW",
        correlation_id=None,
        thesis="test thesis",
        strategy="test strategy",
        reason=None,
        exit_reason=None,
        notes=None,
        indicators_snapshot=None,
        trade_id=trade_id,
        journal_id=journal_id,
    )


class _FakeScalars:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _FakeResult:
    """Serves the journal SELECT and the trade upsert ``RETURNING`` clause."""

    def scalars(self) -> _FakeScalars:
        bound = FakeSession.journal_created_before
        active = [
            journal
            for journal in FakeSession.journals
            if journal.status == JournalStatus.active
            and (
                bound is None
                or (journal.created_at is not None and journal.created_at <= bound)
            )
        ]
        return _FakeScalars(active)

    def scalar_one(self) -> int:
        return 777  # the upserted trade row's id

    def scalar_one_or_none(self) -> int | None:
        # hk 5642: the trade upsert's day guard can match nothing.
        return 777


class FakeSession:
    """In-memory journal store: get/add/flush/execute for the journal helpers.

    ``journal_created_before`` is set by the test-side spy that wraps the real
    ``_close_journals_on_sell`` so the fake SELECT honours the chronology bound
    the real SQL would apply.
    """

    statements: list[Any] = []
    journals: list[TradeJournal] = []
    _next_journal_id = 100
    journal_created_before: datetime | None = None

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def execute(self, statement: Any = None, params: Any = None) -> _FakeResult:
        # The full-mode run lock is a plain SELECT on its own session; the unit
        # harness only needs it to not fail (the real ordering is a DB test).
        type(self).statements.append(statement)
        return _FakeResult()

    async def get(self, model: Any, ident: int) -> TradeJournal | None:
        return next(
            (journal for journal in type(self).journals if journal.id == ident),
            None,
        )

    def add(self, obj: Any) -> None:
        self._pending.append(obj)

    async def flush(self) -> None:
        for obj in self._pending:
            if obj.id is None:
                obj.id = type(self)._next_journal_id
                type(self)._next_journal_id += 1
            type(self).journals.append(obj)
        self._pending = []

    _pending: list[Any]

    def __init__(self) -> None:
        self._pending = []

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        return None


def _journal(
    journal_id: int,
    *,
    symbol: str = "005930",
    quantity: str = "10",
    entry_price: str = "70000",
    status: JournalStatus = JournalStatus.active,
    created_at: datetime | None = None,
) -> TradeJournal:
    journal = TradeJournal(
        symbol=symbol,
        instrument_type=InstrumentType.equity_kr,
        side="buy",
        entry_price=Decimal(entry_price),
        quantity=Decimal(quantity),
        amount=Decimal(quantity) * Decimal(entry_price),
        thesis="seed thesis",
        strategy="seed strategy",
        account="kiwoom_mock",
        account_type="mock",
        status=status,
    )
    journal.id = journal_id
    # Old enough to precede any first-unmatched stamp (the fake stamps NOW).
    journal.created_at = created_at or datetime(2026, 1, 1, tzinfo=UTC)
    return journal


class FakeRepo:
    """Records reconcile runs instead of writing execution_ledger run rows."""

    runs: list[Any] = []

    def __init__(self, db: Any) -> None:
        self.db = db

    def record_run(self, run: Any) -> None:
        type(self).runs.append(run)


def _fake_booking(
    row: Any,
    *,
    action: str,
    delta: Decimal,
    row_id: int | None = None,
    fill_seq: int | None = None,
    journaled: tuple[Decimal, Decimal] | None = None,
    avg_price: Decimal | None = None,
) -> FillBooking:
    journaled_qty, journaled_avg = (
        journaled if journaled is not None else journaled_progress(row)
    )
    return FillBooking(
        ledger_id=row.id,
        client_order_id=row.client_order_id,
        broker_order_id=str(row.broker_order_id),
        action=action,
        delta_qty=delta,
        cumulative_qty=Decimal(row.filled_qty or 0),
        avg_price=Decimal(row.avg_fill_price or 0) if avg_price is None else avg_price,
        status=row.status,
        execution_ledger_row_id=row_id,
        fill_seq=fill_seq,
        cumulative_avg=Decimal(row.avg_fill_price or 0),
        journaled_qty=journaled_qty,
        journaled_avg=journaled_avg,
        side=row.side,
        symbol=row.symbol,
        instrument_type=row.instrument_type,
        currency=row.currency,
        correlation_id=row.correlation_id,
        thesis=row.thesis,
        strategy=row.strategy,
        trading_day=str(getattr(row, "trading_day", "") or ""),
        reason=row.reason,
        exit_reason=row.exit_reason,
        notes=row.notes,
        indicators_snapshot=row.indicators_snapshot,
        trade_id=row.trade_id,
        journal_id=row.journal_id,
        unmatched_sell_since=unmatched_sell_since(row),
    )


class FakeService:
    """Records every write; reads come from class-level fixtures."""

    rows: list[Any] = []
    total: int = 0
    cancels: set[str] = set()

    def __init__(self, db: Any) -> None:
        self.db = db
        self.writes: list[tuple[str, int, str, str | None]] = []

    async def list_reconcile_candidates(
        self,
        *,
        limit: int,
        account_mode: str = "kiwoom_mock",
        include_journal_recovery: bool = False,
        client_order_ids: set[str] | None = None,
    ):
        self.account_mode = account_mode
        open_rows = [
            row
            for row in type(self).rows
            if row.status in {"accepted", "pending", "partial", "uncertain"}
        ]
        if include_journal_recovery:
            seen = {row.id for row in open_rows}
            open_rows += [
                row
                for row in type(self).rows
                if row.id not in seen
                and (row.filled_qty or 0) > journaled_progress(row)[0]
            ]
        if client_order_ids is not None:
            open_rows = [
                row for row in open_rows if row.client_order_id in client_order_ids
            ]
            return open_rows[:limit], len(open_rows)
        return list(open_rows[:limit]), type(self).total

    async def list_acknowledged_cancels(
        self, *, originals: set[tuple[str, str]], account_mode: str = "kiwoom_mock"
    ):
        return {
            (day, order_id)
            for day, order_id in originals
            if order_id in type(self).cancels
        }

    def _row(self, ledger_id: int) -> Any:
        return next(item for item in type(self).rows if item.id == ledger_id)

    async def mark_terminal(
        self, *, ledger_id, status, reason, detail=None, account_mode="kiwoom_mock"
    ):
        # Mirrors the service: a booked fill must never be closed as a no-fill
        # terminal row.
        row = self._row(ledger_id)
        if row.status not in {"accepted", "pending"}:
            raise KiwoomMockTransitionRefused(
                ledger_id=ledger_id,
                status=row.status,
                reason="source_status_not_open",
            )
        self.writes.append(("mark_terminal", ledger_id, status, reason))
        return SimpleNamespace(id=ledger_id, status=status)

    async def close_filled_as_terminal(
        self,
        *,
        ledger_id,
        status,
        reason,
        filled_quantity,
        detail=None,
        account_mode="kiwoom_mock",
    ):
        row = self._row(ledger_id)
        booked = row.filled_qty or Decimal(0)
        if row.status not in {"partial", "filled"} or booked != Decimal(
            filled_quantity
        ):
            raise KiwoomMockTransitionRefused(
                ledger_id=ledger_id,
                status=row.status,
                reason="fill_not_booked",
            )
        row.status = status
        self.writes.append(("close_filled", ledger_id, status, reason))
        return SimpleNamespace(id=ledger_id, status=status)

    async def promote_uncertain_to_accepted(
        self,
        *,
        ledger_id,
        broker_order_id,
        detail=None,
        account_mode="kiwoom_mock",
    ):
        self.writes.append(("promote", ledger_id, broker_order_id, None))
        return SimpleNamespace(id=ledger_id, status="accepted")

    async def record_fill(
        self,
        *,
        ledger_id,
        filled_quantity,
        average_price,
        observed_at=None,
        commit=True,
    ):
        row = next(item for item in type(self).rows if item.id == ledger_id)
        journaled = journaled_progress(row)
        previous = int(row.filled_qty or 0)
        previous_avg = row.avg_fill_price
        delta = int(filled_quantity) - previous
        if (
            delta == 0
            and previous_avg is not None
            and Decimal(int(average_price)) != previous_avg
        ):
            raise KiwoomMockTransitionRefused(
                ledger_id=ledger_id,
                status=row.status,
                reason="average_price_changed_without_fill",
            )
        status = "filled" if int(filled_quantity) >= int(row.quantity) else "partial"
        action = f"booked_{status}" if delta > 0 else "noop_already_booked"
        self.writes.append(("record_fill", ledger_id, action, None))
        row.filled_qty = Decimal(int(filled_quantity))
        row.avg_fill_price = Decimal(int(average_price))
        row.status = status
        # The implied delta price, mirroring the real service's
        # (cumulative·avg − previous·prev_avg)/delta derivation.
        delta_price = (
            (
                Decimal(int(filled_quantity)) * Decimal(int(average_price))
                - Decimal(previous) * (previous_avg or Decimal(0))
            )
            / delta
            if delta > 0
            else Decimal(int(average_price))
        )
        return _fake_booking(
            row,
            action=action,
            delta=Decimal(delta),
            row_id=None if delta <= 0 else 900 + ledger_id,
            fill_seq=None if delta <= 0 else 4242,
            journaled=journaled,
            avg_price=delta_price,
        )

    async def has_outstanding_unmatched_sell(self, *, symbol):
        return any(
            unmatched_sell_since(row) is not None and row.symbol == symbol
            for row in type(self).rows
        )

    async def lock_for_journal(self, *, ledger_id):
        row = next(item for item in type(self).rows if item.id == ledger_id)
        return _fake_booking(row, action="journal_lock", delta=Decimal(0))

    async def record_journal_progress(
        self,
        *,
        ledger_id,
        trade_id=None,
        journal_id=None,
        journaled_qty=None,
        journaled_avg=None,
        manual_review_reason=None,
        trade_row_reason=None,
        commit=True,
    ):
        row = self._row(ledger_id)
        if trade_id is not None and row.trade_id is None:
            row.trade_id = trade_id
        if journal_id is not None:
            row.journal_id = journal_id
        detail = dict(row.last_reconcile_detail or {})
        current_qty, _ = journaled_progress(row)
        if journaled_qty is not None and journaled_qty > current_qty:
            detail["journaled_qty"] = str(journaled_qty)
            if journaled_avg is not None:
                detail["journaled_avg"] = str(journaled_avg)
        if manual_review_reason is not None:
            detail["journal_manual_review"] = manual_review_reason
            if (
                manual_review_reason.startswith("unmatched_sell_quantity")
                and "unmatched_sell_since" not in detail
            ):
                detail["unmatched_sell_since"] = NOW.isoformat()
        elif journaled_qty is not None:
            detail.pop("journal_manual_review", None)
            detail.pop("unmatched_sell_since", None)
        if trade_row_reason is not None:
            detail.setdefault("trade_row_unrecorded", trade_row_reason)
        row.last_reconcile_detail = detail
        self.writes.append(
            ("journal_progress", ledger_id, str(journaled_qty), manual_review_reason)
        )


class FakeReader:
    """Serves configured pages and records the continuation tokens it was sent."""

    def __init__(
        self,
        *,
        status_pages: list[dict[str, Any]] | None = None,
        detail_pages: dict[str, list[dict[str, Any]]] | None = None,
        fail: bool = False,
    ) -> None:
        self.status_pages = list(status_pages or [_status_payload()])
        self.detail_pages = {
            day: list(pages) for day, pages in (detail_pages or {}).items()
        }
        self.fail = fail
        self.calls: list[tuple[str, str | None, str | None]] = []
        self._status_i = 0
        self._detail_i: dict[str, int] = {}

    async def read_order_status(self, *, cont_yn=None, next_key=None):
        self.calls.append(("status", cont_yn, next_key))
        if self.fail:
            raise RuntimeError("boom")
        page = self.status_pages[min(self._status_i, len(self.status_pages) - 1)]
        self._status_i += 1
        return page

    async def read_order_detail(self, *, order_date: str, cont_yn=None, next_key=None):
        self.calls.append((f"detail:{order_date}", cont_yn, next_key))
        if self.fail:
            raise RuntimeError("boom")
        pages = self.detail_pages.get(order_date, [_detail_payload()])
        index = self._detail_i.get(order_date, 0)
        self._detail_i[order_date] = index + 1
        return pages[min(index, len(pages) - 1)]


@pytest.fixture()
def fake_ledger(monkeypatch: pytest.MonkeyPatch):
    FakeService.rows = []
    FakeService.total = 0
    FakeService.cancels = set()
    FakeRepo.runs = []
    FakeSession.journals = []
    FakeSession._next_journal_id = 100
    FakeSession.statements = []
    FakeSession.journal_created_before = None

    # Emulate the chronology bound the real helper applies in SQL: record the
    # kwarg the kernel passes and let the fake SELECT honour it, while the real
    # close logic (unmatched counting, lot splitting) still runs.
    from app.mcp_server.tooling import order_journal

    real_close = order_journal._close_journals_on_sell

    async def bound_aware_close(**kwargs: Any) -> Any:
        FakeSession.journal_created_before = kwargs.get("journal_created_before")
        try:
            return await real_close(**kwargs)
        finally:
            FakeSession.journal_created_before = None

    monkeypatch.setattr(order_journal, "_close_journals_on_sell", bound_aware_close)
    written: list[FakeService] = []

    class Recorder(FakeService):
        def __init__(self, db: Any) -> None:
            super().__init__(db)
            written.append(self)

    monkeypatch.setattr(kernel, "KiwoomMockOrderLedgerService", Recorder)
    monkeypatch.setattr(kernel, "ExecutionLedgerRepository", FakeRepo)
    return written


def _writes(recorders: list[FakeService]) -> list[tuple[str, int, str, str | None]]:
    return [write for recorder in recorders for write in recorder.writes]


async def _run(
    reader: FakeReader,
    *,
    dry_run: bool = True,
    terminal_only: bool = False,
    limit: int = 100,
    max_pages: int = kernel.DEFAULT_MAX_LISTING_PAGES,
    sleeps: list[float] | None = None,
) -> dict[str, Any]:
    async def fake_sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return await kiwoom_mock_reconcile_orders_impl(
        dry_run=dry_run,
        terminal_only=terminal_only,
        limit=limit,
        max_pages=max_pages,
        session_factory=FakeSession,
        reader=reader,
        sleep=fake_sleep,
        now=NOW,
    )


async def test_dry_run_issues_zero_writes(fake_ledger) -> None:
    FakeService.rows = [
        _row(1, broker_order_id="0001"),
        _row(2, broker_order_id="0002"),
    ]
    FakeService.total = 2
    # The cancel pair: our own acknowledged request + broker confirmation.
    FakeService.cancels = {"0001"}
    reader = FakeReader(
        status_pages=[
            _status_payload(
                {
                    "ord_no": "0001",
                    "stk_cd": "005930",
                    "ord_qty": "10",
                    "cntr_qty": "0",
                    "ord_uv": "70000",
                    "cntr_uv": "0",
                    "mdfy_cncl_tp": "취소",
                },
            )
        ],
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(ord_no="0001", ord_remnq="0"),
                    _detail_row(
                        ord_no="0002", cntr_qty="10", ord_remnq="0", cntr_uv="70000"
                    ),
                )
            ]
        },
    )

    result = await _run(reader)

    assert result["success"] is True
    assert result["dry_run"] is True
    assert _writes(fake_ledger) == []
    actions = {row["ledger_id"]: row["action"] for row in result["reconciled"]}
    assert actions[1] == "would_mark_cancelled"
    assert actions[2] == "deferred_fill_booking"


async def test_terminal_only_applies_only_terminal_transitions(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.cancels = {"0003"}
    FakeService.rows = [
        _row(1, broker_order_id="0001"),  # cancelled marker, no own ack -> unknown
        _row(2, broker_order_id="0002"),  # filled -> deferred
        _row(3, broker_order_id="0003"),  # cancelled marker + own ack -> cancelled
        _row(4, broker_order_id="0004", status="uncertain"),  # working -> accepted
        _row(5, broker_order_id="0005"),  # absent from listing -> unknown
    ]
    FakeService.total = 5
    reader = FakeReader(
        status_pages=[
            _status_payload(
                {
                    "ord_no": "0001",
                    "stk_cd": "005930",
                    "ord_qty": "10",
                    "cntr_qty": "0",
                    "ord_uv": "70000",
                    "cntr_uv": "0",
                    "mdfy_cncl_tp": "취소",
                },
            )
        ],
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(ord_no="0001", ord_remnq="0", mdfy_cncl="취소"),
                    _detail_row(
                        ord_no="0002", cntr_qty="10", ord_remnq="0", cntr_uv="70000"
                    ),
                    _detail_row(ord_no="0003", ord_remnq="0", mdfy_cncl="취소"),
                    _detail_row(ord_no="0004"),
                )
            ]
        },
    )
    result = await _run(reader, dry_run=False, terminal_only=True)
    assert result["success"] is True
    assert result["scope"] == "terminal_only"

    actual = _writes(fake_ledger)
    assert (
        "mark_terminal",
        3,
        "cancelled",
        "own_cancel_acknowledged_and_broker_confirmed",
    ) in actual
    assert ("promote", 4, "0004", None) in actual
    written_ids = {write[1] for write in actual}
    assert written_ids == {3, 4}
    actions = {row["ledger_id"]: row["action"] for row in result["reconciled"]}
    assert actions[2] == "deferred_fill_booking"
    assert actions[5] == "noop_no_evidence"
    assert result["unresolved_count"] >= 2


def _filled_reader(average_price: int = 70000) -> FakeReader:
    return FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(
                        ord_no="0001",
                        cntr_qty="10",
                        ord_remnq="0",
                        cntr_uv=str(average_price),
                    )
                )
            ]
        }
    )


def _expired_partial_reader(
    quantity: int = 4, average_price: int = 70000
) -> FakeReader:
    """4 of 10 filled, nothing left working, broker expiry marker."""
    return FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(
                        ord_no="0001",
                        cntr_qty=str(quantity),
                        ord_remnq="0",
                        cntr_uv=str(average_price),
                        mdfy_cncl="만료",
                    )
                )
            ]
        }
    )


def _rejected_partial_reader(
    quantity: int = 4, average_price: int = 70000
) -> FakeReader:
    """4 of 10 filled, nothing left working, broker reject marker."""
    return FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(
                        ord_no="0001",
                        cntr_qty=str(quantity),
                        ord_remnq="0",
                        cntr_uv=str(average_price),
                        mdfy_cncl="거부",
                    )
                )
            ]
        }
    )


def _partial_reader(quantity: int = 4, average_price: int = 70000) -> FakeReader:
    return FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(
                        ord_no="0001",
                        cntr_qty=str(quantity),
                        ord_remnq=str(10 - quantity),
                        cntr_uv=str(average_price),
                    )
                )
            ]
        }
    )


@pytest.mark.parametrize(
    "enabled",
    [
        {},
        {FULL_GATE_ENVS[0]: "true"},
        {FULL_GATE_ENVS[1]: "true"},
        {FULL_GATE_ENVS[0]: "yes", FULL_GATE_ENVS[1]: "true"},
    ],
)
async def test_full_mode_needs_both_gates_before_any_read(
    fake_ledger, monkeypatch: pytest.MonkeyPatch, enabled: dict[str, str]
) -> None:
    for name in FULL_GATE_ENVS:
        monkeypatch.delenv(name, raising=False)
    for name, value in enabled.items():
        monkeypatch.setenv(name, value)

    class ExplodingSession:
        async def __aenter__(self):
            raise AssertionError("ledger must not be read with the gate off")

    class ExplodingReader(FakeReader):
        async def read_order_status(self, *, cont_yn=None, next_key=None):
            raise AssertionError("broker must not be read with the gate off")

    result = await kiwoom_mock_reconcile_orders_impl(
        dry_run=False,
        terminal_only=False,
        session_factory=ExplodingSession,
        reader=ExplodingReader(),
        now=NOW,
    )

    assert result["success"] is False
    assert result["error"] == "full_gate_disabled"
    assert result["scope"] == "full"
    assert _writes(fake_ledger) == []


async def test_full_mode_books_the_delta_and_journals_it(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filled verdict books its delta and journals it in the same pass."""
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    result = await _run(_filled_reader(), dry_run=False, terminal_only=False)

    assert result["success"] is True
    assert result["scope"] == "full"
    outcome = result["reconciled"][0]
    assert outcome["verdict"] == "filled"
    assert outcome["action"] == "booked_filled"
    assert outcome["delta_qty"] == "10"
    assert outcome["execution_ledger_row_id"] == 901
    assert ("record_fill", 1, "booked_filled", None) in _writes(fake_ledger)
    assert not outcome.get("requires_manual_review")
    assert result["unresolved_count"] == 0

    # hk 4802: the booked delta journals in the same pass — one active lot.
    journal = outcome["journal"]
    assert journal["journal_created"] is True
    assert journal["journaled_qty"] == "10"
    assert len(FakeSession.journals) == 1
    lot = FakeSession.journals[0]
    assert lot.status == JournalStatus.active
    assert lot.quantity == Decimal("10")
    assert lot.entry_price == Decimal("70000")
    assert lot.account == "kiwoom_mock"
    assert lot.account_type == "mock"
    assert ("journal_progress", 1, "10", None) in _writes(fake_ledger)

    assert len(FakeRepo.runs) == 1
    run = FakeRepo.runs[0]
    assert run.broker == "kiwoom"
    assert run.dry_run is False
    assert run.committed_insert == 1
    assert run.unchanged == 0


async def test_terminal_only_and_dry_run_write_no_journal(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scopes that cannot book a fill must never write a journal row."""
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    await _run(_filled_reader(), dry_run=False, terminal_only=True)
    await _run(_filled_reader(), dry_run=True)

    assert FakeSession.journals == []
    assert not any(write[0] == "journal_progress" for write in _writes(fake_ledger))


async def test_full_mode_rerun_books_and_journals_nothing_new(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    await _run(_filled_reader(), dry_run=False, terminal_only=False)
    second = await _run(_filled_reader(), dry_run=False, terminal_only=False)

    # The first run booked and journaled the whole fill; the row is terminal
    # and fully journaled, so the second run finds nothing to do.
    assert second["reconciled"] == []
    assert len(FakeSession.journals) == 1
    # An empty scan returns before the run row is written.
    assert len(FakeRepo.runs) == 1
    assert second["unresolved_count"] == 0


async def test_partial_then_terminal_books_each_delta_and_grows_one_lot(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial books only the delta; the final fill books and grows the rest.

    4 @ 70,000 then cumulative 10 @ 76,000: the second delta is 6 shares at the
    implied 80,000, so one buy journal ends at 10 shares entered at the
    quantity-weighted 76,000 — the journal's cost basis equals the booked
    notional (4·70,000 + 6·80,000).
    """
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    first = await _run(_partial_reader(), dry_run=False, terminal_only=False)
    outcome = first["reconciled"][0]
    assert outcome["action"] == "booked_partial"
    assert outcome["delta_qty"] == "4"
    assert outcome["journal"]["journal_created"] is True
    assert len(FakeSession.journals) == 1
    lot = FakeSession.journals[0]
    assert lot.quantity == Decimal("4")
    assert lot.entry_price == Decimal("70000")

    second = await _run(
        _filled_reader(average_price=76000), dry_run=False, terminal_only=False
    )
    outcome = second["reconciled"][0]
    assert outcome["action"] == "booked_filled"
    assert outcome["delta_qty"] == "6"
    assert outcome["booked_cumulative_qty"] == "10"
    assert outcome["journal"]["journal_grown"] is True

    assert len(FakeSession.journals) == 1
    assert lot.quantity == Decimal("10")
    assert lot.entry_price == Decimal("76000")
    stored = FakeService.rows[0]
    assert journaled_progress(stored) == (Decimal("10"), Decimal("76000"))


async def test_sell_delta_fifo_closes_and_splits_the_lot(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sell delta closes lots FIFO; a partial sell splits the boundary lot."""
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [
        _row(1, broker_order_id="0001", side="sell"),
    ]
    FakeService.total = 1
    FakeSession.journals = [
        _journal(7, quantity="10", entry_price="70000"),
    ]

    result = await _run(
        _partial_reader(quantity=4, average_price=80000),
        dry_run=False,
        terminal_only=False,
    )

    outcome = result["reconciled"][0]
    assert outcome["action"] == "booked_partial"
    journal = outcome["journal"]
    assert journal["journals_closed"] == 1
    assert journal["unmatched_quantity"] == 0
    # 4 sold at 80,000 against a 70,000-entry lot: ~14.2857% realized.
    assert journal["realized_pnl_pct"] == pytest.approx(14.2857, abs=1e-3)
    assert journal["journaled_qty"] == "4"
    assert not outcome.get("requires_manual_review")

    # The lot split: the consumed 4 closed at 80,000; 6 stay active at 70,000.
    closed = [j for j in FakeSession.journals if j.status == JournalStatus.closed]
    active = [j for j in FakeSession.journals if j.status == JournalStatus.active]
    assert len(closed) == 1
    assert closed[0].quantity == Decimal("4")
    assert closed[0].exit_price == Decimal("80000")
    assert len(active) == 1
    assert active[0].quantity == Decimal("6")
    assert active[0].entry_price == Decimal("70000")


async def test_short_sell_journals_matched_part_and_recovers_next_run(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """unmatched_quantity never advances progress; a later run completes it."""
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [
        _row(1, broker_order_id="0001", side="sell"),
    ]
    FakeService.total = 1
    # Only 6 of the 10-share sell is covered by lots.
    FakeSession.journals = [_journal(7, quantity="6", entry_price="70000")]

    result = await _run(
        _partial_reader(quantity=10, average_price=80000),
        dry_run=False,
        terminal_only=False,
    )

    outcome = result["reconciled"][0]
    assert outcome["action"] == "booked_filled"
    journal = outcome["journal"]
    assert journal["unmatched_quantity"] == 4
    # The unmatched 4 shares are NOT journaled: progress stops at 6 and the
    # row keeps a manual-review reason for the next run.
    assert Decimal(str(journal["journaled_qty"])) == Decimal("6")
    assert outcome.get("requires_manual_review") is True
    assert result["unresolved_count"] >= 1
    stored = FakeService.rows[0]
    assert journaled_progress(stored)[0] == Decimal("6")
    assert stored.last_reconcile_detail["journal_manual_review"].startswith(
        "unmatched_sell_quantity"
    )

    # Next run: the 'filled' row is scanned for journal recovery, the new lot
    # covers the remaining 4 and the manual-review reason clears.
    FakeSession.journals.append(_journal(8, quantity="4", entry_price="70000"))
    second = await _run(
        _partial_reader(quantity=10, average_price=80000),
        dry_run=False,
        terminal_only=False,
    )
    outcome = second["reconciled"][0]
    assert outcome["verdict"] == "journal_recovery"
    assert outcome["action"] == "journaled"
    assert Decimal(str(outcome["journal"]["journaled_qty"])) == Decimal("10")
    assert not outcome.get("requires_manual_review")
    assert journaled_progress(stored)[0] == Decimal("10")
    assert "journal_manual_review" not in (stored.last_reconcile_detail or {})
    # The short sell was never marked fully journaled early.
    closed_qty = sum(
        j.quantity or 0
        for j in FakeSession.journals
        if j.status == JournalStatus.closed
    )
    assert closed_qty == Decimal("10")


async def test_unmatched_sell_never_closes_a_lot_created_after_it_missed(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retried remainder closes only lots that existed when it first missed.

    mergewake r4578899894: without the bound, a lot journaled from a LATER buy
    is retroactively consumed by the older sell's recovery — an irreversible
    close and realized P&L attributed to a position still held.
    """
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [
        _row(1, broker_order_id="0001", side="sell"),
    ]
    FakeService.total = 1
    FakeSession.journals = [_journal(7, quantity="6", entry_price="70000")]

    await _run(
        _partial_reader(quantity=10, average_price=80000),
        dry_run=False,
        terminal_only=False,
    )
    stored = FakeService.rows[0]
    since = unmatched_sell_since(stored)
    assert since is not None

    # A lot created AFTER the first unmatched stamp is not cover for this sell.
    FakeSession.journals.append(
        _journal(
            8,
            quantity="4",
            entry_price="70000",
            created_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
    )
    second = await _run(
        _partial_reader(quantity=10, average_price=80000),
        dry_run=False,
        terminal_only=False,
    )
    outcome = second["reconciled"][0]
    assert outcome["journal"]["unmatched_quantity"] == 4
    assert journaled_progress(stored)[0] == Decimal("6")
    assert stored.last_reconcile_detail["journal_manual_review"].startswith(
        "unmatched_sell_quantity"
    )
    newer = next(j for j in FakeSession.journals if j.id == 8)
    assert newer.status == JournalStatus.active
    assert newer.quantity == Decimal("4")
    assert newer.exit_price is None

    # A lot that already existed when the sell first missed IS eligible.
    FakeSession.journals.append(
        _journal(
            9,
            quantity="4",
            entry_price="70000",
            created_at=datetime(2026, 6, 1, tzinfo=UTC),
        )
    )
    third = await _run(
        _partial_reader(quantity=10, average_price=80000),
        dry_run=False,
        terminal_only=False,
    )
    outcome = third["reconciled"][0]
    assert outcome["action"] == "journaled"
    assert journaled_progress(stored)[0] == Decimal("10")
    closed_9 = next(j for j in FakeSession.journals if j.id == 9)
    assert closed_9.status == JournalStatus.closed


async def test_buy_delta_opens_a_new_lot_while_a_sell_stamp_is_outstanding(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Growing a lot under an unmatched-sell stamp would smuggle post-stamp
    shares past the chronology bound (mergewake r4578966217): the lot keeps
    its old created_at, so the sell's retry would consume shares bought after
    the sell. While a stamp is outstanding the delta opens a new lot.
    """
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    sell = _row(1, broker_order_id="0001", side="sell")
    buy = _row(2, broker_order_id="0002", side="buy")
    FakeService.rows = [sell, buy]
    FakeService.total = 2
    FakeSession.journals = [_journal(7, quantity="6", entry_price="70000")]

    def reader(*, sell_qty: int, buy_qty: int) -> FakeReader:
        return FakeReader(
            detail_pages={
                TODAY: [
                    _detail_payload(
                        _detail_row(
                            ord_no="0001",
                            cntr_qty=str(sell_qty),
                            ord_remnq="0",
                            cntr_uv="80000",
                        ),
                        _detail_row(
                            ord_no="0002",
                            cntr_qty=str(buy_qty),
                            ord_remnq=str(10 - buy_qty),
                            cntr_uv="70000",
                        ),
                    )
                ]
            }
        )

    # Sell outruns its lots → stamp; the buy's first delta opens lot L1.
    await _run(reader(sell_qty=10, buy_qty=4), dry_run=False, terminal_only=False)
    assert unmatched_sell_since(sell) is not None
    active = [j for j in FakeSession.journals if j.status == JournalStatus.active]
    assert len(active) == 1
    lot_before = active[0]
    assert lot_before.quantity == Decimal("4")

    # The buy's next delta must open a NEW lot, not grow the pre-stamp one.
    second = await _run(
        reader(sell_qty=10, buy_qty=6), dry_run=False, terminal_only=False
    )
    outcome = next(r for r in second["reconciled"] if r["ledger_id"] == 2)
    assert outcome["action"] == "booked_partial"
    assert outcome["journal"]["journal_created"] is True
    active = [j for j in FakeSession.journals if j.status == JournalStatus.active]
    new_lots = [j for j in active if j.id != lot_before.id]
    assert len(new_lots) == 1
    assert new_lots[0].quantity == Decimal("2")
    # The pre-stamp lot is untouched: no post-stamp shares inside the bound.
    assert lot_before.quantity == Decimal("4")


async def test_overlapping_full_runs_book_the_delta_once(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two overlapping full runs serialize on the lock; one delta is booked."""
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    run_lock = asyncio.Lock()
    acquisitions: list[int] = []

    @contextlib.asynccontextmanager
    async def serialized(session_factory: Any):
        async with run_lock:
            acquisitions.append(1)
            yield

    monkeypatch.setattr(kernel, "_hold_full_run_lock", serialized)

    first, second = await asyncio.gather(
        _run(_filled_reader(), dry_run=False, terminal_only=False),
        _run(_filled_reader(), dry_run=False, terminal_only=False),
    )

    assert acquisitions == [1, 1]
    deltas = sorted(
        outcome["delta_qty"]
        for result in (first, second)
        for outcome in result["reconciled"]
    )
    # The losing run sees the row already booked+journaled and out of scan.
    assert deltas == ["10"]
    assert len(FakeSession.journals) == 1
    booked = [
        write
        for write in _writes(fake_ledger)
        if write[0] == "record_fill" and write[2] != "noop_already_booked"
    ]
    assert len(booked) == 1


async def test_terminal_verdict_with_a_positive_fill_books_then_closes(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settled partial (4 of 10, expiry marker) is booked, then closed."""
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    result = await _run(_expired_partial_reader(), dry_run=False, terminal_only=False)

    outcome = result["reconciled"][0]
    assert outcome["verdict"] == "expired"
    assert outcome["filled_qty"] == 4
    assert outcome["fill_action"] == "booked_partial"
    assert outcome["action"] == "mark_expired"
    assert not outcome.get("requires_manual_review")
    # record_fill moved the row to ``partial`` first, so the close must go
    # through close_filled_as_terminal, not mark_terminal.
    assert (
        "close_filled",
        1,
        "expired",
        "broker_expiry_confirmed",
    ) in _writes(fake_ledger)
    assert not any(write[0] == "mark_terminal" for write in _writes(fake_ledger))


async def test_fill_carrying_rejection_is_booked_then_closed(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected verdict with a positive cumulative fill closes after booking.

    The classifier can emit ``rejected`` with a fill (settled partial, reject
    marker); that fill must be booked and the row closed, not left refused for
    ever (round 8 findings r4577789108/r4577789147/r4577667963).
    """
    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    result = await _run(_rejected_partial_reader(), dry_run=False, terminal_only=False)

    outcome = result["reconciled"][0]
    assert outcome["verdict"] == "rejected"
    assert outcome["filled_qty"] == 4
    assert outcome["fill_action"] == "booked_partial"
    assert outcome["action"] == "mark_rejected"
    assert (
        "close_filled",
        1,
        "rejected",
        "broker_reject_confirmed",
    ) in _writes(fake_ledger)
    assert not outcome.get("requires_manual_review")
    assert result["unresolved_count"] == 0


async def test_terminal_only_defers_a_settled_partial_instead_of_closing_it(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """terminal_only cannot book the fill, so the row must stay open.

    Closing it would take the row out of the open scan with 4 broker-filled
    shares never written to execution_ledger.
    """
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.rows = [_row(1, broker_order_id="0001")]
    FakeService.total = 1

    result = await _run(_expired_partial_reader(), dry_run=False, terminal_only=True)

    assert _writes(fake_ledger) == []
    outcome = result["reconciled"][0]
    assert outcome["verdict"] == "expired"
    assert outcome["filled_qty"] == 4
    assert outcome["action"] == "deferred_fill_booking"
    assert outcome["requires_session_reconcile"] is True
    assert result["unresolved_count"] >= 1


async def test_terminal_gate_off_refuses_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(TERMINAL_GATE_ENV, raising=False)

    class ExplodingSession:
        async def __aenter__(self):
            raise AssertionError("ledger must not be read with the gate off")

    class ExplodingReader(FakeReader):
        async def read_order_status(self, *, cont_yn=None, next_key=None):
            raise AssertionError("broker must not be read with the gate off")

    result = await kiwoom_mock_reconcile_orders_impl(
        dry_run=False,
        terminal_only=True,
        session_factory=ExplodingSession,
        reader=ExplodingReader(),
        now=NOW,
    )
    assert result["success"] is False
    assert result["error"] == "terminal_gate_disabled"
    assert result["scope"] == "terminal_only"


async def test_terminal_only_with_dry_run_is_refused(fake_ledger) -> None:
    with pytest.raises(ValueError):
        await _run(FakeReader(), dry_run=True, terminal_only=True)


async def test_broker_read_failure_is_unknown_with_gate_on(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.rows = [_row(1)]
    FakeService.total = 1
    result = await _run(FakeReader(fail=True), dry_run=False, terminal_only=True)
    assert result["success"] is True
    assert _writes(fake_ledger) == []
    row = result["reconciled"][0]
    assert row["verdict"] == "unknown"
    assert row["requires_manual_review"] is True
    assert row["action"] == "noop_no_evidence"
    assert row["reason"] == "order_status_unreadable"


async def test_reads_are_serial_and_spaced(fake_ledger) -> None:
    FakeService.rows = [
        _row(1, trading_day="20261114"),
        _row(2, trading_day=TODAY),
    ]
    FakeService.total = 2
    sleeps: list[float] = []
    reader = FakeReader(
        detail_pages={
            "20261114": [_detail_payload(_detail_row())],
            TODAY: [_detail_payload(_detail_row())],
        }
    )

    await _run(reader, sleeps=sleeps)

    # kt00009 once (today is among the days) + kt00007 per distinct day, 1.2 s apart.
    assert reader.calls == [
        ("status", None, None),
        ("detail:20261114", None, None),
        (f"detail:{TODAY}", None, None),
    ]
    assert sleeps == [1.2, 1.2]


async def test_paged_listing_is_followed(fake_ledger) -> None:
    FakeService.rows = [
        _row(1, broker_order_id="0001"),
        _row(2, broker_order_id="0002"),
    ]
    FakeService.total = 2
    page_one = _detail_payload(
        _detail_row(ord_no="0001", cntr_qty="10", ord_remnq="0", cntr_uv="70000")
    )
    page_one["continuation"] = _continuation("Y", "NEXT")
    page_two = _detail_payload(_detail_row(ord_no="0002"))
    reader = FakeReader(detail_pages={TODAY: [page_one, page_two]})

    result = await _run(reader)

    assert reader.calls[1:] == [
        (f"detail:{TODAY}", None, None),
        (f"detail:{TODAY}", "Y", "NEXT"),
    ]
    actions = {row["ledger_id"]: row["action"] for row in result["reconciled"]}
    assert actions[1] == "deferred_fill_booking"
    # The second page's row is seen, so row 2 is working, not "no_exact_row".
    assert actions[2] == "noop_pending"


async def test_page_cap_is_incomplete_evidence(fake_ledger) -> None:
    FakeService.rows = [_row(1)]
    FakeService.total = 1
    page = _detail_payload(_detail_row())
    page["continuation"] = _continuation("Y", "AGAIN")
    reader = FakeReader(detail_pages={TODAY: [page]})

    result = await _run(reader, max_pages=2)

    row = result["reconciled"][0]
    assert row["verdict"] == "unknown"
    assert row["reason"] == "order_detail_page_cap_reached"
    assert row["action"] == "noop_no_evidence"


async def test_uncertain_with_terminal_marker_is_not_promoted(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.rows = [_row(1, broker_order_id="0001", status="uncertain")]
    FakeService.total = 1
    reader = FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(ord_no="0001", ord_remnq="0", mdfy_cncl="취소")
                )
            ]
        }
    )

    result = await _run(reader, dry_run=False, terminal_only=True)

    assert _writes(fake_ledger) == []
    row = result["reconciled"][0]
    assert row["verdict"] == "unknown"
    assert row["reason"] == "uncertain_broker_terminal_evidence"
    assert result["unresolved_count"] >= 1


async def test_partial_row_is_not_closed_as_terminal(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.rows = [_row(1, broker_order_id="0001", status="partial", filled_qty=4)]
    FakeService.total = 1
    reader = FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(ord_no="0001", ord_remnq="0", mdfy_cncl="취소")
                )
            ]
        }
    )

    result = await _run(reader, dry_run=False, terminal_only=True)

    assert _writes(fake_ledger) == []
    row = result["reconciled"][0]
    assert row["verdict"] == "unknown"
    assert row["reason"] == "recorded_fill_contradicts_broker"


async def test_truncated_scan_reports_work_remaining(fake_ledger) -> None:
    FakeService.rows = [_row(1), _row(2)]
    FakeService.total = 2
    result = await _run(
        FakeReader(detail_pages={TODAY: [_detail_payload(_detail_row())]}), limit=1
    )
    assert result["candidate_scan"] == {
        "open_total": 2,
        "scanned": 1,
        "limit": 1,
        "truncated": True,
    }
    assert result["unresolved_count"] >= 1


async def test_no_candidates_returns_success(fake_ledger) -> None:
    result = await _run(FakeReader())
    assert result["success"] is True
    assert result["reconciled"] == []
    assert result["unresolved_count"] == 0


async def test_cancel_confirmation_row_closes_the_original_not_itself(
    fake_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hk 5419: 0159707 accepted, cancel confirmation row 0159729 (ori_ord 0159707)."""
    monkeypatch.setenv(TERMINAL_GATE_ENV, "true")
    FakeService.rows = [_row(1, broker_order_id="0159707")]
    FakeService.total = 1
    FakeService.cancels = {"0159707"}
    reader = FakeReader(
        status_pages=[_status_payload()],
        detail_pages={
            TODAY: [
                _detail_payload(
                    _detail_row(ord_no="0159707", ord_remnq="0"),
                    _detail_row(
                        ord_no="0159729",
                        ori_ord="0159707",
                        mdfy_cncl="취소확인",
                        ord_remnq="0",
                    ),
                )
            ]
        },
    )

    result = await _run(reader, dry_run=False, terminal_only=True)

    assert [r["broker_order_id"] for r in result["reconciled"]] == ["0159707"]
    assert result["reconciled"][0]["verdict"] == "cancelled"
    assert result["unresolved_count"] == 0
    writes = _writes(fake_ledger)
    assert [w[:3] for w in writes] == [("mark_terminal", 1, "cancelled")]


# --- hk 5642: the trade row's day --------------------------------------------


@pytest.mark.parametrize(
    ("text_day", "expected"),
    [
        ("20261116", date(2026, 11, 16)),
        # strptime alone would read these as the first of a month.
        ("202611", None),
        ("2026111", None),
        ("202611166", None),
        ("2026-11-16", None),
        ("20261340", None),
        ("", None),
        ("abcdefgh", None),
    ],
)
async def test_only_an_exact_eight_digit_day_is_a_trading_day(
    text_day: str, expected: date | None
) -> None:
    assert kernel._trading_day_date(text_day) == expected


async def test_a_refused_trade_row_is_flagged_for_review(
    monkeypatch: pytest.MonkeyPatch,
    fake_ledger: Any,
) -> None:
    from app.mcp_server.tooling import order_journal

    FakeSession.journals = []
    row = _row(1, status="partial", filled_qty=4, avg_fill_price=70000)
    FakeService.rows = [row]
    FakeService.total = 1
    booking = _fake_booking(row, action="booked_partial", delta=Decimal("4"))
    db = FakeSession()
    service = FakeService(db)

    async def _refused(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(order_journal, "_record_trade_for_fill", _refused)

    details = await kernel._journal_unjournaled(db, service, booking)

    assert details["trade_id"] is None
    assert details["trade_row_unrecorded"] == "trade_row_other_trading_day"
    assert "manual_review" not in details
    assert (
        row.last_reconcile_detail["trade_row_unrecorded"]
        == details["trade_row_unrecorded"]
    )
    assert journaled_progress(row)[0] == Decimal("4")


async def test_an_unreadable_day_writes_no_trade_row_and_flags_itself(
    monkeypatch: pytest.MonkeyPatch,
    fake_ledger: Any,
) -> None:
    from app.mcp_server.tooling import order_journal

    FakeSession.journals = []
    row = _row(1, status="partial", filled_qty=4, avg_fill_price=70000, trading_day="")
    FakeService.rows = [row]
    FakeService.total = 1
    booking = _fake_booking(row, action="booked_partial", delta=Decimal("4"))
    db = FakeSession()
    service = FakeService(db)

    async def _not_called(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a trade row must not be dated without a proven day")

    monkeypatch.setattr(order_journal, "_record_trade_for_fill", _not_called)

    details = await kernel._journal_unjournaled(db, service, booking)

    assert details["trade_id"] is None
    assert details["trade_row_unrecorded"] == "trade_row_day_unavailable"
    assert (
        row.last_reconcile_detail["trade_row_unrecorded"]
        == details["trade_row_unrecorded"]
    )
    assert journaled_progress(row)[0] == Decimal("4")


@pytest.mark.parametrize("recovery", [False, True])
async def test_trade_row_omission_flags_review_without_sell_shortfall(
    fake_ledger, monkeypatch: pytest.MonkeyPatch, recovery: bool
) -> None:
    from app.mcp_server.tooling import order_journal

    async def refused_trade(*args, **kwargs):
        return None

    for name in FULL_GATE_ENVS:
        monkeypatch.setenv(name, "true")
    monkeypatch.setattr(order_journal, "_record_trade_for_fill", refused_trade)
    row = _row(1)
    if recovery:
        row.status = "filled"
        row.filled_qty = Decimal("10")
        row.avg_fill_price = Decimal("70000")
        row.last_reconcile_detail = {"journaled_qty": "0"}
    FakeService.rows = [row]
    FakeService.total = 1

    result = await _run(
        _partial_reader(quantity=10, average_price=70000),
        dry_run=False,
        terminal_only=False,
    )

    outcome = result["reconciled"][0]
    assert outcome["action"] == ("journaled" if recovery else "booked_filled")
    assert outcome["requires_manual_review"] is True
    assert outcome["journal"]["trade_row_unrecorded"] == "trade_row_other_trading_day"
    assert journaled_progress(row)[0] == Decimal("10")


async def test_trade_row_marker_survives_sell_recovery_and_terminal_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row(1, status="partial", side="sell", filled_qty=4, avg_fill_price=70000)
    row.reconcile_attempts = 0
    service = KiwoomMockOrderLedgerService(FakeSession())

    async def lock_row(ledger_id, **kwargs):
        assert ledger_id == row.id
        return row

    monkeypatch.setattr(service, "_lock_row", lock_row)
    await service.record_journal_progress(
        ledger_id=row.id,
        journaled_qty=Decimal("2"),
        manual_review_reason="unmatched_sell_quantity:2",
        trade_row_reason="trade_row_other_trading_day",
    )
    assert unmatched_sell_since(row) is not None
    await service.record_journal_progress(
        ledger_id=row.id,
        journaled_qty=Decimal("4"),
    )
    assert unmatched_sell_since(row) is None
    assert "journal_manual_review" not in row.last_reconcile_detail
    await service.record_journal_progress(
        ledger_id=row.id, trade_row_reason="trade_row_day_unavailable"
    )
    await service.close_filled_as_terminal(
        ledger_id=row.id,
        status="cancelled",
        reason="broker_cancel_confirmed",
        filled_quantity=4,
    )
    assert (
        row.last_reconcile_detail["trade_row_unrecorded"]
        == "trade_row_other_trading_day"
    )


async def test_scoped_kr_preview_shares_the_broker_listings(fake_ledger) -> None:
    FakeService.rows = [
        _row(1, broker_order_id="0001"),
        _row(2, broker_order_id="0002"),
        _row(3, broker_order_id="0003"),
    ]
    FakeService.total = 3
    reader = FakeReader(
        detail_pages={
            TODAY: [
                _detail_payload(_detail_row(ord_no="0002"), _detail_row(ord_no="0003")),
            ]
        }
    )
    result = await kiwoom_mock_reconcile_orders_impl(
        dry_run=True,
        limit=2,
        preview_client_order_ids={"kwoomm-2", "kwoomm-3"},
        session_factory=FakeSession,
        reader=reader,
        sleep=lambda _seconds: _no_sleep(),
        now=NOW,
    )
    assert result["success"]
    assert {row["client_order_id"] for row in result["reconciled"]} == {
        "kwoomm-2",
        "kwoomm-3",
    }
    assert [endpoint for endpoint, _, _ in reader.calls] == [
        "status",
        f"detail:{TODAY}",
    ]


async def _no_sleep() -> None:
    pass
