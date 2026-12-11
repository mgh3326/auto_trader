"""hk 8730: the legacy-snapshot -> facts adapter of the backfill (no database)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.services.financial_data.backfill import _to_parsed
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
        for c in parsed.values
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
