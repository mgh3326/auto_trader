"""CI-only PostgreSQL contracts for the KR short/lending/credit tables (hk 7288).

The tables are insert-only and the triggers forbid DELETE and TRUNCATE, so every test
uses a fresh symbol and dates from a far-future window: earlier runs can never collide.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.brokers.toss.dto import (
    parse_credit_trades_page,
    parse_securities_lending_page,
    parse_short_selling_page,
)
from app.services.kr_short_credit.reader import read_latest_short_credit
from app.services.kr_short_credit.rows import build_symbol_rows
from app.services.kr_short_credit.store import insert_symbol_rows
from tests.services.test_kr_short_credit_collect import FIXTURES

FIRST = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
LATER = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def _fresh_symbol() -> str:
    return uuid4().hex[:6].upper()


def _window() -> date:
    return date(2090, 1, 1) + timedelta(days=int(uuid4().hex[:6], 16) % 3000)


def _rows(symbol: str, received: datetime):
    base = json.loads((FIXTURES / "short_selling_page1.json").read_text())
    short = parse_short_selling_page(base)
    lending = parse_securities_lending_page(
        json.loads((FIXTURES / "securities_lending_page1.json").read_text())
    )
    credit = parse_credit_trades_page(
        json.loads((FIXTURES / "credit_trades_page1.json").read_text())
    )
    return build_symbol_rows(
        symbol=symbol,
        short_selling=short.records,
        securities_lending=lending.records,
        credit_trades=credit.records,
        received_at={
            "short_selling": received,
            "securities_lending": received,
            "credit_trades": received,
        },
    )


def _shift(rows, days: int):
    """Move every row's provider date forward so this run owns its own keys."""
    for table in (rows.short_selling, rows.securities_lending, rows.credit_trades):
        for row in table:
            row["trade_date"] = row["trade_date"] + timedelta(days=days)
    return rows


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_inserts_zero_rows_and_keeps_the_first_receipt(db_session) -> None:
    symbol = _fresh_symbol()
    shift = (_window() - date(2026, 7, 14)).days
    first = _shift(_rows(symbol, FIRST), shift)
    counts = await insert_symbol_rows(db_session, first)
    assert counts == {
        "kr_short_selling_daily": 2,
        "kr_securities_lending_daily": 1,
        "kr_credit_trades_daily": 4,
    }
    again = _shift(_rows(symbol, LATER), shift)
    assert await insert_symbol_rows(db_session, again) == {
        "kr_short_selling_daily": 0,
        "kr_securities_lending_daily": 0,
        "kr_credit_trades_daily": 0,
    }
    stored = (
        (
            await db_session.execute(
                text(
                    "SELECT DISTINCT first_received_at FROM kr_short_selling_daily "
                    "WHERE symbol = :s"
                ),
                {"s": symbol},
            )
        )
        .scalars()
        .all()
    )
    assert stored == [FIRST]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reader_returns_latest_values_and_their_dates(db_session) -> None:
    symbol = _fresh_symbol()
    shift = (_window() - date(2026, 7, 14)).days
    await insert_symbol_rows(db_session, _shift(_rows(symbol, FIRST), shift))
    latest = await read_latest_short_credit(db_session, symbol)
    short = latest["short_selling"]
    assert short is not None
    assert short.trade_date == date(2026, 7, 16) + timedelta(days=shift)
    assert short.values["short_selling_volume"] == "512300"
    assert short.values["short_selling_amount"] == "41250000000"
    assert latest["credit_stock_loan"].null_reasons == {
        "return_quantity": "provider_null"
    }
    unknown = await read_latest_short_credit(db_session, _fresh_symbol())
    assert all(value is None for value in unknown.values())


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_and_delete_are_rejected_for_every_role(db_session) -> None:
    symbol = _fresh_symbol()
    shift = (_window() - date(2026, 7, 14)).days
    await insert_symbol_rows(db_session, _shift(_rows(symbol, FIRST), shift))
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(
                "UPDATE kr_securities_lending_daily SET source = 'x' WHERE symbol = :s"
            ),
            {"s": symbol},
        )
    await db_session.rollback()
    # The rollback above discarded the rows; insert them again so the DELETE has rows to match.
    await insert_symbol_rows(db_session, _shift(_rows(symbol, FIRST), shift))
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text("DELETE FROM kr_credit_trades_daily WHERE symbol = :s"), {"s": symbol}
        )
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_symbol_and_series_checks_refuse_bad_keys(db_session) -> None:
    base = {
        "trade_date": date(2090, 1, 2),
        "provider_updated_at": FIRST,
        "source": "toss_openapi",
        "first_received_at": FIRST,
    }
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                "INSERT INTO kr_securities_lending_daily (symbol, trade_date, "
                "provider_updated_at, execution_quantity, repayment_quantity, "
                "balance_quantity, balance_amount, source, first_received_at) "
                "VALUES ('abc', :trade_date, :provider_updated_at, 1, 1, 1, 1, "
                ":source, :first_received_at)"
            ),
            base,
        )
    await db_session.rollback()
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                "INSERT INTO kr_credit_trades_daily (symbol, trade_date, series, "
                "provider_updated_at, null_reasons, source, first_received_at) "
                "VALUES ('005930', :trade_date, 'other', :provider_updated_at, "
                "'{}'::jsonb, :source, :first_received_at)"
            ),
            base,
        )
    await db_session.rollback()
