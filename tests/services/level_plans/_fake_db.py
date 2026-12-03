"""A fake async session that serves one stored level-plan batch (no database)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

CUTOFF = datetime(2026, 12, 2, 7, 52, tzinfo=UTC)
RUN_ID = "11111111-1111-4111-8111-111111111111"

BATCH = SimpleNamespace(
    id=4101,
    market="kr",
    observed_at=CUTOFF,
    cutoff_at=CUTOFF,
    session_date=date(2026, 12, 2),
    rules_version="level-plan-v1",
    params={"top_n": 20, "scoring_run_id": RUN_ID},
    watchlist_state="present",
    warnings=["registry_absent"],
    plan_count=2,
)

#: Columns the hk 8002 v2 SELECT adds; all NULL on a row stored before v2.
V2_NULLS = {
    "id": 90001,
    "batch_id": 4101,
    "scoring_run_id": None,
    "session": None,
    "venue": None,
    "account_type": None,
    "side": None,
    "rule_version": None,
    "horizon": None,
    "trigger_kind": None,
    "trigger_params": None,
    "price_method": None,
    "price_lower": None,
    "price_upper": None,
    "price_params": None,
    "scoring_board": None,
    "scoring_rank": None,
    "scoring_score": None,
    "held": None,
    "judgement": None,
    "thesis_state": None,
    "next_review_date": None,
}


def row(**overrides):
    base = {
        "symbol": "123456",
        "plan_version": 3,
        "state": "active",
        "reason_code": None,
        "rationale_codes": ["swing_support", "atr_stop"],
        "quote_currency": "KRW",
        "buy_limit_price": Decimal("10000.000000000000"),
        "buy_max_price": Decimal("10200.000000000000"),
        "quantity": Decimal("150.000000000000000000"),
        "notional": Decimal("1500000.000000000000"),
        "sell_target_price": Decimal("10900.000000000000"),
        "stop_price": Decimal("9500.000000000000"),
        "invalidation_price": Decimal("9400.000000000000"),
        "valid_until": datetime(2026, 12, 8, 14, 59, tzinfo=UTC),
        "budget": Decimal("1500000.000000000000"),
        "budget_source": "default",
        "data_cutoff": CUTOFF,
        "last_bar_at": datetime(2026, 12, 1, 6, 30, tzinfo=UTC),
        "mock_only": True,
        "atr": Decimal("200.000000000000"),
        "support_price": Decimal("9800.000000000000"),
        "resistance_price": Decimal("10800.000000000000"),
        "reason_detail": None,
        "input_sha256": "1" * 64,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def watch_row(**overrides):
    return row(
        symbol="654321",
        plan_version=1,
        state="watch",
        reason_code="scoring_run_excluded",
        rationale_codes=["scoring_run_excluded"],
        buy_limit_price=None,
        buy_max_price=None,
        quantity=None,
        notional=None,
        sell_target_price=None,
        stop_price=None,
        invalidation_price=None,
        valid_until=None,
        last_bar_at=None,
        atr=None,
        support_price=None,
        resistance_price=None,
        reason_detail="market_risk",
        input_sha256="2" * 64,
        **overrides,
    )


class _Result:
    def __init__(self, value):
        self.value = value

    def first(self):
        return self.value

    def all(self):
        return self.value


class FakeDb:
    """Answers the batch SELECT with ``BATCH`` and the row SELECT with ``rows``."""

    def __init__(self, rows, batch=BATCH):
        self.rows = rows
        self.batch = batch

    async def execute(self, statement, params=None):
        if "FROM public.level_plan_batches" in str(statement):
            return _Result(self.batch)
        return _Result(self.rows)
