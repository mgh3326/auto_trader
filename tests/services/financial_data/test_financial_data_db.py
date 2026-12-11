"""hk 8730: writer, readers and append-only triggers against the CI database.

CI only (needs PostgreSQL); the local run deselects ``integration``.
"""

from __future__ import annotations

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
    read_latest_consensus,
    read_latest_fundamentals,
)
from tests.services.financial_data import _pages as pages

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

CODE = "724900"


async def _count(session, model) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(model).where(model.symbol == CODE)
        )
    ).scalar_one()


async def _write(session, page: str, text_: str, day: date | None = None):
    parsed = pages.parse(text_, CODE, page)
    if day is not None:
        parsed.observed_date = day
    outcome = await FinancialDataWriter(session).write_page(parsed)
    await session.commit()
    return outcome


async def test_a_same_day_rerun_adds_nothing_and_an_unchanged_day_adds_no_facts(
    db_session,
):
    first = await _write(db_session, "Finance", pages.finance_page())
    facts = await _count(db_session, FinancialStatementValue)
    again = await _write(db_session, "Finance", pages.finance_page())
    next_day = await _write(
        db_session,
        "Finance",
        pages.finance_page(),
        first_day := (date.today() + timedelta(days=1)),
    )
    assert first.inserted and first.statement_rows == facts > 0
    assert again.inserted is False
    assert next_day.inserted is True and next_day.statement_rows == 0
    assert next_day.statements_unchanged == facts
    assert await _count(db_session, FinancialStatementValue) == facts
    assert first_day > date.today()


async def test_consensus_round_trips_through_the_read_model(db_session):
    await _write(db_session, "Consensus", pages.consensus_page())
    view = await read_latest_consensus(db_session, CODE)
    assert view is not None
    assert await _count(db_session, ConsensusEstimate) > 0
    fundamentals = await read_latest_fundamentals(db_session, CODE, date(2099, 1, 1))
    assert fundamentals[0]["page"] == "Consensus"


async def test_the_tables_are_append_only(db_session):
    await _write(db_session, "Invest", pages.invest_page())
    for statement in (
        "UPDATE financial_statement_values SET value = 0",
        "DELETE FROM collection_observations",
        "TRUNCATE consensus_estimates",
    ):
        with pytest.raises(Exception, match="append-only|restrict|not allowed"):
            await db_session.execute(text(statement))
        await db_session.rollback()
    assert await _count(db_session, CollectionObservation) >= 1


async def test_a_backfilled_older_observation_never_outranks_a_later_live_value(
    db_session,
):
    from dataclasses import replace

    from app.services.fnguide_consensus.query import _facts_as_of

    live = pages.parse(pages.finance_page(), CODE, "Finance")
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

    by_name = {
        (f.category, f.account_name, f.period_end, f.account_group): f.value
        for f in live.statements
    }
    now = await _facts_as_of(db_session, CODE, ["income"], live.observed_date)
    then = await _facts_as_of(db_session, CODE, ["income"], older_day)
    for row in now:
        key = (row.category, row.account_name, row.period_end, row.account_group)
        if by_name.get(key) is not None:
            assert row.value == by_name[key]
    assert {(r.category, r.account_name, r.period_end) for r in then} == {
        (r.category, r.account_name, r.period_end) for r in now
    }
