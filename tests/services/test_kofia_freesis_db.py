"""CI-only PostgreSQL contracts for the KOFIA FreeSIS daily tables (hk 8200).

The tables are insert-only and the triggers forbid DELETE and TRUNCATE, so every test
uses dates from a far-future window: earlier runs can never collide.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.kofia_freesis.parse import decode_body, parse_rows
from app.services.kofia_freesis.series import (
    ALL_SERIES,
    CREDIT_BALANCE,
    MARKET_FUNDS,
    SECURITIES_LENDING,
)
from app.services.kofia_freesis.store import insert_rows
from tests.test_kofia_freesis_cli import FIXTURE_BY_SERIES, FIXTURES

FIRST = datetime(2090, 1, 5, 1, 0, tzinfo=UTC)
LATER = datetime(2090, 1, 6, 1, 0, tzinfo=UTC)


def _shift_days() -> int:
    """Move fixture dates into a private far-future window for this run."""
    return (date(2090, 1, 1) - date(2030, 1, 1)).days + int(uuid4().hex[:6], 16) % 3000


def _rows(spec, received: datetime, shift: int):
    payload = decode_body((FIXTURES / FIXTURE_BY_SERIES[spec.name]).read_bytes())
    parsed = parse_rows(spec, payload, received_at=received)
    for row in parsed.rows:
        row["trade_date"] = row["trade_date"] + timedelta(days=shift)
    return parsed.rows


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("spec", list(ALL_SERIES.values()), ids=list(ALL_SERIES))
async def test_rerun_inserts_zero_rows_and_keeps_the_first_receipt(
    db_session, spec
) -> None:
    shift = _shift_days()
    first = _rows(spec, FIRST, shift)
    assert await insert_rows(db_session, spec, first) == len(first)
    assert await insert_rows(db_session, spec, _rows(spec, LATER, shift)) == 0
    stored = (
        (
            await db_session.execute(
                text(
                    f"SELECT DISTINCT first_received_at FROM {spec.table} "
                    "WHERE trade_date = ANY(:dates)"
                ),
                {"dates": [row["trade_date"] for row in first]},
            )
        )
        .scalars()
        .all()
    )
    assert stored == [FIRST]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_values_round_trip_as_exact_decimals_with_null_reasons(
    db_session,
) -> None:
    shift = _shift_days()
    rows = _rows(MARKET_FUNDS, FIRST, shift)
    rows[0]["rp_balance_krw"] = None
    rows[0]["null_reasons"] = {"rp_balance_krw": "provider_null"}
    await insert_rows(db_session, MARKET_FUNDS, rows)
    got = (
        await db_session.execute(
            text(
                "SELECT investor_deposit_krw, forced_liquidation_ratio_pct, "
                "rp_balance_krw, null_reasons FROM kofia_market_funds_daily "
                "WHERE trade_date = :d"
            ),
            {"d": rows[0]["trade_date"]},
        )
    ).one()
    assert got.investor_deposit_krw == Decimal("50000000000001")
    assert got.forced_liquidation_ratio_pct == Decimal("0.3")
    assert got.rp_balance_krw is None
    assert got.null_reasons == {"rp_balance_krw": "provider_null"}


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec", [MARKET_FUNDS, CREDIT_BALANCE, SECURITIES_LENDING], ids=lambda s: s.name
)
async def test_update_and_delete_are_rejected_for_every_role(db_session, spec) -> None:
    shift = _shift_days()
    rows = _rows(spec, FIRST, shift)
    await insert_rows(db_session, spec, rows)
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(f"UPDATE {spec.table} SET source = 'x' WHERE trade_date = :d"),
            {"d": rows[0]["trade_date"]},
        )
    await db_session.rollback()
    # The rollback discarded the rows; insert them again so the DELETE has rows to match.
    await insert_rows(db_session, spec, rows)
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(f"DELETE FROM {spec.table} WHERE trade_date = :d"),
            {"d": rows[0]["trade_date"]},
        )
    await db_session.rollback()
