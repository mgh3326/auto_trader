"""Live KIS level-plan intent shapes and stage-one limits."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.execution_intent import LiveKisLevelPlanIntentV3


def payload():
    return {
        "schema_version": 3,
        "intent_id": str(uuid4()),
        "strategy": "level_plan.v1",
        "account": "kis_live",
        "venue": "krx",
        "symbol": "005930",
        "side": "buy",
        "max_quantity": 10,
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000,
        "max_slippage_bps": 0,
        "expires_at": "2026-12-03T06:30:00+00:00",
        "inventory": {
            "position_at_authorization": 0,
            "min_position_after": 0,
            "max_position_after": 10,
        },
        "policy_version": "v1",
        "authorization_ref": "level-plan:1",
        "level_plan": {
            "scoring_run_id": str(uuid4()),
            "batch_id": 1,
            "plan_id": 1,
            "plan_version": 1,
            "market": "kr",
            "side": "buy",
            "account_ref": "acct_" + "a" * 32,
            "venue": "KRX",
            "session": "krx_regular",
            "invalidation_price_krw": 90_000,
        },
    }


@pytest.mark.parametrize(
    ("market", "venue", "session_name"),
    [
        ("kr", "KRX", "krx_regular"),
        ("kr_nxt", "NXT", "nxt_pre"),
        ("kr_nxt", "NXT", "nxt_after"),
    ],
)
def test_live_kis_binds_the_actual_level_plan_scope(market, venue, session_name):
    data = payload()
    data["venue"] = venue.lower()
    data["level_plan"].update(market=market, venue=venue, session=session_name)
    assert LiveKisLevelPlanIntentV3.model_validate(data).level_plan.market == market


def test_live_kis_refuses_a_mismatched_scope():
    data = payload()
    data["level_plan"].update(market="kr_nxt", venue="NXT", session="nxt_pre")
    with pytest.raises(ValidationError):
        LiveKisLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("quantity", "price", "notional", "allowed"),
    [
        (10, 100_000, 1_000_000, True),
        (11, 100_000, 1_100_000, False),
        (1, 1_500_000, 1_500_000, True),
        (1, 1_500_001, 1_500_001, False),
        (2, 500_000, 1_000_001, False),
    ],
)
def test_live_kis_intent_caps(quantity, price, notional, allowed):
    data = payload()
    data.update(
        max_quantity=quantity,
        limit_price_krw=price,
        max_notional_krw=notional,
        inventory={
            "position_at_authorization": 0,
            "min_position_after": 0,
            "max_position_after": quantity,
        },
    )
    if allowed:
        LiveKisLevelPlanIntentV3.model_validate(data)
    else:
        with pytest.raises(ValidationError):
            LiveKisLevelPlanIntentV3.model_validate(data)


def test_live_kis_reduce_cannot_authorize_a_short_position():
    data = payload()
    data.update(
        side="sell",
        inventory={
            "position_at_authorization": 9,
            "min_position_after": 0,
            "max_position_after": 9,
        },
    )
    data["level_plan"].update(
        side="reduce", invalidation_price_krw=None, leg="target", delivery="trigger"
    )
    with pytest.raises(ValidationError):
        LiveKisLevelPlanIntentV3.model_validate(data)
