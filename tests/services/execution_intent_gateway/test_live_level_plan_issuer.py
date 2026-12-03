"""Live plan issuance preserves plan bounds and the locked stage-one limit."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.schemas.execution_intent import LiveKisLevelPlanIntentV3
from app.services.execution_intent_gateway.level_plan_issuer import (
    IssueRequest,
    LevelPlanRefused,
    issue_level_plan_intent,
)
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    NOW,
    fake_close,
    plan_row,
)
from tests.services.execution_intent_gateway.test_level_plan_issuer import Harness


async def issue(harness, *, account_ref=ACCOUNT):
    harness.cash.read_at = NOW
    return await issue_level_plan_intent(
        harness.source,
        harness.evidence,
        harness.writer,
        request=IssueRequest(
            plan_id=90001, position=0, account_ref=account_ref, account="kis_live"
        ),
        now=NOW,
        funding=harness.funding,
        session_close=fake_close,
    )


@pytest.mark.asyncio
async def test_live_buy_caps_plan_and_binds_strategy_and_account():
    harness = Harness(plan_row(account_type="live", mock_only=False))
    result = await issue(harness)
    assert isinstance(result.intent, LiveKisLevelPlanIntentV3)
    assert result.intent.max_quantity == 100
    assert result.intent.max_notional_krw == 1_000_000
    assert result.intent.strategy == "level_plan.level-plan-v1"
    assert result.intent.account == "kis_live"
    assert result.snapshot.plan_account_ref == ACCOUNT
    assert (await issue(harness)).intent_id == result.intent_id


@pytest.mark.asyncio
async def test_nxt_requires_p2_symbol_and_exact_entry_quantity():
    row = plan_row(
        account_type="live",
        mock_only=False,
        market="kr_nxt",
        venue="NXT",
        session="nxt_pre",
        symbol="005930",
        quantity=Decimal("100"),
    )
    harness = Harness(row)
    result = await issue(harness)
    assert result.intent.max_quantity == 100 and result.intent.venue == "nxt"
    assert result.intent.level_plan.session == "nxt_pre"
    short = Harness(replace(row, quantity=Decimal("99")))
    with pytest.raises(LevelPlanRefused, match="notional_cap_exceeded"):
        await issue(short)
    unknown = Harness(replace(row, symbol="123456"))
    with pytest.raises(LevelPlanRefused, match="symbol_invalid"):
        await issue(unknown)


@pytest.mark.asyncio
async def test_live_rejects_mock_only_rows_and_price_above_p2_cap():
    mock = Harness(plan_row())
    with pytest.raises(LevelPlanRefused, match="account_type_not_mock"):
        await issue(mock)
    row = plan_row(
        account_type="live",
        mock_only=False,
        price_lower=Decimal("1500001"),
        price_upper=Decimal("1500001"),
        invalidation_price=Decimal("1400000"),
    )
    with pytest.raises(LevelPlanRefused, match="notional_cap_exceeded"):
        await issue(Harness(row))


@pytest.mark.asyncio
async def test_live_reduce_caps_quantity_without_exceeding_sellable():
    from tests.services.execution_intent_gateway.reduce_support import (
        HELD,
        opens_at_nine,
        reduce_row,
    )

    row = reduce_row(account_type="live", mock_only=False)
    harness = Harness(row)
    result = await issue_level_plan_intent(
        harness.source,
        harness.evidence,
        harness.writer,
        request=IssueRequest(
            plan_id=row.plan_id,
            position=HELD,
            account_ref=ACCOUNT,
            account="kis_live",
            delivery="pre_submit",
            leg="target",
            sellable=HELD,
        ),
        now=NOW,
        funding=harness.funding,
        session_close=fake_close,
        session_open=opens_at_nine,
    )
    assert isinstance(result.intent, LiveKisLevelPlanIntentV3)
    assert result.intent.side == "sell" and result.intent.max_quantity == 91
    assert result.intent.max_quantity <= HELD
    assert result.snapshot.level_plan_leg == "target"
    assert harness.cash.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["kis_live_disabled", "strategy_not_live", "strategy_unavailable"]
)
async def test_failed_authority_at_store_refuses_issuance(reason):
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway.store import IntentNotStorable

    harness = Harness(plan_row(account_type="live", mock_only=False))
    harness.writer.store_intent = AsyncMock(side_effect=IntentNotStorable(reason))
    with pytest.raises(LevelPlanRefused, match=reason):
        await issue(harness)
    assert harness.store.intents == {}
