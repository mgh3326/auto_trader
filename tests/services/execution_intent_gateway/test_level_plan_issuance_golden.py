"""hk 8459 — KRX and kis_mock level plan issuance is byte-identical.

The canonical JSON below (the exact form ``contract_digest`` hashes and the store
keeps) was captured from ``origin/main`` at ``5fa327c00``, before the issuer
learned NXT, by running the same issues through the issuer with the real XKRX
calendar. A change to any stored KRX or kis_mock intent shows up here.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.schemas.execution_intent import contract_digest
from app.services.execution_intent_gateway.level_plan_issuer import (
    IssueRequest,
    issue_level_plan_intent,
)
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    NOW,
    FakeCash,
    FakeEvidence,
    FakeSource,
    LevelTable,
    MemoryWriter,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import (
    reduce_row,
    stop_quote,
)
from tests.services.execution_intent_gateway.support import MemoryGatewayStore
from tests.services.execution_intent_gateway.test_level_plan_live_issuance import (
    LIVE_ACCOUNT_REF,
    FakeLive,
    live_row,
)

pytestmark = pytest.mark.unit

_RUN = "11111111-1111-4111-8111-111111111111"
_MOCK = "acct_" + "a" * 32
_LIVE = "acct_" + "b" * 32


def _canonical(**values: Any) -> str:
    return json.dumps(values, sort_keys=True, separators=(",", ":"))


def _buy(account: str, ref: str, quantity: int, notional: int, **binding: Any) -> str:
    return _canonical(
        account=account,
        authorization_ref=f"level-plan:{_RUN}:4101:90001",
        expires_at="2026-12-02T06:30:00Z",
        intent_id="fc728b53-4f9c-5efd-933e-18a97403738c",
        inventory={
            "max_position_after": quantity,
            "min_position_after": 0,
            "position_at_authorization": 0,
        },
        level_plan={
            "account_ref": ref,
            "batch_id": 4101,
            "invalidation_price_krw": 9400,
            "market": "kr",
            "plan_id": 90001,
            "plan_version": 3,
            "scoring_run_id": _RUN,
            "session": "krx_regular",
            "side": "buy",
            "venue": "KRX",
            **binding,
        },
        limit_price_krw=10000,
        max_notional_krw=notional,
        max_quantity=quantity,
        max_slippage_bps=200,
        model_version=None,
        policy_version="level-plan-v1",
        schema_version=3,
        side="buy",
        strategy="level_plan.level-plan-v1",
        symbol="123456",
        venue="krx",
    )


def _reduce(
    account: str,
    ref: str,
    *,
    leg: str,
    delivery: str,
    intent_id: str,
    limit: int,
    notional: int,
    quantity: int,
    **binding: Any,
) -> str:
    return _canonical(
        account=account,
        authorization_ref=f"level-plan-reduce:{_RUN}:4101:90020:{leg}",
        expires_at="2026-12-02T06:30:00Z",
        intent_id=intent_id,
        inventory={
            "max_position_after": 120,
            "min_position_after": 120 - quantity,
            "position_at_authorization": 120,
        },
        level_plan={
            "account_ref": ref,
            "batch_id": 4101,
            "delivery": delivery,
            "leg": leg,
            "market": "kr",
            "plan_id": 90020,
            "plan_version": 2,
            "scoring_run_id": _RUN,
            "session": "krx_regular",
            "side": "reduce",
            "venue": "KRX",
            **binding,
        },
        limit_price_krw=limit,
        max_notional_krw=notional,
        max_quantity=quantity,
        max_slippage_bps=0,
        model_version=None,
        policy_version="level-plan-v2-rule-1",
        schema_version=3,
        side="sell",
        strategy="level_plan.level-plan-v2-rule-1",
        symbol="123456",
        venue="krx",
    )


_TARGET_ID = "426f029a-a84c-5098-894c-b9d370e45119"
_STOP_ID = "de2d4233-141e-5fa1-983d-4f83715b3a8f"

#: name -> (row, account, request fields, canonical JSON, contract digest)
CASES: dict[str, tuple[Any, str, dict[str, Any], str, str]] = {
    "mock_buy": (
        plan_row(),
        "kis_mock",
        {},
        _buy("kis_mock", _MOCK, 150, 1_500_000),
        "11d692025701208b4bbab415976853776f02154594b9b24e02799e05da78fc8a",
    ),
    "mock_reduce_target": (
        reduce_row(),
        "kis_mock",
        {"position": 120, "sellable": 100, "delivery": "pre_submit", "leg": "target"},
        _reduce(
            "kis_mock",
            _MOCK,
            leg="target",
            delivery="pre_submit",
            intent_id=_TARGET_ID,
            limit=10900,
            notional=1_090_000,
            quantity=100,
        ),
        "0f79539e0f2b8a584d9bba14fc71473d5bd68a92bed4ff4a549de78d48da7fd5",
    ),
    "mock_reduce_stop": (
        reduce_row(),
        "kis_mock",
        {
            "position": 120,
            "sellable": 100,
            "delivery": "trigger",
            "leg": "stop",
            "quote": stop_quote(),
        },
        _reduce(
            "kis_mock",
            _MOCK,
            leg="stop",
            delivery="trigger",
            intent_id=_STOP_ID,
            limit=9610,
            notional=970_000,
            quantity=100,
        ),
        "466143d0fd75d17ac2f3dc04a26e199e80713bc4b5b1d89a4e81b017d7771f3f",
    ),
    "live_krx_buy": (
        live_row(),
        "kis_live",
        {},
        _buy("kis_live", _LIVE, 50, 500_000, delivery=None, leg=None),
        "6ef6747a824ac588afda41901fab5d072bebc557573024cbe49fb35a39b77017",
    ),
    "live_krx_reduce_target": (
        reduce_row(account_type="live", mock_only=False, quantity=80),
        "kis_live",
        {"position": 120, "sellable": 80, "delivery": "pre_submit", "leg": "target"},
        _reduce(
            "kis_live",
            _LIVE,
            leg="target",
            delivery="pre_submit",
            intent_id=_TARGET_ID,
            limit=10900,
            notional=872_000,
            quantity=80,
            invalidation_price_krw=None,
        ),
        "19c5b4a50045127d7969a185340f9ea161bfa52b5c349307c21f23fdfdbe2f9a",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CASES))
async def test_krx_and_kis_mock_issuance_is_byte_identical(name: str) -> None:
    row, account, fields, canonical, digest = CASES[name]
    store = MemoryGatewayStore(events=[])
    writer = MemoryWriter(store)
    request = {
        "plan_id": row.plan_id,
        "position": 0,
        "account_ref": ACCOUNT if account == "kis_mock" else LIVE_ACCOUNT_REF,
        "account": account,
        **fields,
    }
    await issue_level_plan_intent(
        FakeSource(LevelTable(row), store),
        FakeEvidence(),
        writer,
        request=IssueRequest(**request),
        now=NOW,
        funding=make_funding(FakeCash(), account=account),
        live=FakeLive() if account == "kis_live" else None,
    )

    (intent,) = writer.stored
    stored = json.dumps(
        intent.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    assert stored == canonical
    assert contract_digest(intent) == digest
