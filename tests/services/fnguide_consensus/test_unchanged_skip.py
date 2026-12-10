"""hk 8654: an unchanged Finance page is not stored again; readers see no difference.

The in-memory session below answers the writer's statements, so the real writer code
runs. Reader equivalence is shown on the screener's own pure functions
(``fnguide_metrics``, ``fnguide_grade_metrics``) fed with "the latest snapshot with
``observed_date <= D``", the selection the readers' SQL makes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.sql.selectable import Select

from app.services.fnguide_consensus import writer as writer_module
from app.services.fnguide_consensus.parser import ParsedPage, ValueRow
from app.services.fnguide_consensus.writer import FnguideSnapshotWriter
from app.services.kr_screener.financials import (
    _FNGUIDE_GRADE_ACCOUNTS,
    fnguide_grade_metrics,
)
from app.services.kr_screener.fnguide import (
    _BALANCE,
    _CASHFLOW,
    _INCOME,
    fnguide_metrics,
)

pytestmark = pytest.mark.unit

DAY1 = date(2026, 12, 1)
_COLUMNS = ("VAL3", "VAL4", "VAL5")
_LABELS = {"VAL3": "2024/12", "VAL4": "2025/09", "VAL5": "2024/09"}


@dataclass
class MemorySession:
    """Just enough of AsyncSession for ``FnguideSnapshotWriter``."""

    snapshots: list[dict] = field(default_factory=list)
    values: list[dict] = field(default_factory=list)
    reports: list[dict] = field(default_factory=list)

    async def execute(self, stmt):
        if isinstance(stmt, Select):
            return self._select(stmt)
        params = stmt.compile().params
        name = stmt.table.name
        if name == "fnguide_snapshots":
            key = (params["symbol"], params["page"], params["observed_date"])
            if any(
                (s["symbol"], s["page"], s["observed_date"]) == key
                for s in self.snapshots
            ):
                return _Rows([])
            row = {"id": len(self.snapshots) + 1, **params}
            self.snapshots.append(row)
            return _Rows([row["id"]])
        target = self.values if name == "fnguide_values" else self.reports
        grouped: dict[str, dict] = {}
        for key, value in params.items():
            match = re.fullmatch(r"(.+)_m(\d+)", key)
            if match:
                grouped.setdefault(match.group(2), {})[match.group(1)] = value
        target.extend(grouped.values())
        return _Rows([])

    def _select(self, stmt: Select) -> _Rows:
        params = stmt.compile().params
        columns = [c["name"] for c in stmt.column_descriptions]
        if columns == ["id", "status", "reason"]:
            matching = [
                s
                for s in self.snapshots
                if s["symbol"] == params["symbol_1"]
                and s["page"] == params["page_1"]
                and s["observed_date"] <= params["observed_date_1"]
            ]
            matching.sort(key=lambda s: (s["observed_date"], s["id"]), reverse=True)
            return _Rows([(s["id"], s["status"], s["reason"]) for s in matching[:1]])
        rows = [
            tuple(v[column] for column in columns)
            for v in self.values
            if v["snapshot_id"] == params["snapshot_id_1"]
        ]
        return _Rows(rows)

    # What a reader's SQL does: the latest snapshot with observed_date <= day.
    def latest_values(self, symbol: str, page: str, day: date) -> list[dict]:
        matching = [
            s
            for s in self.snapshots
            if s["symbol"] == symbol and s["page"] == page and s["observed_date"] <= day
        ]
        if not matching:
            return []
        latest = max(matching, key=lambda s: (s["observed_date"], s["id"]))
        return [v for v in self.values if v["snapshot_id"] == latest["id"]]


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


def _row(section, item, column, value, *, qualifier="") -> ValueRow:
    return ValueRow(
        section=section,
        item_name=item,
        item_code="",
        item_qualifier=qualifier,
        column_key=column,
        column_label=_LABELS[column],
        value_text=value,
        value_reason=None,
        unit="(억원)",
        digit=0,
    )


def finance_values(scale: int = 1) -> list[ValueRow]:
    rows: list[ValueRow] = []
    for number, item in enumerate(_INCOME.values(), start=1):
        for column, bump in zip(_COLUMNS, (0, 7, 3), strict=True):
            rows.append(
                _row("finIncome", item, column, str((100 * number + bump) * scale))
            )
    for number, item in enumerate(_BALANCE.values(), start=1):
        for column, bump in zip(_COLUMNS, (0, 11, 5), strict=True):
            rows.append(
                _row("finBalance", item, column, str((500 * number + bump) * scale))
            )
    for column, bump in zip(_COLUMNS, (0, 9, 4), strict=True):
        rows.append(_row("finCashFlow", _CASHFLOW, column, str(900 + bump)))
    # Grade accounts that the first screener query does not share with its income items.
    for (section, item), _key in _FNGUIDE_GRADE_ACCOUNTS.items():
        if not any(r.section == section and r.item_name == item for r in rows):
            rows.append(_row(section, item, "VAL3", "321"))
    return rows


def finance_page(
    day: date, values: list[ValueRow], *, status="parsed", reason=None
) -> ParsedPage:
    return ParsedPage(
        symbol="005930",
        page="Finance",
        observed_date=day,
        fetched_at=datetime(day.year, day.month, day.day, 7, tzinfo=UTC),
        source_url="https://wcomp.fnguide.com/CompanyInfo/Finance?cmp_cd=005930",
        page_title=None,
        company_name=None,
        status=status,
        reason=reason
        if reason is not None
        else (None if status == "parsed" else "no_values_present"),
        headers={},
        values=values,
        reports=[],
        raw_embedded=None,
        raw_reason="not_stored",
    )


def _reader_rows(values: list[dict]) -> list[dict]:
    return [dict(v) for v in values]


def _reader_view(store: MemorySession, day: date) -> tuple[dict, dict]:
    rows = _reader_rows(store.latest_values("005930", "Finance", day))
    grade_rows = [
        r for r in rows if (r["section"], r["item_name"]) in _FNGUIDE_GRADE_ACCOUNTS
    ]
    return (
        {
            key: str(value)
            for key, value in fnguide_metrics(rows, date(2026, 12, 20), None).items()
        },
        {
            key: str(value)
            for key, value in fnguide_grade_metrics(grade_rows, None).items()
        },
    )


async def _write_days(
    session: MemorySession, pages: list[tuple[date, list[ValueRow], str]]
) -> list:
    writer = FnguideSnapshotWriter(session)
    return [
        await writer.write_page(finance_page(day, values, status=status))
        for day, values, status in pages
    ]


@pytest.mark.asyncio
async def test_unchanged_finance_page_is_skipped_and_a_changed_one_is_stored() -> None:
    session = MemorySession()
    same = finance_values()
    outcomes = await _write_days(
        session,
        [
            (DAY1, same, "parsed"),
            (DAY1 + timedelta(days=1), same, "parsed"),
            (DAY1 + timedelta(days=2), finance_values(scale=2), "parsed"),
            (DAY1 + timedelta(days=3), finance_values(scale=2), "parsed"),
        ],
    )

    assert [o.inserted for o in outcomes] == [True, False, True, False]
    assert [o.skipped_unchanged for o in outcomes] == [False, True, False, True]
    assert [s["observed_date"] for s in session.snapshots] == [
        DAY1,
        DAY1 + timedelta(days=2),
    ]
    assert outcomes[1].value_rows == 0
    assert len(session.values) == 2 * len(same)


@pytest.mark.asyncio
async def test_a_value_that_returns_to_an_earlier_state_is_a_new_run() -> None:
    session = MemorySession()
    first, second = finance_values(), finance_values(scale=2)
    outcomes = await _write_days(
        session,
        [
            (DAY1, first, "parsed"),
            (DAY1 + timedelta(days=1), second, "parsed"),
            (DAY1 + timedelta(days=2), first, "parsed"),
        ],
    )
    assert [o.inserted for o in outcomes] == [True, True, True]


@pytest.mark.asyncio
async def test_a_changed_status_or_one_changed_cell_is_stored() -> None:
    session = MemorySession()
    base = finance_values()
    changed_cell = list(base)
    changed_cell[0] = ValueRow(**{**changed_cell[0].__dict__, "value_text": "99999"})
    outcomes = await _write_days(
        session,
        [
            (DAY1, base, "parsed"),
            (DAY1 + timedelta(days=1), changed_cell, "parsed"),
            (DAY1 + timedelta(days=2), [], "no_values"),
            (DAY1 + timedelta(days=3), [], "no_values"),
        ],
    )
    assert [o.inserted for o in outcomes] == [True, True, True, False]


@pytest.mark.asyncio
async def test_consensus_and_invest_pages_are_never_skipped() -> None:
    session = MemorySession()
    writer = FnguideSnapshotWriter(session)
    for page in ("Consensus", "Invest"):
        for offset in range(2):
            parsed = finance_page(DAY1 + timedelta(days=offset), finance_values())
            parsed.page = page
            parsed.symbol = "005930"
            outcome = await writer.write_page(parsed)
            assert outcome.inserted is True and outcome.skipped_unchanged is False
    assert len(session.snapshots) == 4


@pytest.mark.asyncio
async def test_raw_embedded_is_never_written_even_when_a_page_carries_it() -> None:
    session = MemorySession()
    parsed = finance_page(DAY1, finance_values())
    parsed.raw_embedded = {"charts": {"x": {"header": [], "data": []}}}
    parsed.raw_reason = None
    await FnguideSnapshotWriter(session).write_page(parsed)
    snapshot = session.snapshots[0]
    assert snapshot["raw_embedded"] is None
    assert snapshot["raw_reason"] == "not_stored"


@pytest.mark.asyncio
async def test_readers_return_the_same_result_on_a_skipped_day(monkeypatch) -> None:
    schedule = [
        (DAY1, finance_values(), "parsed"),
        (DAY1 + timedelta(days=1), finance_values(), "parsed"),  # unchanged: skipped
        (DAY1 + timedelta(days=2), finance_values(), "parsed"),  # unchanged: skipped
        (DAY1 + timedelta(days=3), finance_values(scale=2), "parsed"),  # changed
        (DAY1 + timedelta(days=4), finance_values(scale=2), "parsed"),  # unchanged
    ]
    trimmed = MemorySession()
    await _write_days(trimmed, schedule)
    assert len(trimmed.snapshots) == 2  # only the first observation of each run

    monkeypatch.setattr(writer_module, "SKIP_UNCHANGED_PAGES", frozenset())
    full = MemorySession()
    await _write_days(full, schedule)
    assert len(full.snapshots) == 5

    seen = set()
    for offset in range(-1, 7):
        day = DAY1 + timedelta(days=offset)
        assert _reader_view(trimmed, day) == _reader_view(full, day), day
        seen.add(tuple(sorted(_reader_view(full, day)[0].items())))
    # The comparison is not vacuous: the readers do return metrics, and they change
    # when the stored values change.
    metrics, grades = _reader_view(full, DAY1)
    assert metrics and grades
    assert Decimal(metrics["revenue"]) > 0
    assert len(seen) >= 2


@pytest.mark.asyncio
async def test_a_changed_reason_with_the_same_cells_is_stored() -> None:
    session = MemorySession()
    writer = FnguideSnapshotWriter(session)
    first = await writer.write_page(
        finance_page(DAY1, [], status="no_values", reason="no_values_present")
    )
    second = await writer.write_page(
        finance_page(
            DAY1 + timedelta(days=1), [], status="no_values", reason="no_kept_items"
        )
    )
    assert (first.inserted, second.inserted) == (True, True)
