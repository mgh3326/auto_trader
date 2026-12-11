"""hk 8730: the legacy-snapshot -> facts adapter of the backfill (no database)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.services.financial_data.backfill import (
    BackfillReport,
    _commit_evidence,
    _facts_of,
    _to_parsed,
    _unproven_fact_keys,
)
from tests.services.financial_data import _pages as pages

pytestmark = pytest.mark.unit


def _legacy(parsed, *, status="parsed", reason=None):
    snapshot = SimpleNamespace(
        symbol=parsed.symbol,
        page=parsed.page,
        observed_date=parsed.observed_date,
        fetched_at=parsed.fetched_at,
        source_url=parsed.source_url,
        page_title=None,
        company_name=parsed.company_name,
        status=status,
        reason=reason,
    )
    values = [
        SimpleNamespace(
            id=index,
            section=c.section,
            item_name=c.item_name,
            item_code=c.item_code,
            item_qualifier=c.item_qualifier,
            column_key=c.column_key,
            column_label=c.column_label,
            value_text=c.value_text,
            value_reason=c.value_reason,
            unit=c.unit,
            digit=c.digit,
        )
        for index, c in enumerate(parsed.values, 1)
    ]
    return snapshot, values


@pytest.mark.parametrize(
    ("page", "builder"),
    [("Finance", pages.finance_page), ("Invest", pages.invest_page)],
)
def test_legacy_cells_map_to_the_same_facts_the_collector_stores(page, builder):
    parsed = pages.parse(builder(), "724900", page)
    snapshot, values = _legacy(parsed)
    again = _to_parsed(snapshot, values, [])
    # The legacy tables never stored a line's level or its parent account, so a
    # backfilled fact has those two empty; everything else is the same fact.
    hierarchy = {"line_level": None, "parent_account_code": None}
    assert again.statements == [replace(f, **hierarchy) for f in parsed.statements]
    assert again.status == "parsed"


def test_consensus_cells_map_to_estimates():
    parsed = pages.parse(pages.consensus_page(), "724900", "Consensus")
    snapshot, values = _legacy(parsed)
    again = _to_parsed(snapshot, values, [])
    assert again.estimates == parsed.estimates and again.estimates


def test_a_legacy_snapshot_with_nothing_mappable_becomes_no_values():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    snapshot, values = _legacy(parsed)
    for cell in values:
        cell.section = "someChart"
    again = _to_parsed(snapshot, values, [])
    assert (again.status, again.reason) == ("no_values", "no_mapped_values")
    assert not again.statements


def _mapped_cells(values):
    return [v for v in values if _facts_of(v)]


def test_one_foreign_value_row_costs_only_the_fact_it_carries():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    _, values = _legacy(parsed)
    cells = _mapped_cells(values)
    assert len(cells) > 1
    foreign = cells[0]
    unproven = _unproven_fact_keys(values, frozenset({foreign.id}))
    assert unproven == {f.key for f in _facts_of(foreign)}
    # The rest of the page keeps its proof: those facts are not in the set.
    assert not unproven & {f.key for c in cells[1:] for f in _facts_of(c)}
    assert _unproven_fact_keys(values, frozenset()) == frozenset()


def test_the_first_cell_of_a_duplicated_fact_decides_its_proof():
    parsed = pages.parse(pages.finance_page(), "724900", "Finance")
    _, values = _legacy(parsed)
    first = _mapped_cells(values)[0]
    duplicate = SimpleNamespace(**{**vars(first), "id": 10_000})
    values = [*values, duplicate]
    # cells_to_facts keeps the first occurrence, so a foreign duplicate does not count...
    assert _unproven_fact_keys(values, frozenset({duplicate.id})) == frozenset()
    # ...and a foreign first cell does.
    assert _unproven_fact_keys(values, frozenset({first.id})) == {
        f.key for f in _facts_of(first)
    }


class _Rows:
    def __init__(self, scalar=None, scalars=()):
        self._scalar, self._scalars = scalar, scalars

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return iter(self._scalars)


@pytest.mark.asyncio
async def test_the_commit_timestamp_lookup_is_guarded_for_tracking_off():
    statements: list[str] = []

    class Session:
        async def execute(self, statement):
            statements.append(str(statement.compile(dialect=postgresql.dialect())))
            return _Rows(scalar=None, scalars=[3, 5])

    committed_at, foreign = await _commit_evidence(Session(), 41)
    # PostgreSQL raises for an ordinary transaction id when tracking is off, so the
    # function is only evaluated under the CASE, and a NULL evidence comes back.
    assert "current_setting" in statements[0]
    assert statements[0].index("CASE") < statements[0].index("pg_xact_commit_timestamp")
    assert committed_at is None
    assert foreign == frozenset({3, 5})


def test_the_verification_is_clean_only_without_missing_conflicting_or_unconfirmed():
    assert BackfillReport().verified is True
    for field in (
        "missing_in_target",
        "conflicting_in_target",
        "missing_confirmations",
        "missing_estimates",
    ):
        report = BackfillReport()
        setattr(report, field, 1)
        assert report.verified is False, field
    # Counted, not failures: facts that simply cannot be proven stay out of the read.
    report = BackfillReport(commit_unproven=2, cells_unproven=9)
    assert report.verified is True
