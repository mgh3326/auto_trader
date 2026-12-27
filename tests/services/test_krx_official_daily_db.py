"""CI-only PostgreSQL contracts for the KRX official daily table (hk 6586).

The table is insert-only and the triggers forbid DELETE, so every test uses a
session date and symbols derived from a fresh UUID; rows from earlier runs can
never collide with this test's keys.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.krx_official_daily.parse import parse_daily_payload
from app.services.krx_official_daily.reader import read_zero_volume_fact
from app.services.krx_official_daily.store import insert_official_daily

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "krx_official_daily"
    / "stk_bydd_trd_captured_20261125.json"
)


def _unique_session() -> date:
    return date(2090, 1, 1) + timedelta(days=int(uuid4().hex[:6], 16) % 3000)


def _rows(session_date: date, symbol_a: str, symbol_b: str) -> list[dict]:
    payload = json.loads(FIXTURE.read_text())
    stamped = json.loads(
        json.dumps(payload).replace("20261125", session_date.strftime("%Y%m%d"))
    )
    stamped["OutBlock_1"][0]["ISU_CD"] = symbol_a
    stamped["OutBlock_1"][1]["ISU_CD"] = symbol_b
    return parse_daily_payload(stamped, market="kospi", session_date=session_date).rows


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rerun_inserts_zero_rows_and_keeps_the_first_observation(
    db_session,
) -> None:
    session_date = _unique_session()
    symbol_a, symbol_b = "901001", "901002"
    first_at = datetime(2091, 1, 2, 8, 30, tzinfo=UTC)
    rows = _rows(session_date, symbol_a, symbol_b)

    first = await insert_official_daily(
        db_session, rows=rows, first_received_at=first_at
    )
    await db_session.commit()
    assert first == len(rows) == 3  # the captured KOSPI sample has three rows

    # Change only non-NULL prices so incomplete facts still exercise duplicate handling.
    changed = [
        dict(row, close_price=row["close_price"] + 1)
        if row["close_price"] is not None
        else dict(row)
        for row in rows
    ]
    later_at = first_at + timedelta(hours=5)
    second = await insert_official_daily(
        db_session, rows=changed, first_received_at=later_at
    )
    await db_session.commit()
    assert second == 0

    stored = (
        await db_session.execute(
            text(
                "SELECT close_price, first_received_at, full_day_zero_volume, field_reasons "
                "FROM public.krx_official_daily WHERE symbol = :symbol "
                "AND session_date = :session_date"
            ),
            {"symbol": symbol_a, "session_date": session_date},
        )
    ).one()
    assert float(stored.close_price) == float(rows[0]["close_price"])
    assert stored.first_received_at == first_at
    assert stored.full_day_zero_volume is False
    assert stored.field_reasons == {}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_delete_and_truncate_are_rejected_for_every_role(
    db_session,
) -> None:
    session_date = _unique_session()
    symbol = "902001"
    rows = _rows(session_date, symbol, "902002")
    await insert_official_daily(
        db_session, rows=rows, first_received_at=datetime(2091, 1, 2, tzinfo=UTC)
    )
    await db_session.commit()

    statements = (
        "UPDATE public.krx_official_daily SET name = 'x' WHERE symbol = :symbol",
        "DELETE FROM public.krx_official_daily WHERE symbol = :symbol",
        "TRUNCATE public.krx_official_daily",
    )
    for statement in statements:
        with pytest.raises(DBAPIError) as excinfo:
            async with db_session.begin_nested():
                await db_session.execute(text(statement), {"symbol": symbol})
        assert "restrict_violation" in str(excinfo.value) or "insert-only" in str(
            excinfo.value
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_check_constraints_refuse_bad_symbol_market_and_zero_volume_mismatch(
    db_session,
) -> None:
    session_date = _unique_session()
    base = _rows(session_date, "903001", "903002")[0]
    bad_cases = (
        {**base, "symbol": "abc001"},  # lower-case letters are not a KRX short code
        {**base, "symbol": "ABC01"},  # five characters
        {**base, "symbol": "903003", "market": "KOSPI"},
        {**base, "symbol": "903004", "full_day_zero_volume": True, "volume": 5},
        # NULL flag with a present volume: the old CHECK evaluated to NULL and passed.
        {**base, "symbol": "903005", "volume": 0, "full_day_zero_volume": None},
    )
    for bad in bad_cases:
        with pytest.raises(IntegrityError):
            async with db_session.begin_nested():
                await insert_official_daily(
                    db_session,
                    rows=[bad],
                    first_received_at=datetime(2091, 1, 2, tzinfo=UTC),
                )
        await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_alphanumeric_short_code_is_stored_and_read_back(db_session) -> None:
    # Synthetic row (fixtures/krx_official_daily/stk_bydd_trd_synthetic_alnum_20261125.json).
    session_date = _unique_session()
    payload = json.loads(
        (FIXTURE.parent / "stk_bydd_trd_synthetic_alnum_20261125.json").read_text()
    )
    stamped = json.loads(
        json.dumps(payload).replace("20261125", session_date.strftime("%Y%m%d"))
    )
    rows = parse_daily_payload(stamped, market="kospi", session_date=session_date).rows
    assert [row["symbol"] for row in rows] == ["0256C0"]

    inserted = await insert_official_daily(
        db_session,
        rows=rows,
        first_received_at=datetime(2091, 1, 2, 8, 30, tzinfo=UTC),
    )
    await db_session.commit()
    assert inserted == 1

    fact = await read_zero_volume_fact(
        db_session, symbol="0256C0", session_date=session_date
    )
    assert fact["state"] == "traded"
    assert fact["source"] == "krx_openapi"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_overlong_symbol_is_refused_by_the_column_length_not_the_check(
    db_session,
) -> None:
    # VARCHAR(6) rejects a 9-character value (SQLSTATE 22001) before the CHECK runs.
    base = _rows(_unique_session(), "905001", "905002")[0]
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await insert_official_daily(
                db_session,
                rows=[{**base, "symbol": "KR7905001"}],
                first_received_at=datetime(2091, 1, 2, tzinfo=UTC),
            )
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_reader_returns_the_zero_volume_fact_with_its_date(db_session) -> None:
    session_date = _unique_session()
    rows = _rows(session_date, "904001", "904002")
    await insert_official_daily(
        db_session, rows=rows, first_received_at=datetime(2091, 1, 2, tzinfo=UTC)
    )
    await db_session.commit()

    fact = await read_zero_volume_fact(
        db_session, symbol="904001", session_date=session_date
    )
    assert fact["state"] == "traded"
    assert fact["session_date"] == session_date.isoformat()
    assert fact["is_halt_confirmation"] is False

    absent = await read_zero_volume_fact(
        db_session, symbol="904999", session_date=session_date
    )
    assert absent["state"] == "unknown"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_recent_sessions_commit_rows_and_evidence_independently(
    db_session, monkeypatch, capsys
):
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy import select

    from app.models.krx_official_daily import (
        KRXOfficialDaily,
        KRXOfficialDailyMarketCompletion,
    )
    from app.services.krx_official_daily import collector
    from app.services.krx_official_daily.reader import received_sessions
    from scripts import collect_krx_official_daily as cli

    # Completion keys are market-wide. Avoid evidence from prior persistent runs.
    used = set(
        await db_session.scalars(select(KRXOfficialDailyMarketCompletion.session_date))
    )
    days = []
    for offset in range(3000):
        day = date(2090, 1, 1) + timedelta(days=offset)
        if day not in used:
            days.append(day)
            if len(days) == 3:
                break
    assert len(days) == 3
    received = datetime(2100, 1, 1, tzinfo=UTC)
    symbols = [uuid4().hex[:6].upper() for _ in cli.MARKETS]

    async def fetch(market, day):
        row = {
            "BAS_DD": day.strftime("%Y%m%d"),
            "ISU_CD": symbols[cli.MARKETS.index(market)],
        }
        return {"OutBlock_1": [row, row]}  # A rejected duplicate still proves receipt.

    async def collect(**kwargs):
        return await collector.collect_official_daily(**kwargs, now=received)

    write = collector.insert_market_completions

    async def fail_middle(session, **kwargs):
        if kwargs["session_date"] == days[1]:
            raise RuntimeError("after official rows and before completion")
        return await write(session, **kwargs)

    monkeypatch.setenv(cli.KEY_ENV, "fake")
    monkeypatch.setattr(cli, "trading_sessions_in_range", lambda *_: days)
    monkeypatch.setattr(
        cli, "KrxOpenApiClient", MagicMock(return_value=MagicMock(fetch_daily=fetch))
    )
    monkeypatch.setattr(cli, "collect_official_daily", collect)
    monkeypatch.setattr(collector, "insert_market_completions", fail_middle)
    monkeypatch.setattr(cli, "_reconcile_daily_candles", AsyncMock(return_value={}))
    monkeypatch.setattr(cli, "refresh_sector_strength_daily", AsyncMock())

    assert await cli.run(cli.parse_args(["--recent-sessions", "3", "--commit"])) == 1
    results = json.loads(capsys.readouterr().out)["sessions"]
    assert [r["inserted"] for r in results] == [2, None, 2]
    stored = await db_session.execute(
        select(KRXOfficialDaily.session_date, KRXOfficialDaily.symbol).where(
            KRXOfficialDaily.session_date.in_(days),
            KRXOfficialDaily.symbol.in_(symbols),
        )
    )
    assert set(stored) == {(day, symbol) for day in days[::2] for symbol in symbols}
    assert await received_sessions(db_session, days, cli.MARKETS) == set(days[::2])

    await write(
        db_session,
        session_date=days[1],
        markets=[("kospi", 1, 1)],
        first_received_at=received,
    )
    assert await received_sessions(db_session, days, ("kospi",)) == set(days)
    assert await received_sessions(db_session, days, cli.MARKETS) == set(days[::2])
