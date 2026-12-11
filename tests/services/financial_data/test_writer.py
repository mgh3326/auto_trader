"""hk 8730: the writer's decisions, against a fake session (no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from app.services.financial_data.writer import FinancialDataWriter, dataset_of
from tests.services.financial_data import _pages as pages

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalar


class FakeSession:
    """Answers the observation insert and the latest-revision select; records inserts."""

    def __init__(self, *, observation_exists=False, latest=None):
        self.observation_exists = observation_exists
        self.latest = latest or []
        self.inserts: list[tuple[str, list[dict]]] = []

    async def execute(self, statement):
        text = str(statement.compile(dialect=postgresql.dialect()))
        if text.startswith("INSERT INTO collection_observations"):
            self.inserts.append(("observation", [dict(statement.compile().params)]))
            return _Result(scalar=None if self.observation_exists else 1)
        if text.startswith("INSERT INTO"):
            table = text.split()[2]
            rows = statement._multi_values[0] if statement._multi_values else ()
            self.inserts.append((table, [_plain(r) for r in rows]))
            return _Result()
        return _Result(rows=self.latest)


def _plain(row):
    return {getattr(k, "key", k): v for k, v in row.items()}


def _rows(session, table):
    return [r for name, rows in session.inserts if name == table for r in rows]


@pytest.mark.asyncio
async def test_same_day_rerun_writes_nothing_beyond_the_observation_probe():
    session = FakeSession(observation_exists=True)
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    outcome = await FinancialDataWriter(session).write_page(parsed)
    assert outcome.inserted is False
    assert (outcome.statement_rows, outcome.estimate_rows, outcome.report_rows) == (
        0,
        0,
        0,
    )
    assert [name for name, _ in session.inserts] == ["observation"]


@pytest.mark.asyncio
async def test_first_write_stores_every_fact_at_revision_one():
    session = FakeSession()
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    outcome = await FinancialDataWriter(session).write_page(parsed)
    rows = _rows(session, "financial_statement_values")
    assert outcome.inserted and outcome.statement_rows == len(parsed.statements) > 0
    assert len(rows) == len(parsed.statements)
    assert {r["revision_seq"] for r in rows} == {1}
    assert {r["source"] for r in rows} == {"fnguide"}
    assert not _rows(session, "consensus_estimates")


@pytest.mark.asyncio
async def test_an_unchanged_fact_is_not_rewritten_and_a_changed_one_gets_a_new_revision():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    latest = [
        (
            *fact.key,
            parsed.observed_date,
            3,
            fact.value,
            fact.value_reason,
            False,
            None,
        ),
    ]
    session = FakeSession(latest=latest)
    outcome = await FinancialDataWriter(session).write_page(parsed)
    assert outcome.statements_unchanged == 1
    assert outcome.statement_rows == len(parsed.statements) - 1

    changed = FakeSession(
        latest=[
            (
                *fact.key,
                parsed.observed_date,
                3,
                fact.value + Decimal(1),
                None,
                False,
                None,
            )
        ]
    )
    await FinancialDataWriter(changed).write_page(parsed)
    revised = [
        r
        for r in _rows(changed, "financial_statement_values")
        if r["account_name"] == fact.account_name
        and r["period_end"] == fact.period_end
        and r["category"] == fact.category
    ]
    assert [r["revision_seq"] for r in revised] == [4]


@pytest.mark.asyncio
async def test_backfilled_rows_keep_the_original_times():
    session = FakeSession()
    parsed = pages.parse(pages.consensus_page(), "724900", "Consensus")
    created = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)
    await FinancialDataWriter(session).write_page(
        parsed, backfilled=True, created_at=created
    )
    estimates = _rows(session, "consensus_estimates")
    assert estimates
    assert {r["backfilled"] for r in estimates} == {True}
    assert {r["created_at"] for r in estimates} == {created}
    assert {r["first_received_at"] for r in estimates} == {parsed.fetched_at}


def test_dataset_follows_the_data_type_not_the_provider():
    assert dataset_of("Consensus") == "consensus_estimates"
    assert dataset_of("Finance") == dataset_of("Invest") == "financial_statements"


@pytest.mark.asyncio
async def test_a_page_of_a_symbol_takes_the_symbol_lock_first():
    statements: list[str] = []

    class Recording(FakeSession):
        async def execute(self, statement):
            statements.append(str(statement.compile(dialect=postgresql.dialect())))
            return await super().execute(statement)

    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    await FinancialDataWriter(Recording()).write_page(parsed)
    assert "pg_advisory_xact_lock" in statements[0]


@pytest.mark.asyncio
async def test_an_older_observation_is_judged_against_its_own_date_not_the_last_insert():
    """A backfilled earlier date must neither vanish nor outrank a later live value."""
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    later = parsed.observed_date + timedelta(days=30)
    # A live write at ``later`` already holds this fact at revision 1 with the SAME value.
    session = FakeSession(
        latest=[(*fact.key, later, 1, fact.value, fact.value_reason, False, None)]
    )
    await FinancialDataWriter(session).write_page(parsed, backfilled=True)
    mine = [
        r
        for r in _rows(session, "financial_statement_values")
        if r["account_name"] == fact.account_name
        and r["period_end"] == fact.period_end
        and r["category"] == fact.category
    ]
    # Not skipped as "unchanged": nothing was in force on the older date. It takes the
    # next free revision number; readers order by observation date, not by revision.
    assert [(r["observed_date"], r["revision_seq"]) for r in mine] == [
        (parsed.observed_date, 2)
    ]


@pytest.mark.asyncio
async def test_a_proven_observation_of_the_same_value_follows_an_unproven_backfilled_one():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    # The earlier row is backfilled and its legacy commit could not be proven.
    unproven = [
        (
            *fact.key,
            parsed.observed_date - timedelta(days=5),
            1,
            fact.value,
            None,
            True,
            None,
        )
    ]
    live = FakeSession(latest=unproven)
    outcome = await FinancialDataWriter(live).write_page(parsed)
    assert outcome.statements_unchanged == 0  # proof differs, so it is a new revision
    again = FakeSession(latest=unproven)
    await FinancialDataWriter(again).write_page(
        parsed, backfilled=True, source_committed_at=None
    )
    mine = [
        r
        for r in _rows(again, "financial_statement_values")
        if r["account_name"] == fact.account_name and r["category"] == fact.category
    ]
    assert not [
        r for r in mine if r["period_end"] == fact.period_end
    ]  # both unproven: skipped
