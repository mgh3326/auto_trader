"""hk 8493 — map a board order request to the ledger rows its leg left.

Read-only: SELECT statements over the stored request and the mock path's own
ledger or journal. Nothing is written and no broker is called, so an unresolved
send stays unresolved here and is never sent again. A missing row is reported
as missing evidence, never as "no order". Live requests are followed through
their board proposal, not here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.mock_strategy import MockStrategyOrder
from app.models.review import KISMockOrderLedger
from app.services.order_requests import mock as mock_paths
from app.services.order_requests import store as request_store

_ALPACA_LEDGER = "review.mock_strategy_orders"
_KIS_LEDGER = "review.kis_mock_order_ledger"
_KIWOOM_ACCOUNTS = {
    "kiwoom_mock": "kiwoom_mock",
    "kiwoom_mock_us": "kiwoom_mock_us",
}


def _text(value: object) -> str | None:
    return None if value is None else str(value)


async def _alpaca_evidence(
    db: AsyncSession, request: request_store.StoredRequest
) -> tuple[list[dict[str, Any]], str | None]:
    rows = (
        await db.scalars(
            select(MockStrategyOrder).where(
                MockStrategyOrder.venue == "alpaca_paper",
                MockStrategyOrder.client_order_id == request.mock_ref,
            )
        )
    ).all()
    evidence = [
        {
            "ledger": _ALPACA_LEDGER,
            "client_order_id": row.client_order_id,
            "status": row.status,
            "broker_order_bound": row.broker_order_id is not None,
            "filled_qty": row.meta.get("filled_qty"),
            "broker_status": row.meta.get("broker_status"),
            "no_order_proven": row.meta.get("no_order_proven") is True,
        }
        for row in rows
    ]
    return evidence, None if evidence else "no_ledger_row"


async def _kis_evidence(
    db: AsyncSession,
    request: request_store.StoredRequest,
) -> tuple[list[dict[str, Any]], str | None]:
    ledger_id = (request.detail or {}).get("ledger_id")
    if type(ledger_id) is int:
        match = KISMockOrderLedger.id == ledger_id
    elif request.mock_ref is not None:
        match = (
            KISMockOrderLedger.extra_metadata["board_request_ref"].astext
            == request.mock_ref
        )
    else:
        return [], "no_stored_reference"
    rows = (
        await db.scalars(
            select(KISMockOrderLedger).where(match).order_by(KISMockOrderLedger.id)
        )
    ).all()
    evidence = [
        {
            "ledger": _KIS_LEDGER,
            "ledger_id": row.id,
            "correlation_id": row.correlation_id,
            "status": row.status,
            "lifecycle_state": row.lifecycle_state,
            "broker_order_bound": bool(row.order_no),
            "quantity": _text(row.quantity),
        }
        for row in rows
    ]
    return evidence, None if evidence else "no_ledger_row"


async def _kiwoom_evidence(
    db: AsyncSession, request: request_store.StoredRequest, detail: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], str | None]:
    from app.services.kiwoom_mock_order_ledger_service import (
        PLACE_EVIDENCE_LEDGER,
        place_evidence_for_order_request,
    )

    ledger_id = detail.get("ledger_id")
    if type(ledger_id) is not int:
        ledger_id = None
    if ledger_id is None and request.mock_ref is None:
        return [], "no_stored_reference"
    rows = await place_evidence_for_order_request(
        db,
        account_mode=_KIWOOM_ACCOUNTS[request.account],
        ledger_id=ledger_id,
        reason=mock_paths.kiwoom_send_reason(request.mock_ref)
        if request.mock_ref
        else None,
    )
    evidence = [
        {
            "ledger": PLACE_EVIDENCE_LEDGER,
            "ledger_id": row.id,
            "client_order_id": row.client_order_id,
            "status": row.status,
            "lifecycle_state": row.lifecycle_state,
            "broker_order_bound": bool(row.broker_order_id),
            "filled_qty": _text(row.filled_qty),
            "trading_day": row.trading_day,
        }
        for row in rows
    ]
    return evidence, None if evidence else "no_ledger_row"


async def _kis_evidence_request(
    db: AsyncSession,
    store: Any,
    request: request_store.StoredRequest,
    detail: Mapping[str, Any],
) -> request_store.StoredRequest | None:
    owner_id = detail.get("replayed_from")
    intent_id = detail.get(mock_paths.DUPLICATE_INTENT_ID)
    if not isinstance(owner_id, str):
        if type(intent_id) is not int:
            return None if mock_paths.DUPLICATE_INTENT_KEY in detail else request
        owner = await store.read_intent_owner(
            db, account=request.account, intent_id=intent_id
        )
        if owner is None:
            return None
        owner_id = owner.request_id
    owner_request = await store.read_request(db, owner_id)
    if owner_request is None or owner_request.account != request.account:
        return None
    return owner_request


async def read_status(
    db: AsyncSession, request_id: str, *, store: Any = request_store
) -> dict[str, Any] | None:
    """The stored request, its outcome and the ledger evidence; ``None`` if unknown."""
    request = await store.read_request(db, request_id)
    if request is None:
        return None
    detail = dict(request.detail or {})
    if request.account_type != "mock":
        state, reason, evidence = "not_applicable", "live_request", []
    else:
        if request.account == "alpaca_paper":
            evidence, reason = await _alpaca_evidence(db, request)
        elif request.account == "kis_mock":
            source = await _kis_evidence_request(db, store, request, detail)
            evidence, reason = (
                ([], "no_stored_reference")
                if source is None
                else await _kis_evidence(db, source)
            )
        else:
            evidence, reason = await _kiwoom_evidence(db, request, detail)
        state = "found" if evidence else "not_found"
    return {
        "request_id": request.request_id,
        "plan_id": request.plan_id,
        "plan_version": request.plan_version,
        "account": request.account,
        "account_type": request.account_type,
        # A claim without a result: the send may have happened.
        "outcome": request.outcome or "unresolved",
        "detail": detail,
        "mock_ref": request.mock_ref,
        "proposal_id": _text(request.proposal_id),
        "evidence_state": state,
        "evidence_reason": reason,
        "evidence": evidence,
    }
