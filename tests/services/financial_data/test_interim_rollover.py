"""hk 8730 review: the year-ago interim comparative after a quarter rollover."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.services.kr_screener.fnguide import _slots, fnguide_metrics

pytestmark = pytest.mark.unit

NET = "(지배주주지분)당기순이익"


def fact(category, name, period_end, scope, value):
    return {
        "category": category,
        "account_name": name,
        "account_group": "",
        "period_end": period_end,
        "period_scope": scope,
        "value": Decimal(value),
    }


def rows():
    return [
        fact("income", NET, date(2025, 12, 31), "annual", "15"),
        # Both the June and the September pages are in the append-only table.
        fact("income", NET, date(2026, 6, 30), "interim", "18"),
        fact("income", NET, date(2025, 6, 30), "interim", "7"),
        fact("income", NET, date(2026, 9, 30), "interim", "25"),
        fact("income", NET, date(2025, 9, 30), "interim", "10"),
        fact("balance", "지배주주지분", date(2026, 9, 30), "interim", "150"),
    ]


def test_the_year_ago_slot_is_the_same_quarter_one_year_earlier():
    slots = _slots(rows())
    assert slots["income", NET, "interim", date(2026, 9, 1)] == "I0"
    assert slots["income", NET, "interim", date(2025, 9, 1)] == "I1"
    assert ("income", NET, "interim", date(2026, 6, 1)) not in slots


def test_ttm_survives_a_rollover_with_both_quarters_visible():
    metrics = fnguide_metrics(rows(), date(2026, 12, 8), Decimal("30000000000"))
    assert metrics["net_income_abs"] == 30  # 15 + 25 - 10
