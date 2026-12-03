"""Shared fakes for the P6 pilot tests: an in-memory journal and a broker."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.services.brokers.kis.overseas_daytime import (
    DaytimeBook,
    DaytimeSendResult,
    parse_asking_price,
)
from app.services.kis_us_daymarket_pilot.broker import (
    OrderState,
    SendAttempt,
    order_state_from_row,
)
from app.services.kis_us_daymarket_pilot.journal import (
    EntryBlock,
    PilotEvent,
    PilotJournal,
)
from app.services.kis_us_daymarket_pilot.session import KST, DayMarketWindow

FIXTURE = json.loads(
    (Path(__file__).parents[2] / "fixtures" / "kis_us_daymarket_pilot.json").read_text()
)
ACCOUNT_REF = "a" * 64
OPENS = datetime(2026, 11, 30, 10, 0, tzinfo=KST)
WINDOW = DayMarketWindow(opens=OPENS, closes=datetime(2026, 11, 30, 17, 30, tzinfo=KST))


class _MemoryTx:
    def __init__(self, rows: list[PilotEvent], blocks: list[EntryBlock]) -> None:
        self._rows = rows
        self._blocks = blocks

    async def write_entry_block(self, block: EntryBlock) -> None:
        payload = json.loads(json.dumps(block.payload, allow_nan=False))
        self._blocks.append(
            EntryBlock(block.signal_id, block.at, block.symbol, block.reason, payload)
        )

    async def read(self) -> tuple[PilotEvent, ...]:
        return tuple(self._rows)

    async def write(self, event: PilotEvent) -> None:
        # Mirror the partial unique index and the JSON round trip.
        if event.kind in {"claim", "cancel_claim", "kill"} and any(
            row.signal_id == event.signal_id and row.kind == event.kind
            for row in self._rows
        ):
            raise RuntimeError("unique violation")
        payload = json.loads(json.dumps(event.payload, allow_nan=False))
        self._rows.append(PilotEvent(event.signal_id, event.kind, event.at, payload))


class MemoryStorage:
    def __init__(self) -> None:
        self.rows: list[PilotEvent] = []
        # review.kis_us_daymarket_pilot_entry_blocks (never read by the journal)
        self.entry_blocks: list[EntryBlock] = []
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def locked(self):
        async with self._lock:
            yield _MemoryTx(self.rows, self.entry_blocks)


def memory_journal() -> tuple[PilotJournal, MemoryStorage]:
    storage = MemoryStorage()
    return PilotJournal(storage), storage


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def book(bid: str = "181.15", ask: str = "181.25", last: str = "181.20") -> DaytimeBook:
    parsed = parse_asking_price(FIXTURE["asking_price"])
    return DaytimeBook(
        bid=Decimal(bid),
        ask=Decimal(ask),
        bid_size=parsed.bid_size,
        ask_size=parsed.ask_size,
        last=Decimal(last),
        provider_date=parsed.provider_date,
        provider_time=parsed.provider_time,
    )


def accepted(order_no: str) -> SendAttempt:
    raw = FIXTURE["order_accepted"]
    return SendAttempt(
        "accepted",
        DaytimeSendResult(
            "accepted",
            order_no=order_no,
            branch_no=raw["output"]["KRX_FWDG_ORD_ORGNO"],
            order_time=raw["output"]["ORD_TMD"],
            msg_cd=raw["msg_cd"],
            message=raw["msg1"],
        ),
    )


def filled_state(price: str, side: str = "buy") -> OrderState:
    row = dict(FIXTURE["ccnl_row_filled_buy"])
    row.update(ft_ccld_unpr3=price, ft_ord_unpr3=price)
    if side == "sell":
        row.update(sll_buy_dvsn_cd="01")
    return order_state_from_row(row)


def open_state() -> OrderState:
    return order_state_from_row(dict(FIXTURE["ccnl_row_open_buy"]))


def cancelled_state() -> OrderState:
    row = dict(FIXTURE["ccnl_row_open_buy"])
    row.update(nccs_qty="0", cncl_yn="Y")
    return order_state_from_row(row)


@dataclass
class FakeBroker:
    books: list[DaytimeBook] = field(default_factory=lambda: [book()])
    submits: list[str] = field(default_factory=lambda: ["accepted"])
    states: dict[str, list[OrderState | None]] = field(default_factory=dict)
    average: Decimal | None = Decimal("170")
    usd: Decimal | None = Decimal("2000")
    held: Decimal | Exception = Decimal(0)
    held_by_symbol: dict[str, Decimal] = field(default_factory=dict)
    book_reads: list[str] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)
    cancels: list[dict[str, Any]] = field(default_factory=list)
    ledger: list[dict[str, Any]] = field(default_factory=list)
    clock: Clock | None = None
    fill_quantity: int | None = None
    _order_seq: int = 0

    def account_reference(self) -> str:
        return ACCOUNT_REF

    async def exchange(self, symbol: str) -> str:
        return "NASD"

    async def book(self, symbol: str, exchange: str) -> DaytimeBook:
        self.book_reads.append(symbol)
        return self.books[0] if len(self.books) == 1 else self.books.pop(0)

    async def submit(self, *, side, symbol, exchange, price, quantity, before_send):
        await before_send()
        self.sent.append(
            {"side": side, "symbol": symbol, "price": price, "quantity": quantity}
        )
        status = self.submits.pop(0) if self.submits else "accepted"
        if status == "accepted":
            self._order_seq += 1
            return accepted(f"000000{self._order_seq:04d}")
        if status == "rejected":
            return SendAttempt("rejected", None, "RuntimeError")
        return SendAttempt("unknown", None, "TimeoutError")

    async def cancel(self, *, order_no, symbol, exchange, quantity, before_send):
        await before_send()
        self.cancels.append(
            {"order_no": order_no, "symbol": symbol, "quantity": quantity}
        )
        return SendAttempt(
            "accepted", DaytimeSendResult("accepted", order_no=f"C{order_no}")
        )

    async def order_state(
        self, *, order_no, symbol, branch_no, claimed_at, side, quantity, price
    ):
        queue = self.states.get(order_no, [None])
        state = queue[0] if len(queue) == 1 else queue.pop(0)
        if state is not None and state.status == "filled":
            # The broker fills what was ordered, unless a test forces otherwise.
            filled = quantity if self.fill_quantity is None else self.fill_quantity
            state = replace(state, filled_qty=filled)
        return state

    async def average_price(self, symbol: str) -> Decimal | None:
        return self.average

    async def usd_orderable(self) -> Decimal | None:
        return self.usd

    async def held_quantity(self, symbol: str) -> Decimal:
        if isinstance(self.held, Exception):
            raise self.held
        return self.held_by_symbol.get(symbol, self.held)

    async def record_ledger(self, **kwargs: Any) -> int:
        self.ledger.append(kwargs)
        return len(self.ledger)


async def window_loader(now: datetime) -> DayMarketWindow:
    return WINDOW
