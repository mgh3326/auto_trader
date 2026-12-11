"""hk 8730: the natural-grain screener functions equal the pre-8730 column-layout ones.

Both read the same invented page. The old functions see the provider's cells
(``section`` / ``column_key`` / ``column_label``, from the parser's ``values``); the new
ones see the facts the parser derived from those cells. The metrics must be identical,
including where a figure is missing, ambiguous or filtered out by the month rule.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.services.kr_screener.financials import (
    fnguide_annual_roe,
    fnguide_grade_metrics,
)
from app.services.kr_screener.fnguide import fnguide_metrics
from app.services.kr_screener import financials as new_financials
from tests.services.financial_data import _pages as pages
from tests.services.financial_data import legacy_fnguide_oracle as legacy

pytestmark = pytest.mark.unit

CAP = Decimal("500000000000")

_METRIC_ITEMS = {
    "finIncome": {
        "매출액(수익)",
        "매출총이익",
        "영업이익",
        "(지배주주지분)당기순이익",
        "법인세비용차감전계속사업이익",
        "법인세비용",
    },
    "finBalance": {
        "자산총계",
        "지배주주지분",
        "부채총계",
        "유동자산",
        "유동부채",
        "현금및현금성자산",
        "단기차입금",
        "장기차입금",
        "사채",
        "유동성장기부채",
    },
    "finCashFlow": {"영업활동으로인한현금흐름"},
    "invValueIndex": {"EPS", "EBITDA", "EV/EBITDA", "CAPEX", "FCF", "매출액"},
    "invDividend": {"DPS"},
}
_CATEGORY = {
    "finIncome": "income",
    "finBalance": "balance",
    "finCashFlow": "cashflow",
    "invValueIndex": "valuation_index",
    "invDividend": "dividend",
}


def _both(**finance_kwargs: object):
    finance = pages.parse(pages.finance_page(**finance_kwargs), "724900", "Finance")
    invest = pages.parse(pages.invest_page(), "724900", "Invest")
    return finance, invest


def _old_rows(*pages) -> list[dict]:
    return [
        {
            "section": c.section,
            "item_name": c.item_name,
            "item_qualifier": c.item_qualifier,
            "column_key": c.column_key,
            "column_label": c.column_label,
            "value_text": c.value_text,
        }
        for page in pages
        for c in page.values
    ]


def _new_rows(*pages) -> list[dict]:
    return [
        {
            "category": f.category,
            "account_name": f.account_name,
            "account_group": f.account_group,
            "period_end": f.period_end,
            "period_scope": f.period_scope,
            "value": f.value,
        }
        for page in pages
        for f in page.statements
    ]


def _metrics_pair(*pages, day: date):
    old = [
        r
        for r in _old_rows(*pages)
        if r["item_name"] in _METRIC_ITEMS.get(r["section"], set())
    ]
    new = [
        r
        for r in _new_rows(*pages)
        if r["account_name"]
        in {
            name
            for section, names in _METRIC_ITEMS.items()
            if _CATEGORY[section] == r["category"]
            for name in names
        }
    ]
    return legacy.fnguide_metrics(old, day, CAP), fnguide_metrics(new, day, CAP)


@pytest.mark.parametrize(
    "day",
    [
        date(2026, 12, 10),
        date(2026, 10, 15),  # latest interim period (2026/09) is in the past
        date(2026, 9, 10),  # 2026/09 is the current month: filtered out
        date(2026, 1, 5),  # FY 2025/12 just closed
        date(2025, 6, 1),  # only older periods remain
    ],
)
def test_metrics_equal_on_a_full_page(day: date) -> None:
    old, new = _metrics_pair(*_both(), day=day)
    assert old, "the fixture must produce metrics"
    assert new == old


def test_metrics_equal_when_cells_are_missing_or_the_quarter_is_absent() -> None:
    for kwargs in (
        {"null_cash_2023": False},
        {"skip_balance_quarter": True},
        {"interim": False},
    ):
        old, new = _metrics_pair(*_both(**kwargs), day=date(2026, 12, 10))
        assert new == old, kwargs


def test_metrics_equal_with_a_conflicting_duplicate_account() -> None:
    _, invest = _both()
    # A second revenue line with another code and another value: ambiguous, so None.
    finance = pages.parse(_page_with_extra_revenue(), "724900", "Finance")
    old, new = _metrics_pair(finance, invest, day=date(2026, 12, 10))
    assert new == old
    assert "revenue" not in new or new["revenue"] is not None


def _page_with_extra_revenue() -> str:
    page = pages.finance_page()
    extra = pages.fin_row(
        "매출액(수익)", "299999", 99, ["1.00", "1.00", "1.00", "1.00", "1.00", "0.00"]
    )
    import json

    marker = '"data": ['
    head, tail = page.split(marker, 1)
    return head + marker + json.dumps(extra, ensure_ascii=False) + ", " + tail


def _roe_pair(day: date):
    invest = pages.parse(pages.invest_page(), "724900", "Invest")
    names = {"당기순이익(지배)", "자본총계(지배)"}
    month = f"{day.year:04d}/{day.month:02d}"
    old = [
        r
        for r in _old_rows(invest)
        if r["section"] == "invValueIndex"
        and r["column_key"] in {"VAL1", "VAL2", "VAL3", "VAL4"}
        and r["item_name"] in names
        and r["column_label"]
        and len(r["column_label"]) == 7
        and r["column_label"] < month
    ]
    new = [
        r
        for r in _new_rows(invest)
        if r["category"] == "valuation_index"
        and r["period_scope"] == "annual"
        and r["account_name"] in names
        and r["period_end"].replace(day=1) < day.replace(day=1)
    ]
    return legacy.fnguide_annual_roe(old), fnguide_annual_roe(new)


@pytest.mark.parametrize(
    "day", [date(2026, 12, 10), date(2026, 3, 1), date(2024, 5, 1)]
)
def test_annual_roe_equal(day: date) -> None:
    old, new = _roe_pair(day)
    assert new == old


def test_annual_roe_is_not_none_on_the_full_page() -> None:
    old, new = _roe_pair(date(2026, 12, 10))
    assert old is not None and new == old


@pytest.mark.parametrize(
    "day", [date(2026, 12, 10), date(2026, 1, 5), date(2024, 5, 1)]
)
def test_grade_metrics_equal(day: date) -> None:
    finance = pages.parse(pages.finance_page(), "724900", "Finance")
    month = f"{day.year:04d}/{day.month:02d}"
    old = [
        r
        for r in _old_rows(finance)
        if (r["section"], r["item_name"]) in legacy._FNGUIDE_GRADE_ACCOUNTS
        and r["column_key"] in {"VAL1", "VAL2", "VAL3", "VAL4"}
        and r["column_label"]
        and len(r["column_label"]) == 7
        and r["column_label"] < month
    ]
    new = [
        r
        for r in _new_rows(finance)
        if (r["category"], r["account_name"]) in new_financials._FNGUIDE_GRADE_ACCOUNTS
        and r["period_scope"] == "annual"
        and r["period_end"].replace(day=1) < day.replace(day=1)
    ]
    assert legacy.fnguide_grade_metrics(old, CAP) == fnguide_grade_metrics(new, CAP)
    if day.year == 2026 and day.month == 12:
        assert new, "the fixture must reach the grade metrics"
