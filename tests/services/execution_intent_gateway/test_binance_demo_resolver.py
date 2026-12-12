"""hk 8793 acceptance item 2 (resolution) — unknown children are resolved only from
the hk 8701 ledger and, for an open row, order lookup + ``myTrades`` through hk 8701's
reconcile; nothing is ever resent."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.services.execution_intent_gateway import binance_demo_resolver as resolver
from app.services.execution_intent_gateway.binance_demo_ids import (
    e1_client_order_id,
)
from app.services.execution_intent_gateway.decisions import ChildState
from tests.services.execution_intent_gateway.binance_demo_support import (
    ACCOUNT_REF,
    FINGERPRINT,
    NOW,
)

pytestmark = pytest.mark.unit

KEY = "lps:" + "d" * 32
CID = e1_client_order_id(KEY)


def ev(state, *, broker="888", send=None, fingerprint=FINGERPRINT):
    return SimpleNamespace(
        lifecycle_state=state,
        broker_order_id=broker,
        product="spot",
        venue_host="demo-api.binance.com",
        extra_metadata={
            "source": "hk8701-binance-demo-mcp",
            "e1_claim": True,
            "send_state": send,
            "credential_fingerprint": fingerprint,
        },
    )


class FakeStore:
    def __init__(self) -> None:
        self.finished: list[dict[str, Any]] = []
        self.claim_now_exists = False

    async def finish_unclaimed(self, child_id: int, **kw: Any) -> bool:
        if self.claim_now_exists:
            return False
        return await self.finish(child_id, state=ChildState.NOT_SENT, now=kw["now"])

    async def finish(self, child_id: int, **kw: Any) -> bool:
        self.finished.append({"child_id": child_id, **kw})
        return True


class Result:
    def __init__(self, row: Any) -> None:
        self.row = row

    def scalar_one_or_none(self) -> Any:
        return self.row


class Rig:
    """Scripted ledger reads (one per lookup) and a recording reconcile."""

    def __init__(self, *reads: Any) -> None:
        self.reads = list(reads)
        self.store = FakeStore()
        self.reconciles: list[dict[str, Any]] = []
        self.reconcile_answer: dict[str, Any] = {"success": True, "results": [{}]}

    def factory(self):
        rig = self

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

            async def execute(self, statement: Any, *_: Any):
                if "SET TRANSACTION" in str(statement):
                    return Result(None)
                return Result(rig.reads.pop(0))

            async def rollback(self) -> None:
                return None

        return Session()

    async def reconcile(self, **kw: Any) -> dict[str, Any]:
        self.reconciles.append(kw)
        return self.reconcile_answer

    async def run(
        self,
        *,
        state="sending",
        apply=True,
        age=timedelta(minutes=1),
        current=ACCOUNT_REF,
        intent_ref=ACCOUNT_REF,
    ):
        row = SimpleNamespace(
            id=7,
            intent_id=uuid4(),
            state=state,
            idempotency_key=KEY,
            created_at=NOW - age,
            plan_account_ref=intent_ref,
        )
        return await resolver._resolve_one(
            row,
            store=self.store,
            session_factory=self.factory,  # type: ignore[arg-type]
            reconcile=self.reconcile,
            current=current,
            moment=NOW,
            apply=apply,
        )


@pytest.mark.asyncio
async def test_the_identity_is_the_child_key_alone() -> None:
    assert CID == e1_client_order_id(KEY) and CID.startswith("bdm-") and len(CID) == 28
    assert e1_client_order_id(KEY + "x") != CID


@pytest.mark.asyncio
async def test_a_ledger_that_already_booked_the_fill_finishes_the_child_without_reconcile() -> (
    None
):
    # The crash was between hk 8701's commit and the E1 journal finish.
    rig = Rig(ev("filled"))
    out = await rig.run()
    assert out.outcome == "accepted_by_ledger" and rig.reconciles == []
    done = rig.store.finished[0]
    assert done["state"] is ChildState.ACCEPTED and done["broker_order_id"] == "888"
    assert done["result"]["client_order_id"] == CID  # recovery keeps the identity


@pytest.mark.asyncio
async def test_a_zero_fill_terminal_order_is_sent_not_unsent() -> None:
    with_id = Rig(ev("cancelled", send="cancelled"))
    assert (await with_id.run()).outcome == "accepted_by_ledger"
    assert with_id.store.finished[0]["state"] is ChildState.ACCEPTED
    no_id = Rig(ev("cancelled", broker=None, send="cancelled"))
    out = await no_id.run()
    assert out.outcome == "sent_no_fill"
    assert no_id.store.finished[0]["state"] is ChildState.UNCERTAIN  # exposure stays


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "send_state", ["absent_at_broker", "rejected", "rejected_pre_send"]
)
async def test_only_proven_unsent_ledger_rows_release_the_child(send_state) -> None:
    rig = Rig(ev("cancelled", broker=None, send=send_state))
    out = await rig.run()
    assert out.outcome == "not_sent_by_ledger"
    assert rig.store.finished[0]["state"] is ChildState.NOT_SENT


@pytest.mark.asyncio
async def test_an_open_row_is_reconciled_then_decided_from_the_ledger() -> None:
    rig = Rig(ev("validated", broker=None, send="sending"), ev("filled"))
    out = await rig.run()
    assert rig.reconciles == [
        {"client_order_id": CID, "dry_run": False, "confirm": True}
    ]
    assert out.outcome == "accepted_by_ledger"


@pytest.mark.asyncio
async def test_an_open_row_stays_unresolved_when_the_broker_says_nothing_new() -> None:
    rig = Rig(
        ev("validated", broker=None, send="sending"),
        ev("validated", broker=None, send="sending"),
    )
    out = await rig.run()
    assert out.outcome == "unresolved" and rig.store.finished == []


@pytest.mark.asyncio
async def test_a_row_of_another_demo_account_is_never_read_through_these_credentials() -> (
    None
):
    other = "binance_spot_demo:sha256:" + "0" * 64
    rig = Rig(ev("validated", broker=None, send="sending"))
    out = await rig.run(current=other)
    assert out.outcome == "unresolved" and out.detail["reason"] == "account_mismatch"
    assert rig.reconciles == []
    # ... nor a ledger row stamped with a different credential fingerprint.
    rig = Rig(
        ev("validated", broker=None, send="sending", fingerprint="sha256:" + "1" * 64)
    )
    out = await rig.run()
    assert out.detail["reason"] == "account_mismatch" and rig.reconciles == []
    # An unreadable account is unresolved too.
    rig = Rig(ev("validated", broker=None, send="sending"))
    assert (await rig.run(current=None)).detail["reason"] == "account_mismatch"


@pytest.mark.asyncio
async def test_an_uncertain_child_is_never_rewritten() -> None:
    rig = Rig(ev("filled"))
    out = await rig.run(state="uncertain")
    assert out.outcome == "accepted_by_ledger" and rig.store.finished == []


@pytest.mark.asyncio
async def test_no_ledger_row_proves_no_send_only_when_old_enough() -> None:
    recent = Rig(None)
    out = await recent.run(age=timedelta(minutes=1))
    assert out.outcome == "unresolved" and recent.store.finished == []
    old = Rig(None)
    out = await old.run(age=timedelta(minutes=11))
    assert out.outcome == "not_sent_no_ledger_row"
    assert old.store.finished[0]["state"] is ChildState.NOT_SENT
    kept = Rig(None)
    assert (
        await kept.run(state="uncertain", age=timedelta(hours=2))
    ).outcome == "unresolved"


@pytest.mark.asyncio
async def test_preview_writes_nothing() -> None:
    rig = Rig(ev("filled"))
    out = await rig.run(apply=False)
    assert out.outcome == "accepted_by_ledger" and rig.store.finished == []
    rig = Rig(None)
    assert (await rig.run(apply=False, age=timedelta(minutes=11))).outcome == (
        "not_sent_no_ledger_row"
    )
    assert rig.store.finished == []
    rig = Rig(ev("validated", broker=None, send="sending"))
    rig.reconcile_answer = {
        "success": True,
        "results": [{"action": "record_submitted"}],
    }
    out = await rig.run(apply=False)
    assert out.outcome == "preview" and rig.reconciles[0]["dry_run"] is True


@pytest.mark.asyncio
async def test_a_failed_reconcile_is_unresolved_never_proof() -> None:
    rig = Rig(ev("validated", broker=None, send="sending"))
    rig.reconcile_answer = {"success": False, "error_code": "demo_unavailable"}
    out = await rig.run()
    assert out.outcome == "unresolved" and rig.store.finished == []


@pytest.mark.asyncio
async def test_stale_absence_does_not_release_a_new_claim() -> None:
    rig = Rig(None)
    rig.store.claim_now_exists = True  # claim committed after the candidate lookup
    resolution = await rig.run(age=timedelta(minutes=11))
    assert (resolution.outcome, rig.store.finished) == ("unresolved", [])
