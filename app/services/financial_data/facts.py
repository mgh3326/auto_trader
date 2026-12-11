"""Turn parsed provider cells into natural-grain facts (hk 8730). Pure, no I/O.

The provider ships a table per page: one row per account, one numbered column
(``VAL1``..) per period. The tables store the fact itself - one figure of one
account for one period - so the column numbers never leave this module. What a column
number meant is fixed here, per section, and written down once:

* ``fin*`` sections (Finance page): ``VAL1``-``VAL3`` are fiscal years, ``VAL4`` is the
  latest interim period (cumulative to the quarter end) and ``VAL5`` the same period one
  year earlier. ``VAL6`` is the provider's year-on-year change, a derived figure.
* ``inv*`` sections (Invest page): fiscal years, except ``VAL5`` of ``invValueIndex`` and
  ``invStockIndex``, which is the latest interim period.
* ``consensus`` section: ``VAL1`` is the current estimate and ``VAL2``..``VAL5`` the same
  estimate 1, 3 and 6 months and 1 year earlier.
"""

from __future__ import annotations

import calendar
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol

#: provider section -> ``financial_statement_values.category``
SECTION_CATEGORY: dict[str, str] = {
    "finIncome": "income",
    "finBalance": "balance",
    "finCashFlow": "cashflow",
    "invValueIndex": "valuation_index",
    "invDividend": "dividend",
    "invStockIndex": "price_range",
}

_ANNUAL = "annual"
_INTERIM = "interim"
_FIN_SCOPE = {
    "VAL1": _ANNUAL,
    "VAL2": _ANNUAL,
    "VAL3": _ANNUAL,
    "VAL4": _INTERIM,
    "VAL5": _INTERIM,
}
_INV_SCOPE_DEFAULT = _ANNUAL
_INV_INTERIM_COLUMNS: dict[str, frozenset[str]] = {
    "invValueIndex": frozenset({"VAL5"}),
    "invStockIndex": frozenset({"VAL5"}),
}

#: consensus column -> (lookback, the label the page must give; None = any)
CONSENSUS_COLUMNS: dict[str, tuple[str, str | None]] = {
    "VAL1": ("current", None),
    "VAL2": ("1m_ago", "1개월전"),
    "VAL3": ("3m_ago", "3개월전"),
    "VAL4": ("6m_ago", "6개월전"),
    "VAL5": ("1y_ago", "1년전"),
}

_PERIOD_RE = re.compile(r"([0-9]{4})/(0[1-9]|1[0-2])(?: \((?:최근분기|전년동기)\))?")
_QUALIFIER_RE = re.compile(r"(GRP_CD|ETC|ROW|SEQ)=(.*)")


class Cell(Protocol):
    section: str
    item_name: str
    item_code: str
    item_qualifier: str
    column_key: str
    column_label: str | None
    value_text: str | None
    value_reason: str | None
    unit: str | None
    digit: int | None
    line_level: int | None
    parent_account_code: str | None


@dataclass(frozen=True)
class StatementFact:
    category: str
    account_code: str
    account_name: str
    account_group: str
    qualifier: str
    period_end: date
    period_scope: str
    period_label: str
    value: Decimal | None
    value_reason: str | None
    unit: str | None
    digit: int | None
    line_level: int | None
    parent_account_code: str | None
    line_seq: int | None

    @property
    def key(self) -> tuple[str, str, str, str, str, date, str]:
        return (
            self.category,
            self.account_code,
            self.account_name,
            self.account_group,
            self.qualifier,
            self.period_end,
            self.period_scope,
        )

    @property
    def state(self) -> tuple[Decimal | None, str | None]:
        """What a new revision must differ in."""
        return self.value, self.value_reason


@dataclass(frozen=True)
class EstimateFact:
    metric: str
    lookback: str
    source_label: str | None
    value: Decimal | None
    value_reason: str | None
    unit: str | None
    digit: int | None

    @property
    def key(self) -> tuple[str, str]:
        return self.metric, self.lookback

    @property
    def state(self) -> tuple[Decimal | None, str | None]:
        return self.value, self.value_reason


@dataclass
class FactSet:
    statements: list[StatementFact] = field(default_factory=list)
    estimates: list[EstimateFact] = field(default_factory=list)
    #: provider-derived columns (year-on-year change) that are not stored
    derived_skipped: int = 0
    #: cells whose column has no period label, or a consensus column we cannot place
    unplaced_skipped: int = 0
    duplicate_keys: int = 0
    #: cells of sections that are chart layouts of figures stored elsewhere
    unmapped_sections: dict[str, int] = field(default_factory=dict)


def period_end(label: str | None) -> date | None:
    """Last day of the month named by a ``YYYY/MM`` label (suffix allowed), else None."""
    match = _PERIOD_RE.fullmatch(label or "")
    if match is None or int(match[1]) == 0:
        return None
    year, month = int(match[1]), int(match[2])
    return date(year, month, calendar.monthrange(year, month)[1])


def scope_of(section: str, column_key: str) -> str | None:
    if section.startswith("fin"):
        return _FIN_SCOPE.get(column_key)
    if column_key in _INV_INTERIM_COLUMNS.get(section, frozenset()):
        return _INTERIM
    return _INV_SCOPE_DEFAULT


def _split_qualifier(qualifier: str) -> tuple[str, str, int | None]:
    """``(account_group, qualifier, line_seq)`` from the parser's ``K=V|K=V`` text."""
    group = ""
    seq: int | None = None
    rest: list[str] = []
    for part in qualifier.split("|") if qualifier else []:
        match = _QUALIFIER_RE.fullmatch(part)
        if match is None:
            rest.append(part)
        elif match[1] == "GRP_CD":
            group = match[2]
        elif match[1] == "SEQ":
            seq = int(match[2]) if match[2].isdigit() else None
        else:
            rest.append(part)
    return group, "|".join(rest), seq


def _decimal(text: str | None) -> Decimal | None:
    return Decimal(text) if text is not None else None


def cells_to_facts(cells: Sequence[Cell]) -> FactSet:
    """Map provider cells to facts. First occurrence of a fact key wins."""
    result = FactSet()
    unmapped: Counter[str] = Counter()
    seen_statements: set[tuple[object, ...]] = set()
    seen_estimates: set[tuple[str, str]] = set()
    for cell in cells:
        if cell.section == "consensus":
            lookback = CONSENSUS_COLUMNS.get(cell.column_key)
            if lookback is None or (
                lookback[1] is not None and cell.column_label != lookback[1]
            ):
                result.unplaced_skipped += 1
                continue
            estimate = EstimateFact(
                metric=cell.item_name,
                lookback=lookback[0],
                source_label=cell.column_label,
                value=_decimal(cell.value_text),
                value_reason=cell.value_reason,
                unit=cell.unit,
                digit=cell.digit,
            )
            if estimate.key in seen_estimates:
                result.duplicate_keys += 1
                continue
            seen_estimates.add(estimate.key)
            result.estimates.append(estimate)
            continue
        category = SECTION_CATEGORY.get(cell.section)
        if category is None:
            unmapped[cell.section] += 1
            continue
        scope = scope_of(cell.section, cell.column_key)
        end = period_end(cell.column_label)
        if scope is None or end is None:
            if cell.column_label and "%" in cell.column_label:
                result.derived_skipped += 1
            else:
                result.unplaced_skipped += 1
            continue
        group, qualifier, seq = _split_qualifier(cell.item_qualifier)
        fact = StatementFact(
            category=category,
            account_code=cell.item_code,
            account_name=cell.item_name,
            account_group=group,
            qualifier=qualifier,
            period_end=end,
            period_scope=scope,
            period_label=cell.column_label or "",
            value=_decimal(cell.value_text),
            value_reason=cell.value_reason,
            unit=cell.unit,
            digit=cell.digit,
            line_level=cell.line_level,
            parent_account_code=cell.parent_account_code,
            line_seq=seq,
        )
        if fact.key in seen_statements:
            result.duplicate_keys += 1
            continue
        seen_statements.add(fact.key)
        result.statements.append(fact)
    result.unmapped_sections = dict(sorted(unmapped.items()))
    return result


__all__ = [
    "CONSENSUS_COLUMNS",
    "SECTION_CATEGORY",
    "EstimateFact",
    "FactSet",
    "StatementFact",
    "cells_to_facts",
    "period_end",
    "scope_of",
]
