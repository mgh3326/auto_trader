"""CI-only PostgreSQL contract for the KRX short-selling table (hk 7302).

The table is insert-only and the triggers forbid DELETE, so every test derives a
fresh session date and symbols; earlier runs can never collide with these keys.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.krx_short_daily.parse import parse_short_payload
from app.services.krx_short_daily.store import insert_short_daily

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "krx_short_daily"
    / "synthetic_kospi.json"
)


def _unique_session() -> date:
    return date(2090, 1, 1) + timedelta(days=int(uuid4().hex[:6], 16) % 3000)


def _rows(session_date: date, symbol_a: str, symbol_b: str) -> list[dict]:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload["OutBlock_1"][0]["ISU_CD"] = symbol_a
    payload["OutBlock_1"][1]["ISU_CD"] = symbol_b
    # keep only the two rows whose codes were just set, so the fixture's own duplicate is out
    payload["OutBlock_1"] = payload["OutBlock_1"][:2]
    return parse_short_payload(payload, market="kospi", session_date=session_date).rows


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_inserts_zero_rows_and_keeps_the_first_observation(
    db_session,
) -> None:
    session_date = _unique_session()
    first_at = datetime(2091, 1, 2, 8, 30, tzinfo=UTC)
    rows = _rows(session_date, "901001", "901002")

    assert (
        await insert_short_daily(db_session, rows=rows, first_received_at=first_at) == 2
    )
    await db_session.commit()

    later = first_at + timedelta(days=1)
    assert await insert_short_daily(db_session, rows=rows, first_received_at=later) == 0
    await db_session.commit()

    stored = (
        await db_session.execute(
            text(
                "SELECT first_received_at FROM public.krx_short_daily "
                "WHERE symbol = '901001' AND session_date = :d"
            ),
            {"d": session_date},
        )
    ).scalar_one()
    assert stored == first_at


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_and_delete_are_refused_by_the_triggers(db_session) -> None:
    session_date = _unique_session()
    rows = _rows(session_date, "902001", "902002")
    await insert_short_daily(
        db_session, rows=rows, first_received_at=datetime(2091, 1, 2, tzinfo=UTC)
    )
    await db_session.commit()

    with pytest.raises(DBAPIError):
        await db_session.execute(
            text("UPDATE public.krx_short_daily SET name = 'x' WHERE symbol = '902001'")
        )
    await db_session.rollback()
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text("DELETE FROM public.krx_short_daily WHERE symbol = '902001'")
        )
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_lowercase_or_short_symbol_violates_the_check(db_session) -> None:
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                "INSERT INTO public.krx_short_daily (symbol, session_date, market, source, "
                "field_reasons, first_received_at) VALUES ('9000a1', :d, 'kospi', 'x', "
                "'{}'::jsonb, now())"
            ),
            {"d": _unique_session()},
        )
    await db_session.rollback()
