"""hk 8654: the kept-item list is exactly what the readers of ``fnguide_values`` ask for.

A reader that asks for a cell outside the list would find it never stored; an entry no
reader asks for would be stored for nothing. Both fail here, so the list cannot drift
from the readers.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services.candidate_scoring import non_price
from app.services.fnguide_consensus.kept_items import (
    KEPT_ITEMS,
    KEPT_WHOLE_SECTIONS,
    is_kept,
)
from app.services.fnguide_consensus.query import REVISION_ITEMS
from app.services.kr_screener import fnguide as screener_fnguide
from app.services.kr_screener import inputs
from app.services.kr_screener.financials import _FNGUIDE_GRADE_ACCOUNTS

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
_LITERAL = re.compile(r"'([^']*)'")


def _sql(statement) -> str:
    return getattr(statement, "text", statement)


def _reader_pairs(sql: str) -> set[tuple[str, str]]:
    """(section, item) pairs a reader SQL asks for.

    The SQL is split at every ``v.section = '<name>'``; the ``v.item_name`` literals
    that follow, up to the next section, belong to that section.
    """
    pairs: set[tuple[str, str]] = set()
    parts = re.split(r"v\.section\s*=\s*'([^']+)'", sql)
    for section, body in zip(parts[1::2], parts[2::2], strict=True):
        for clause in re.finditer(
            r"v\.item_name\s*(?:=\s*'([^']+)'|IN\s*\(((?:'[^']*'|[^')])*)\))", body
        ):
            items = (
                [clause.group(1)] if clause.group(1) else _LITERAL.findall(clause[2])
            )
            pairs.update((section, item) for item in items)
    return pairs


def _kept_pairs() -> set[tuple[str, str]]:
    return {(s, i) for s, items in KEPT_ITEMS.items() for i in items}


def _all_reader_pairs() -> set[tuple[str, str]]:
    pairs = _reader_pairs(_sql(inputs._FNGUIDE))
    pairs |= _reader_pairs(_sql(inputs._FNGUIDE_ROE))
    # _FNGUIDE_FINANCE reads sections finIncome/finBalance with the names bound from
    # the grade accounts (`financials._FNGUIDE_GRADE_ACCOUNTS`).
    assert "v.item_name = ANY(:finance_names)" in _sql(inputs._FNGUIDE_FINANCE)
    pairs |= set(_FNGUIDE_GRADE_ACCOUNTS)
    return pairs


def test_the_extractor_sees_the_known_reader_cells() -> None:
    pairs = _reader_pairs(_sql(inputs._FNGUIDE))
    assert ("finIncome", "매출액(수익)") in pairs
    assert ("finCashFlow", "영업활동으로인한현금흐름") in pairs
    assert ("invValueIndex", "당기순이익(지배)") in pairs
    assert ("invDividend", "DPS") in pairs
    assert _reader_pairs(_sql(inputs._FNGUIDE_ROE)) == {
        ("invValueIndex", "당기순이익(지배)"),
        ("invValueIndex", "자본총계(지배)"),
    }


def test_every_cell_a_reader_asks_for_is_kept() -> None:
    missing = {pair for pair in _all_reader_pairs() if not is_kept(*pair)}
    assert not missing, f"readers ask for cells the writer drops: {sorted(missing)}"


def test_every_kept_cell_is_asked_for_by_a_reader() -> None:
    unused = _kept_pairs() - _all_reader_pairs()
    assert not unused, f"kept cells no reader asks for: {sorted(unused)}"


def test_the_screener_python_filters_only_use_kept_cells() -> None:
    wanted = {("finIncome", item) for item in screener_fnguide._INCOME.values()}
    wanted |= {("finBalance", item) for item in screener_fnguide._BALANCE.values()}
    wanted.add(("finCashFlow", screener_fnguide._CASHFLOW))
    source = (REPO / "app/services/kr_screener/fnguide.py").read_text(encoding="utf-8")
    for section, item in re.findall(r'(?:latest|series)\("(\w+)", "([^"]+)"', source):
        wanted.add((section, item))
    assert ("invDividend", "DPS") in wanted and ("invValueIndex", "FCF") in wanted
    assert {pair for pair in wanted if not is_kept(*pair)} == set()


def test_the_consensus_readers_read_the_consensus_section() -> None:
    assert KEPT_WHOLE_SECTIONS == {"consensus"}
    assert "v.section = 'consensus'" in non_price._CONSENSUS
    assert "v.item_name = '목표주가'" in non_price._CONSENSUS
    assert is_kept("consensus", "목표주가")
    assert all(is_kept("consensus", item) for item in REVISION_ITEMS)
    query_source = (REPO / "app/services/fnguide_consensus/query.py").read_text(
        encoding="utf-8"
    )
    assert 'FnguideValue.section == "consensus"' in query_source


def test_unread_cells_are_not_kept() -> None:
    assert not is_kept("invStockIndex", "주가")
    assert not is_kept("invDividend", "이익유보율")
    assert not is_kept("finIncome", "판매비와관리비")
    assert not is_kept("unknownSection", "EPS")


def test_no_new_reader_of_fnguide_values_appears_unnoticed() -> None:
    """Add the new reader's cells to ``kept_items`` and its file here."""
    known = {
        "app/models/__init__.py",
        "app/models/fnguide.py",
        "app/services/candidate_scoring/non_price.py",
        "app/services/fnguide_consensus/kept_items.py",
        "app/services/fnguide_consensus/query.py",
        "app/services/fnguide_consensus/writer.py",
        "app/services/kr_screener/catalog.py",
        "app/services/kr_screener/inputs.py",
    }
    found = {
        str(path.relative_to(REPO))
        for root in ("app", "scripts")
        for path in (REPO / root).rglob("*.py")
        if re.search(r"FnguideValue|fnguide_values", path.read_text(encoding="utf-8"))
    }
    assert found <= known, sorted(found - known)
