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


def _http_deps(harness, *, environment, refusal):
    from app.services.execution_intent_gateway.level_plan_issue_http import (
        IssueDeps,
        LiveIssueDeps,
    )

    return IssueDeps(
        source=harness.source,
        evidence=harness.evidence,
        writer=harness.writer,
        funding=harness.funding,
        cancel=None,
        account_ref=lambda: ACCOUNT,
        clock=lambda: NOW,
        session_close=fake_close,
        live=LiveIssueDeps(
            source=harness.source,
            evidence=harness.evidence,
            funding=harness.funding,
            account_ref=lambda: ACCOUNT,
            environment=environment,
            refusal=refusal,
        ),
    )


@pytest.mark.asyncio
async def test_http_issue_requires_live_switch_before_reading_plan():
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway.level_plan_issue_http import (
        IssueBody,
        LiveIssueRefused,
        issue_version,
    )

    harness = Harness(plan_row(account_type="live", mock_only=False))
    harness.source.plan = AsyncMock(side_effect=AssertionError("must not read"))
    check = AsyncMock(return_value=None)
    deps = _http_deps(harness, environment={}, refusal=check)
    with pytest.raises(LiveIssueRefused, match="kis_live_disabled"):
        await issue_version(
            deps, plan_id=90001, version=3, body=IssueBody(account="kis_live")
        )
    harness.source.plan.assert_not_awaited()
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_issue_checks_exact_strategy_even_for_existing_intent():
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway.level_plan_issue_http import (
        IssueBody,
        LiveIssueRefused,
        issue_version,
    )
    from app.services.execution_intent_gateway.live_authority import (
        KIS_LIVE_ENABLED_ENV,
    )

    harness = Harness(plan_row(account_type="live", mock_only=False))
    check = AsyncMock(return_value=None)
    deps = _http_deps(
        harness, environment={KIS_LIVE_ENABLED_ENV: "true"}, refusal=check
    )
    body = IssueBody(account="kis_live")
    first = await issue_version(deps, plan_id=90001, version=3, body=body)
    assert first["intents"][0]["status"] == "issued"
    check.assert_awaited_with("level_plan.level-plan-v1")
    check.return_value = "strategy_not_live"
    with pytest.raises(LiveIssueRefused, match="strategy_not_live"):
        await issue_version(deps, plan_id=90001, version=3, body=body)
    assert len(harness.writer.stored) == 1


@pytest.mark.asyncio
async def test_nxt_issue_requires_p2_gate_before_funding():
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway.level_plan_issue_http import (
        IssueBody,
        LiveIssueRefused,
        issue_version,
    )
    from app.services.execution_intent_gateway.live_authority import (
        KIS_LIVE_ENABLED_ENV,
    )

    row = plan_row(
        account_type="live",
        mock_only=False,
        market="kr_nxt",
        venue="NXT",
        session="nxt_pre",
        symbol="005930",
    )
    harness = Harness(row)
    deps = _http_deps(
        harness, environment={KIS_LIVE_ENABLED_ENV: "true"}, refusal=AsyncMock()
    )
    with pytest.raises(LiveIssueRefused, match="venue_unavailable"):
        await issue_version(
            deps, plan_id=90001, version=3, body=IssueBody(account="kis_live")
        )
    assert harness.writer.stored == [] and harness.cash.reads == 0


@pytest.mark.asyncio
async def test_nxt_issue_uses_p2_cutoff_for_intent_expiry():
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from app.services.execution_intent_gateway.level_plan_issue_http import (
        IssueBody,
        issue_version,
    )
    from app.services.execution_intent_gateway.live_authority import (
        KIS_LIVE_ENABLED_ENV,
    )
    from app.services.kis_live_p2_dispatch import GATE

    row = plan_row(
        account_type="live",
        mock_only=False,
        market="kr_nxt",
        venue="NXT",
        session="nxt_pre",
        symbol="005930",
    )
    harness = Harness(row)
    now = datetime(2026, 12, 1, 23, 15, tzinfo=UTC)
    harness.cash.read_at = now
    deps = replace(
        _http_deps(
            harness,
            environment={KIS_LIVE_ENABLED_ENV: "true", GATE: "true"},
            refusal=AsyncMock(return_value=None),
        ),
        clock=lambda: now,
    )
    result = await issue_version(
        deps, plan_id=90001, version=3, body=IssueBody(account="kis_live")
    )
    assert result["intents"][0]["status"] == "issued"
    assert result["intents"][0]["expires_at"].startswith("2026-12-01T23:35:00")


async def _live_reduce(harness, *, leg, sellable, cancel=None):
    from tests.services.execution_intent_gateway.reduce_support import (
        opens_at_nine,
        stop_quote,
    )

    return await issue_level_plan_intent(
        harness.source,
        harness.evidence,
        harness.writer,
        request=IssueRequest(
            plan_id=90020,
            position=80,
            account_ref=ACCOUNT,
            account="kis_live",
            delivery="pre_submit",
            leg=leg,
            sellable=sellable,
            quote=stop_quote() if leg == "stop" else None,
        ),
        now=NOW,
        funding=harness.funding,
        session_close=fake_close,
        session_open=opens_at_nine,
        cancel=cancel,
    )


async def _live_resting_target():
    from app.services.execution_intent_gateway.level_plan_issuer import trigger_child
    from tests.services.execution_intent_gateway.reduce_support import reduce_row

    harness = Harness(reduce_row(account_type="live", mock_only=False, quantity=80))
    target = await _live_reduce(harness, leg="target", sellable=80)
    child = trigger_child(target.snapshot)
    harness.sent(
        target.intent_id, child.idempotency_key, "123", quantity=child.quantity
    )
    harness.evidence.working(child.idempotency_key, "123")
    return harness, target, child


@pytest.mark.asyncio
async def test_live_stop_cancels_working_target_even_when_nothing_is_sellable():
    harness, target, child = await _live_resting_target()
    assert child.quantity == 80  # the resting target holds the entire position
    with pytest.raises(LevelPlanRefused, match="prior_order_working"):
        await _live_reduce(harness, leg="stop", sellable=0, cancel=harness.cancel)
    assert len(harness.cancelled) == 1
    assert list(harness.store.intents) == [target.intent_id]
    assert child.idempotency_key in harness.evidence.ledger


@pytest.mark.asyncio
async def test_live_reduce_does_not_restore_another_versions_sell_reservation():
    harness, _, _ = await _live_resting_target()
    current = harness.table.rows[90020]
    harness.table.rows[90020] = replace(current, plan_version=current.plan_version + 1)
    with pytest.raises(LevelPlanRefused, match="no_remaining_quantity"):
        await _live_reduce(harness, leg="stop", sellable=0, cancel=harness.cancel)
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_live_cancel_uses_new_key_only_after_proven_unsent_attempt():
    from types import SimpleNamespace

    from app.services.execution_intent_gateway.decisions import (
        ChildSnapshot,
        ChildState,
    )

    harness, target, _ = await _live_resting_target()
    keys = []

    async def cancel(request):
        keys.append(request.idempotency_key)
        if len(keys) == 1:
            child = ChildSnapshot(
                child_id=len(harness.store.children) + 1,
                idempotency_key=request.idempotency_key,
                request_digest="digest",
                action="cancel",
                target_idempotency_key=request.target_idempotency_key,
                quantity=None,
                limit_price_krw=None,
                state=ChildState.NOT_SENT,
                refusal_reason="lower_guard_refused",
                broker_order_id=None,
                result=None,
                created_at=NOW,
            )
            harness.store.children.append(child)
            harness.store._intent_of_child[child.child_id] = target.intent_id
        return SimpleNamespace(
            status="refused" if len(keys) == 1 else "accepted", reason=None
        )

    for _ in range(2):
        with pytest.raises(LevelPlanRefused, match="prior_order_working"):
            await _live_reduce(harness, leg="stop", sellable=1, cancel=cancel)
    assert len(keys) == 2 and keys[0] != keys[1]
