"""hk 8730: writer, readers and append-only triggers against the CI database.

CI only (needs PostgreSQL); the local run deselects ``integration``. The tables are
insert-only, so every test works on a symbol of its own instead of cleaning up.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select, text

from app.models.financial_data import (
    CollectionObservation,
    ConsensusEstimate,
    FinancialStatementValue,
)
from app.services.financial_data.writer import FinancialDataWriter
from app.services.fnguide_consensus.query import (
    _facts_as_of,
    read_latest_consensus,
    read_latest_fundamentals,
)
from tests.services.financial_data import _pages as pages

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _symbol() -> str:
    return str(random.SystemRandom().randrange(100000, 999999))


async def _count(session, model, symbol) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(model).where(model.symbol == symbol)
        )
    ).scalar_one()


async def _write(session, symbol, page: str, text_: str, day: date | None = None):
    parsed = pages.parse(text_, symbol, page)
    if day is not None:
        parsed = replace(parsed, observed_date=day)
    outcome = await FinancialDataWriter(session).write_page(parsed)
    await session.commit()
    return outcome


async def test_a_same_day_rerun_adds_nothing_and_an_unchanged_day_adds_no_facts(
    db_session,
):
    code = _symbol()
    first = await _write(db_session, code, "Finance", pages.finance_page(code))
    facts = await _count(db_session, FinancialStatementValue, code)
    again = await _write(db_session, code, "Finance", pages.finance_page(code))
    next_day = await _write(
        db_session,
        code,
        "Finance",
        pages.finance_page(code),
        date.today() + timedelta(days=1),
    )
    assert first.inserted and first.statement_rows == facts > 0
    assert again.inserted is False
    assert next_day.inserted is True and next_day.statement_rows == 0
    assert next_day.statements_unchanged == facts
    assert await _count(db_session, FinancialStatementValue, code) == facts


async def test_consensus_round_trips_through_the_read_model(db_session):
    code = _symbol()
    await _write(db_session, code, "Consensus", pages.consensus_page(code))
    view = await read_latest_consensus(db_session, code)
    assert view is not None
    assert await _count(db_session, ConsensusEstimate, code) > 0
    fundamentals = await read_latest_fundamentals(db_session, code, date(2099, 1, 1))
    assert fundamentals[0]["page"] == "Consensus"


async def test_the_tables_are_append_only(db_session):
    code = _symbol()
    await _write(db_session, code, "Invest", pages.invest_page(code))
    for statement in (
        f"UPDATE financial_statement_values SET value = 0 WHERE symbol = '{code}'",
        f"DELETE FROM collection_observations WHERE symbol = '{code}'",
        "TRUNCATE consensus_estimates",
    ):
        with pytest.raises(Exception, match="append-only"):
            await db_session.execute(text(statement))
        await db_session.rollback()
    assert await _count(db_session, CollectionObservation, code) >= 1


async def test_a_backfilled_older_observation_never_outranks_a_later_live_value(
    db_session,
):
    code = _symbol()
    live = pages.parse(pages.finance_page(code), code, "Finance")
    await FinancialDataWriter(db_session).write_page(live)
    await db_session.commit()
    older_day = live.observed_date - timedelta(days=30)
    older = replace(
        live,
        observed_date=older_day,
        statements=[
            replace(f, value=None if f.value is None else f.value + 1)
            for f in live.statements
        ],
    )
    await FinancialDataWriter(db_session).write_page(older, backfilled=True)
    await db_session.commit()

    expected = {
        (f.category, f.account_name, f.period_end, f.account_group): f.value
        for f in live.statements
    }
    now = await _facts_as_of(db_session, code, ["income"], live.observed_date)
    then = await _facts_as_of(db_session, code, ["income"], older_day)
    assert now
    for row in now:
        key = (row.category, row.account_name, row.period_end, row.account_group)
        if expected.get(key) is not None:
            assert row.value == expected[key]
    assert {(r.category, r.account_name, r.period_end) for r in then} == {
        (r.category, r.account_name, r.period_end) for r in now
    }


async def test_a_same_value_fact_with_proof_follows_an_unproven_backfilled_one(
    db_session,
):
    """An old row whose commit time could not be proven must not shadow a proven one."""
    code = _symbol()
    parsed = pages.parse(pages.finance_page(code), code, "Finance")
    older = replace(parsed, observed_date=parsed.observed_date - timedelta(days=5))
    await FinancialDataWriter(db_session).write_page(
        older, backfilled=True, source_committed_at=None
    )
    await db_session.commit()
    outcome = await FinancialDataWriter(db_session).write_page(parsed)
    await db_session.commit()
    assert outcome.statements_unchanged == 0
    assert outcome.statement_rows == len(parsed.statements)
    proven = (
        await db_session.execute(
            select(func.count()).where(
                FinancialStatementValue.symbol == code,
                FinancialStatementValue.backfilled.is_(False),
            )
        )
    ).scalar_one()
    assert proven == len(parsed.statements)
