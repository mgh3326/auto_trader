"""Approved Upbit level-plan intents keep their decimal and account bounds."""

from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.execution_intent import UpbitLevelPlanIntentV3


def upbit_plan_intent():
    return {
        "schema_version": 3,
        "intent_id": str(uuid4()),
        "strategy": "level_plan.v1",
        "account": "upbit_live",
        "venue": "upbit",
        "execution_mode": "live",
        "symbol": "KRW-BTC",
        "side": "buy",
        "max_quantity_decimal": "0.01000000",
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000_000,
        "max_slippage_bps": 0,
        "expires_at": "2026-12-06T00:00:00Z",
        "inventory": {
            "position_at_authorization": "0.01500000",
            "min_position_after": "0.01500000",
            "max_position_after": "0.02500000",
        },
        "policy_version": "v1",
        "authorization_ref": "level-plan:1",
        "decision_ref": "level-plan:1",
        "level_plan": {
            "scoring_run_id": str(uuid4()),
            "batch_id": 2,
            "plan_id": 3,
            "plan_version": 4,
            "market": "upbit",
            "side": "buy",
            "account_ref": "upbit:upbit:" + "a" * 64,
            "venue": "UPBIT",
            "session": "crypto_24h",
            "invalidation_price_krw": 95_000_000,
        },
    }


def test_upbit_plan_buy_preserves_exact_quantity_and_binding():
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    assert intent.max_quantity_decimal == "0.01000000"
    assert intent.level_plan.plan_version == 4
    assert intent.level_plan.market == "upbit"


def test_upbit_reduce_cannot_authorize_more_than_held():
    data = upbit_plan_intent()
    data["side"] = "sell"
    data["level_plan"].update(
        side="reduce", invalidation_price_krw=None, leg="target", delivery="trigger"
    )
    data["inventory"]["min_position_after"] = "0.00500000"
    data["inventory"]["max_position_after"] = "0.01500000"
    UpbitLevelPlanIntentV3.model_validate(data)
    data["max_quantity_decimal"] = "0.02000000"
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_quantity_decimal", "0.010000001"),
        ("max_notional_krw", 5_000_001),
        ("limit_price_krw", 100_000_001),
        ("execution_mode", "shadow"),
    ],
)
def test_upbit_plan_rejects_unrepresentable_or_unsafe_terms(field, value):
    data = upbit_plan_intent()
    data[field] = value
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("market", "kr"),
        ("venue", "KRX"),
        ("session", "krx_regular"),
        ("account_ref", "acct_" + "a" * 32),
        ("side", "reduce"),
    ],
)
def test_upbit_plan_rejects_mismatched_binding(field, value):
    data = deepcopy(upbit_plan_intent())
    data["level_plan"][field] = value
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)
