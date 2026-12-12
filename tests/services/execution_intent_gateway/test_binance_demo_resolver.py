"""hk 8793 acceptance item 2 (resolution) — unknown children are resolved only by order
lookup + ``myTrades`` through hk 8701's reconcile; nothing is ever resent."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from app.services.execution_intent_gateway import binance_demo_resolver as resolver
from app.services.execution_intent_gateway.decisions import ChildState
from tests.services.execution_intent_gateway.binance_demo_support import (
    NOW,
    binance_intent,
)

pytestmark = pytest.mark.unit

CID = "bdm-" + "a" * 24


class FakeStore:
    def __init__(self) -> None:
        self.finished: list[dict[str, Any]] = []

    async def finish(self, child_id: int, **kw: Any) -> bool:
        self.finished.append({"child_id": child_id, **kw})
        return True


class FakeSession:
    def __init__(self, broker_id: str | None) -> None:
        self.broker_id = broker_id

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def scalar(self, *_: Any, **__: Any) -> str | None:
        return self.broker_id

    async def rollback(self) -> None:
        return None


async def _apply(
    answer,
    *,
    state="sending",
    apply=True,
    age=timedelta(minutes=1),
    broker_id: str | None = "888",
):
    store = FakeStore()
    outcome = await resolver._apply(
        store,  # type: ignore[arg-type]
        lambda: FakeSession(broker_id),  # type: ignore[arg-type, return-value]
        answer,
        child_id=7,
        key="lps:k",
        state=state,
        cid=CID,
        created_at=NOW - age,
        now=NOW,
        apply=apply,
    )
    return outcome, store


@pytest.mark.asyncio
async def test_an_order_found_at_the_broker_finishes_a_sending_child_accepted() -> None:
    answer = {
        "success": True,
        "results": [{"action": "record_submitted", "reason": "order_found_at_broker"}],
    }
    outcome, store = await _apply(answer)
    assert outcome.outcome == "found_at_broker"
    assert store.finished[0]["state"] is ChildState.ACCEPTED
    assert store.finished[0]["broker_order_id"] == "888"


@pytest.mark.asyncio
async def test_an_uncertain_child_is_never_rewritten() -> None:
    answer = {"success": True, "results": [{"action": "record_filled"}]}
    outcome, store = await _apply(answer, state="uncertain")
    assert outcome.outcome == "found_at_broker" and store.finished == []


@pytest.mark.asyncio
async def test_proven_absence_finishes_a_sending_child_not_sent() -> None:
    answer = {
        "success": True,
        "results": [
            {
                "action": "record_cancelled",
                "reason": "absent_at_broker_and_no_symbol_trades",
                "applied": True,
            }
        ],
    }
    outcome, store = await _apply(answer)
    assert outcome.outcome == "not_sent_absent_at_broker"
    assert store.finished[0]["state"] is ChildState.NOT_SENT
    assert store.finished[0]["refusal_reason"] == "lower_guard_refused"


@pytest.mark.asyncio
async def test_absence_is_not_proven_without_hk_8701s_rule() -> None:
    for reason in (
        "not_found_but_send_too_recent",
        "symbol_trades_present_since_send",
        "symbol_trades_truncated",
        "send_time_unknown",
    ):
        answer = {
            "success": True,
            "results": [{"action": "no_change", "reason": reason}],
        }
        outcome, store = await _apply(answer)
        assert outcome.outcome == "unresolved" and store.finished == []


@pytest.mark.asyncio
async def test_a_failed_read_is_unresolved_never_proof() -> None:
    outcome, store = await _apply({"success": False, "error_code": "demo_unavailable"})
    assert outcome.outcome == "unresolved" and store.finished == []


@pytest.mark.asyncio
async def test_no_ledger_row_proves_no_send_only_when_old_enough() -> None:
    answer = {"success": False, "error_code": "not_in_ledger"}
    recent, store = await _apply(answer, age=timedelta(minutes=1))
    assert recent.outcome == "unresolved" and store.finished == []
    old, store = await _apply(answer, age=timedelta(minutes=11))
    assert old.outcome == "not_sent_no_ledger_row"
    assert store.finished[0]["state"] is ChildState.NOT_SENT
    kept, store = await _apply(answer, state="uncertain", age=timedelta(hours=2))
    assert kept.outcome == "unresolved" and store.finished == []


@pytest.mark.asyncio
async def test_preview_writes_nothing() -> None:
    answer = {
        "success": True,
        "results": [
            {
                "action": "record_cancelled",
                "reason": "absent_at_broker_and_no_symbol_trades",
            }
        ],
    }
    outcome, store = await _apply(answer, apply=False)
    assert store.finished == []
    assert outcome.outcome == "not_sent_absent_at_broker"


def test_a_crashed_sendings_client_order_id_is_recomputed_as_hk_8701_does() -> None:
    from decimal import Decimal

    from app.services.brokers.binance.spot_demo.mcp_orders import (
        derive_client_order_id,
        normalize_intent,
    )
    from app.services.execution_intent_gateway.binance_demo_forwarder import (
        intent_key_of,
    )

    intent = binance_intent()
    key = "lps:" + "d" * 32
    expected = derive_client_order_id(
        normalize_intent(
            symbol="BTCUSDT",
            side="BUY",
            order_type="LIMIT",
            qty=Decimal("0.002"),
            price=Decimal("50000"),
            time_in_force="IOC",
            intent_key=intent_key_of(key),
        ).canonical(),
        now=NOW,
    )
    assert (
        resolver.client_order_id_for(
            intent=intent,
            child_key=key,
            quantity=Decimal("0.002"),
            price=Decimal("50000"),
            created_at=NOW,
        )
        == expected
    )
