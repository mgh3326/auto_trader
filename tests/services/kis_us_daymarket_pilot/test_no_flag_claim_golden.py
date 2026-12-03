"""Without --level-plan-id the P6 buy claim payload is the pre-hk-8213 shape."""

from datetime import datetime
from decimal import Decimal

import pytest

from app.services.kis_us_daymarket_pilot import runner
from app.services.kis_us_daymarket_pilot.limits import GATE
from app.services.kis_us_daymarket_pilot.session import KST

from .fakes import (
    WINDOW,
    Clock,
    FakeBroker,
    book,
    filled_state,
    memory_journal,
    open_state,
    window_loader,
)

START = datetime(2026, 11, 30, 11, 0, tzinfo=KST)


@pytest.mark.asyncio
async def test_no_flag_buy_claim_payload_is_byte_identical(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    journal, storage = memory_journal()
    clock = Clock(START)
    broker = FakeBroker(
        books=[book()],
        states={
            "0000000001": [open_state(), filled_state("181.15")],
            "0000000002": [filled_state("181.25", side="sell")],
        },
    )
    broker.clock = clock
    await runner.run_once(
        journal,
        symbol="NVDA",
        confirm=True,
        broker=broker,
        clock=clock,
        sleep=clock.sleep,
        window_loader=window_loader,
    )
    buy_claim = next(
        e.payload for e in storage.rows if e.kind == "claim" and "-buy-" in e.signal_id
    )
    assert buy_claim == {
        "account_ref": "a" * 64,
        "symbol": "NVDA",
        "exchange": "NASD",
        "side": "buy",
        "price": "181.15",
        "quantity": 1,
        "session": "us_day_market",
        "book": runner._book_payload(book()),
        "entry_signal_id": None,
        "entry_price": None,
        "window_closes": WINDOW.closes.isoformat(),
    } | {
        # hk 8217: floor(1,500 / 181.15) whole shares; no other key changed.
        "quantity": 8,
    }
    assert Decimal(buy_claim["price"]) == Decimal("181.15")
