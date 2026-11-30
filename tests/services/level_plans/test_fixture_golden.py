"""hk 7464 — a stored plan fixture pinned to ``level-plan-v1`` values.

The fixture is synthetic (60 KR sessions with two pullbacks), so the plan below
is a rules-version lock, not a market claim.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.level_plans import rules

pytestmark = pytest.mark.unit

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "level_plans"
    / "hk7464_uptrend_daily.json"
)


def _bars() -> tuple[rules.Bar, ...]:
    doc = json.loads(FIXTURE.read_text())
    return tuple(
        rules.Bar(
            time=datetime.fromisoformat(row["date"]).replace(tzinfo=UTC),
            open=Decimal(row["open"]),
            high=Decimal(row["high"]),
            low=Decimal(row["low"]),
            close=Decimal(row["close"]),
            volume=Decimal(row["volume"]),
        )
        for row in doc["bars"]
    )


def test_the_stored_fixture_plan_is_pinned() -> None:
    cutoff = datetime(2026, 10, 31, 9, 30, tzinfo=UTC)
    plan = rules.build_plan(
        rules.PlanRequest(
            market="kr",
            symbol="005930",
            bars=_bars(),
            cutoff=cutoff,
            observed_at=cutoff,
            expires_at=datetime(2026, 11, 6, 14, 59, tzinfo=UTC),
        )
    )

    assert plan.state == "active"
    assert plan.rationale_codes == (
        "swing_support",
        "swing_resistance",
        "atr_stop",
        "support_invalidation",
        "budget_default",
        "mock_unlisted_candidate",
    )
    assert plan.buy_limit_price == Decimal("71800")
    assert plan.buy_max_price == Decimal("74100")
    assert plan.quantity == Decimal("20")
    assert plan.notional == Decimal("1436000")
    assert plan.sell_target_price == Decimal("75200")
    assert plan.stop_price == Decimal("70800")
    assert plan.invalidation_price == Decimal("70600")
    assert plan.budget == Decimal("1500000")
    assert plan.budget_source == "default"
    # No operator watchlist row: a mock level, never a live one.
    assert plan.mock_only is True
    assert plan.quote_currency == "KRW"


def test_bars_older_than_a_week_at_the_cutoff_are_stale() -> None:
    cutoff = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
    plan = rules.build_plan(
        rules.PlanRequest(
            market="kr",
            symbol="005930",
            bars=_bars(),
            cutoff=cutoff,
            observed_at=cutoff,
            expires_at=datetime(2026, 11, 20, 14, 59, tzinfo=UTC),
        )
    )
    # The newest fixture bar opens 2026-10-30, more than a week before this
    # cutoff, so no active plan is made from it.
    assert plan.state == "watch"
    assert plan.reason_code == "stale_bars"
