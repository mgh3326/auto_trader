"""CI-only PostgreSQL contracts for the KRX short-balance table (hk 7347).

The table is insert-only and the triggers forbid DELETE and TRUNCATE, so every test
uses a fresh symbol and a far-future trade-date window: runs can never collide.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.krx_short_balance.reader import read_visible_balance
from app.services.krx_short_balance.store import insert_rows

STAMP = datetime(2030, 1, 3, 0, 0, tzinfo=UTC)
RECEIVED = datetime(2030, 1, 3, 9, 0, tzinfo=UTC)
SOURCE_HASH = "a" * 64


def _fresh_symbol() -> str:
    return uuid4().hex[:6].upper()


def _window() -> date:
    return date(2090, 1, 1) + timedelta(days=int(uuid4().hex[:6], 16) % 3000)


def _row(
    symbol: str, trade_date: date, available_at: datetime, qty: str = "10"
) -> dict:
    return {
        "trade_date": trade_date,
        "market": "KOSPI",
        "symbol": symbol,
        "balance_quantity": Decimal(qty),
        "listed_shares": Decimal("1000"),
        "balance_amount": Decimal("2000"),
        "market_cap": Decimal("3000"),
        "balance_ratio_pct": Decimal("0.25"),
        "available_at": available_at,
        "available_at_basis": "inferred_t_plus_2_sessions",
        "backfilled": True,
        "source": "krx_mdcstat30501_operator_extract",
        "source_sha256": SOURCE_HASH,
        "first_received_at": RECEIVED,
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_inserts_zero_rows_and_keeps_the_first_receipt(db_session) -> None:
    symbol, day = _fresh_symbol(), _window()
    rows = [_row(symbol, day, STAMP)]

    assert await insert_rows(db_session, rows) == 1
    later = [dict(rows[0], first_received_at=RECEIVED + timedelta(days=1))]
    assert await insert_rows(db_session, later) == 0

    kept = (
        await db_session.execute(
            text(
                "SELECT first_received_at FROM kr_krx_short_balance_daily "
                "WHERE symbol = :s"
            ),
            {"s": symbol},
        )
    ).scalar_one()
    assert kept == RECEIVED


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reader_hides_a_row_until_its_available_at(db_session) -> None:
    symbol, day = _fresh_symbol(), _window()
    await insert_rows(db_session, [_row(symbol, day, STAMP, qty="77")])

    before = await read_visible_balance(
        db_session, symbol, STAMP - timedelta(seconds=1)
    )
    after = await read_visible_balance(db_session, symbol, STAMP + timedelta(hours=1))

    assert before is None
    assert after is not None
    assert after.balance_quantity == "77"
    assert after.trade_date == day


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_and_delete_are_rejected_for_every_role(db_session) -> None:
    symbol, day = _fresh_symbol(), _window()
    await insert_rows(db_session, [_row(symbol, day, STAMP)])

    # pytest.raises is outside begin_nested: the savepoint must roll back before
    # the error is handled, otherwise its RELEASE runs on an aborted transaction.
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text(
                    "UPDATE kr_krx_short_balance_daily SET balance_quantity = 0 "
                    "WHERE symbol = :s"
                ),
                {"s": symbol},
            )
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("DELETE FROM kr_krx_short_balance_daily WHERE symbol = :s"),
                {"s": symbol},
            )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_checks_refuse_a_bad_symbol_basis_or_hash(db_session) -> None:
    day = _window()
    bad_cases = [
        {"symbol": "12345"},
        {"available_at_basis": "measured"},
        {"source_sha256": "XYZ"},
        {"market": "NASDAQ"},
    ]
    for override in bad_cases:
        row = _row(_fresh_symbol(), day, STAMP)
        row.update(override)
        with pytest.raises(DBAPIError):
            async with db_session.begin_nested():
                await insert_rows(db_session, [row])
