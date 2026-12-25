"""hk 8730: the writer's decisions, against a fake session (no database)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from app.services.financial_data.writer import FinancialDataWriter, dataset_of
from tests.services.financial_data import _pages as pages

pytestmark = pytest.mark.unit

_KEY = (
    "category",
    "account_code",
    "account_name",
    "account_group",
    "qualifier",
    "period_end",
    "period_scope",
)


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalar

    def first(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    """Answers the observation insert and the revision history; records inserts.

    ``latest`` rows are the history select's result: the seven key columns, then
    ``(observed_date, revision_seq, id, value, value_reason, confirmation_id, unit)``. An inserted revision gets
    the next id from ``first_new_id`` and is returned the way ``RETURNING`` does.
    """

    def __init__(
        self,
        *,
        observation_exists=False,
        latest=None,
        first_new_id=1000,
        newest_observation=None,
    ):
        self.observation_exists = observation_exists
        self.latest = latest or []
        self.newest_observation = newest_observation
        self.inserts: list[tuple[str, list[dict]]] = []
        self.statements: list[str] = []
        self.lookups: list[str] = []
        self._next_id = first_new_id

    async def execute(self, statement):
        text = str(statement.compile(dialect=postgresql.dialect()))
        self.statements.append(text)
        if text.startswith("SELECT collection_observations.source_url"):
            # hk 10448: the newest observation of the page (source_url, status, row_count).
            self.lookups.append(text)
            return _Result(
                rows=[self.newest_observation] if self.newest_observation else []
            )
        if text.startswith("INSERT INTO collection_observations"):
            self.inserts.append(("observation", [dict(statement.compile().params)]))
            return _Result(scalar=None if self.observation_exists else 7)
        if text.startswith("INSERT INTO"):
            table = text.split()[2]
            rows = statement._multi_values[0] if statement._multi_values else ()
            plain = [_plain(r) for r in rows]
            self.inserts.append((table, plain))
            if table == "financial_statement_values" and "RETURNING" in text:
                returned = []
                for row in plain:
                    returned.append((self._next_id, *(row[k] for k in _KEY)))
                    self._next_id += 1
                return _Result(rows=returned)
            return _Result()
        return _Result(rows=self.latest)


def _plain(row):
    return {getattr(k, "key", k): v for k, v in row.items()}


def _rows(session, table):
    return [r for name, rows in session.inserts if name == table for r in rows]


def _same(row, fact):
    return (
        row["category"] == fact.category
        and row["account_name"] == fact.account_name
        and row["period_end"] == fact.period_end
        and row["account_group"] == fact.account_group
    )


def _history(fact, observed, seq, row_id, value, reason=None):
    return (*fact.key, observed, seq, row_id, value, reason, row_id, fact.unit)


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
    assert outcome.confirmation_rows == 0
    assert [name for name, _ in session.inserts] == ["observation"]


@pytest.mark.asyncio
async def test_first_write_stores_every_fact_at_revision_one_and_confirms_each():
    session = FakeSession()
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    outcome = await FinancialDataWriter(session).write_page(parsed)
    revisions = _rows(session, "financial_statement_values")
    confirmations = _rows(session, "financial_statement_confirmations")
    assert outcome.inserted and outcome.statement_rows == len(parsed.statements) > 0
    assert len(revisions) == len(parsed.statements)
    assert {r["revision_seq"] for r in revisions} == {1}
    assert {r["source"] for r in revisions} == {"fnguide"}
    assert not _rows(session, "consensus_estimates")
    # One confirmation per fact, all by the page's observation, one per new revision.
    assert outcome.confirmation_rows == len(confirmations) == len(parsed.statements)
    assert {c["observation_id"] for c in confirmations} == {7}
    assert len({c["value_id"] for c in confirmations}) == len(parsed.statements)


@pytest.mark.asyncio
async def test_revisions_are_inserted_without_a_silent_conflict_escape():
    session = FakeSession()
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    await FinancialDataWriter(session).write_page(parsed)
    inserts = [
        text
        for text in session.statements
        if text.startswith("INSERT INTO financial_statement_values")
    ]
    # A revision-number collision must abort the page transaction, not drop the fact.
    assert inserts and all("ON CONFLICT" not in text for text in inserts)


@pytest.mark.asyncio
async def test_an_unchanged_fact_is_confirmed_against_the_revision_in_force():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    session = FakeSession(
        latest=[_history(fact, parsed.observed_date, 3, 55, fact.value)]
    )
    outcome = await FinancialDataWriter(session).write_page(parsed)
    assert outcome.statements_unchanged == 1
    assert outcome.statement_rows == len(parsed.statements) - 1
    assert outcome.confirmation_rows == len(parsed.statements)
    revisions = [
        r for r in _rows(session, "financial_statement_values") if _same(r, fact)
    ]
    assert revisions == []  # no new revision for the unchanged fact
    assert 55 in {
        c["value_id"] for c in _rows(session, "financial_statement_confirmations")
    }


@pytest.mark.asyncio
async def test_a_changed_fact_gets_the_next_revision_and_is_confirmed_by_it():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    changed = FakeSession(
        latest=[
            _history(fact, parsed.observed_date, 3, 55, fact.value + Decimal(1)),
        ],
        first_new_id=900,
    )
    outcome = await FinancialDataWriter(changed).write_page(parsed)
    revised = [
        r for r in _rows(changed, "financial_statement_values") if _same(r, fact)
    ]
    assert [r["revision_seq"] for r in revised] == [4]
    assert outcome.statements_unchanged == 0
    ids = {c["value_id"] for c in _rows(changed, "financial_statement_confirmations")}
    assert 55 not in ids  # the old revision is not what this page saw


@pytest.mark.asyncio
async def test_opendart_currency_change_confirms_a_new_revision():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    original = replace(
        next(f for f in parsed.statements if f.value is not None), unit="USD"
    )
    amended = replace(original, unit="KRW")
    session = FakeSession(
        latest=[_history(original, parsed.observed_date, 1, 55, original.value)]
    )
    await FinancialDataWriter(session, source="opendart").write_page(
        replace(parsed, statements=[amended])
    )
    revisions = _rows(session, "financial_statement_values")
    assert [(row["revision_seq"], row["value"], row["unit"]) for row in revisions] == [
        (2, original.value, "KRW")
    ]
    [confirmation] = _rows(session, "financial_statement_confirmations")
    assert confirmation["value_id"] == 1000


@pytest.mark.asyncio
async def test_backfilled_rows_keep_the_original_times():
    session = FakeSession()
    parsed = pages.parse(pages.consensus_page(), "724900", "Consensus")
    created = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)
    await FinancialDataWriter(session).write_page(
        parsed, backfilled=True, created_at=created, source_snapshot_id=41
    )
    estimates = _rows(session, "consensus_estimates")
    assert estimates
    assert {r["backfilled"] for r in estimates} == {True}
    assert {r["created_at"] for r in estimates} == {created}
    assert {r["first_received_at"] for r in estimates} == {parsed.fetched_at}
    [observation] = _rows(session, "observation")
    assert observation["source_snapshot_id"] == 41


def test_dataset_follows_the_data_type_not_the_provider():
    assert dataset_of("Consensus") == "consensus_estimates"
    assert dataset_of("Finance") == dataset_of("Invest") == "financial_statements"


@pytest.mark.asyncio
async def test_a_page_of_a_symbol_takes_the_symbol_lock_first():
    session = FakeSession()
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    await FinancialDataWriter(session).write_page(parsed)
    assert "pg_advisory_xact_lock" in session.statements[0]


@pytest.mark.asyncio
async def test_an_older_observation_is_judged_against_its_own_date_not_the_last_insert():
    """A backfilled earlier date must neither vanish nor outrank a later live value."""
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    later = parsed.observed_date + timedelta(days=30)
    # A live write at ``later`` already holds this fact at revision 1 with the SAME value.
    session = FakeSession(latest=[_history(fact, later, 1, 55, fact.value)])
    outcome = await FinancialDataWriter(session).write_page(parsed, backfilled=True)
    mine = [r for r in _rows(session, "financial_statement_values") if _same(r, fact)]
    # Nothing was in force on the older date, so it is not "unchanged": it takes the
    # next free revision number, and is confirmed by the older observation. Readers
    # order by the confirming observation's date, not by revision.
    assert [(r["observed_date"], r["revision_seq"]) for r in mine] == [
        (parsed.observed_date, 2)
    ]
    assert outcome.confirmation_rows == len(parsed.statements)


@pytest.mark.asyncio
async def test_a_late_middle_observation_does_not_touch_a_later_confirmation():
    """day 1 = 100, day 3 = 100 (confirms revision 1); a late day 2 = 120 adds a revision.

    The day-3 confirmation row already exists and is never rewritten: the late page only
    inserts its own revision and its own confirmation, so day 3 still names revision 1.
    """
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    day1 = parsed.observed_date - timedelta(days=2)
    day2 = parsed.observed_date - timedelta(days=1)
    history = [_history(fact, day1, 1, 55, Decimal(100))]
    late = replace(
        parsed,
        observed_date=day2,
        statements=[
            replace(f, value=Decimal(120)) if f is fact else f
            for f in parsed.statements
        ],
    )
    session = FakeSession(latest=history, first_new_id=900)
    await FinancialDataWriter(session).write_page(late)
    mine = [r for r in _rows(session, "financial_statement_values") if _same(r, fact)]
    assert [(r["observed_date"], r["revision_seq"], r["value"]) for r in mine] == [
        (day2, 2, Decimal(120))
    ]
    # Only inserts happen; no statement updates an existing confirmation.
    assert not [s for s in session.statements if s.startswith("UPDATE")]


@pytest.mark.asyncio
async def test_a_later_unchanged_value_is_a_confirmation_not_a_second_unproven_row():
    """A proven observation of a value an unproven backfilled page also saw."""
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    fact = next(f for f in parsed.statements if f.value is not None)
    older = parsed.observed_date - timedelta(days=5)
    history = [_history(fact, older, 1, 55, fact.value)]
    live = FakeSession(latest=history)
    outcome = await FinancialDataWriter(live).write_page(parsed)
    # Same value: no new revision, but the live page confirms the old revision with its
    # own proof (the confirmation row's commit), independent of the older row.
    assert outcome.statements_unchanged >= 1
    confirmations = _rows(live, "financial_statement_confirmations")
    assert 55 in {c["value_id"] for c in confirmations}
    assert {c["legacy_cell_proven"] for c in confirmations} == {None}


@pytest.mark.asyncio
async def test_a_backfilled_page_marks_each_confirmation_with_its_own_cell_proof():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    first, second = parsed.statements[:2]
    session = FakeSession()
    await FinancialDataWriter(session).write_page(
        parsed,
        backfilled=True,
        created_at=datetime(2026, 11, 26, 1, 0, tzinfo=UTC),
        source_committed_at=datetime(2026, 11, 26, 1, 0, 5, tzinfo=UTC),
        source_snapshot_id=41,
        unproven_keys=frozenset({first.key}),
    )
    confirmations = _rows(session, "financial_statement_confirmations")
    by_id = {c["value_id"]: c["legacy_cell_proven"] for c in confirmations}
    revisions = _rows(session, "financial_statement_values")
    ids = {
        (r["category"], r["account_name"], r["period_end"], r["account_group"]): 1000
        + i
        for i, r in enumerate(revisions)
    }

    def proven(fact):
        return by_id[
            ids[(fact.category, fact.account_name, fact.period_end, fact.account_group)]
        ]

    assert proven(first) is False
    assert proven(second) is True
    assert {c["created_at"] for c in confirmations} == {
        datetime(2026, 11, 26, 1, 0, tzinfo=UTC)
    }
    [observation] = _rows(session, "observation")
    assert observation["source_committed_at"] == datetime(
        2026, 11, 26, 1, 0, 5, tzinfo=UTC
    )


# --- hk 10448 A: an OpenDART page that repeats the newest observation writes nothing ---


def _receipt(page, url: str):
    return replace(page, source_url=url)


def _newest(parsed, *, url=None, status=None, row_count=None):
    """The newest observation row the lookup returns for ``parsed``."""
    return (
        url if url is not None else parsed.source_url,
        status if status is not None else parsed.status,
        row_count if row_count is not None else parsed.value_count,
    )


def _no_insert(session) -> bool:
    return not any(s.startswith("INSERT") for s in session.statements)


@pytest.mark.asyncio
async def test_same_receipt_status_and_row_count_write_nothing_at_all():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    session = FakeSession(newest_observation=_newest(parsed))
    outcome = await FinancialDataWriter(session, source="opendart").write_page(parsed)
    assert outcome.inserted is False and outcome.unchanged is True
    assert (outcome.statement_rows, outcome.estimate_rows, outcome.report_rows) == (
        0,
        0,
        0,
    )
    assert outcome.confirmation_rows == 0
    assert len(session.lookups) == 1
    assert _no_insert(session)


@pytest.mark.asyncio
async def test_a_different_receipt_is_written():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    session = FakeSession(
        newest_observation=_newest(parsed, url="https://dart.fss.or.kr/old")
    )
    outcome = await FinancialDataWriter(session, source="opendart").write_page(parsed)
    assert outcome.inserted is True and outcome.unchanged is False
    assert [name for name, _ in session.inserts][0] == "observation"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "newest",
    [
        {"row_count": 1},
        {"status": "no_values", "row_count": 0},
    ],
    ids=["row_count", "status"],
)
async def test_equal_receipt_with_a_different_row_count_or_status_is_written(newest):
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    session = FakeSession(newest_observation=_newest(parsed, **newest))
    outcome = await FinancialDataWriter(session, source="opendart").write_page(parsed)
    assert outcome.inserted is True and outcome.unchanged is False


@pytest.mark.asyncio
async def test_receipts_a_b_then_a_again_writes_the_third_page():
    """Only the newest observation is compared, so a return to an earlier receipt is new."""
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    receipt_a = _receipt(parsed, "https://dart.fss.or.kr/a")
    receipt_b = _receipt(parsed, "https://dart.fss.or.kr/b")
    first = FakeSession()
    assert (
        await FinancialDataWriter(first, source="opendart").write_page(receipt_a)
    ).inserted
    second = FakeSession(newest_observation=_newest(receipt_a))
    assert (
        await FinancialDataWriter(second, source="opendart").write_page(receipt_b)
    ).inserted
    third = FakeSession(newest_observation=_newest(receipt_b))
    outcome = await FinancialDataWriter(third, source="opendart").write_page(receipt_a)
    assert outcome.inserted is True and outcome.unchanged is False


@pytest.mark.asyncio
async def test_the_lookup_takes_only_the_newest_observation_of_this_page():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    session = FakeSession()
    await FinancialDataWriter(session, source="opendart").write_page(parsed)
    [lookup] = session.lookups
    assert "collection_observations.observed_date <=" in lookup
    assert "ORDER BY collection_observations.observed_date DESC" in lookup
    assert "collection_observations.id DESC" in lookup
    assert "LIMIT" in lookup
    assert "collection_observations.page" in lookup
    assert "collection_observations.dataset" in lookup
    assert "collection_observations.symbol" in lookup


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "backfilled"),
    [("fnguide", False), ("naver", False), ("opendart", True)],
    ids=["fnguide", "naver", "opendart-backfill"],
)
async def test_other_sources_and_backfills_never_run_the_lookup(source, backfilled):
    """Even when the newest observation would match, these paths write as they always did:
    the observation, one confirmation per fact (the unchanged ones too) and no skip."""
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    history = [
        _history(
            fact, parsed.observed_date, 1, 500 + index, fact.value, fact.value_reason
        )
        for index, fact in enumerate(parsed.statements)
    ]
    session = FakeSession(
        latest=history, newest_observation=_newest(parsed), first_new_id=900
    )
    outcome = await FinancialDataWriter(session, source=source).write_page(
        parsed, backfilled=backfilled
    )
    assert session.lookups == []
    assert outcome.inserted is True and outcome.unchanged is False
    assert outcome.statements_unchanged == len(parsed.statements)
    assert outcome.statement_rows == 0
    assert outcome.confirmation_rows == len(parsed.statements)
