"""hk 8471 — the only writer of ``review.order_requests`` and its results.

Both tables are append-only (a database trigger rejects UPDATE, DELETE and
TRUNCATE for every role). A request row is the idempotency claim of its
``request_id``; its result row is written at most once. Nothing here commits:
the caller owns the transaction.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")

_READ = text(
    """
    SELECT r.request_id, r.plan_id, r.plan_version, r.account, r.account_type,
           r.proposal_id, r.mock_ref, r.order_snapshot,
           res.outcome, res.detail
      FROM review.order_requests r
      LEFT JOIN review.order_request_results res ON res.request_id = r.request_id
     WHERE r.request_id = :request_id
    """
)

# hk 8493 — the mock send that held this exact reservation instance.
_READ_INTENT_OWNER = text(
    """
    SELECT r.request_id, res.outcome, res.detail
      FROM review.order_request_results res
      JOIN review.order_requests r ON r.request_id = res.request_id
     WHERE r.account = :account
       AND res.detail ->> 'reserved_intent_id' = :intent_id
     ORDER BY res.id DESC
     LIMIT 1
    """
)

_INSERT_REQUEST = text(
    """
    INSERT INTO review.order_requests (
        request_id, plan_id, plan_version, market, symbol, account,
        account_type, side, limit_price, quantity, strategy, requested_by,
        proposal_id, mock_ref, order_snapshot
    ) VALUES (
        :request_id, :plan_id, :plan_version, :market, :symbol, :account,
        :account_type, :side, :limit_price, :quantity, :strategy, :requested_by,
        :proposal_id, :mock_ref, CAST(:order_snapshot AS jsonb)
    )
    """
)

_INSERT_RESULT = text(
    """
    INSERT INTO review.order_request_results (request_id, kind, outcome, detail)
    VALUES (:request_id, :kind, :outcome, CAST(:detail AS jsonb))
    """
)


@dataclass(frozen=True, slots=True)
class NewRequest:
    request_id: str
    plan_id: int
    plan_version: int
    market: str
    symbol: str
    account: str
    account_type: str
    side: str
    limit_price: Decimal
    quantity: Decimal
    strategy: str
    requested_by: str
    proposal_id: UUID | None
    mock_ref: str | None
    order_snapshot: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class StoredRequest:
    request_id: str
    plan_id: int
    plan_version: int
    account: str
    account_type: str
    proposal_id: UUID | None
    mock_ref: str | None
    order_snapshot: Mapping[str, Any]
    #: ``None`` when the request was claimed but no result was recorded.
    outcome: str | None
    detail: Mapping[str, Any] | None


async def lock_request(db: AsyncSession, request_id: str) -> None:
    """Serialize one ``request_id`` until the transaction ends."""
    await db.execute(_LOCK, {"key": f"review.order_requests:{request_id}"})


async def read_request(db: AsyncSession, request_id: str) -> StoredRequest | None:
    row = (await db.execute(_READ, {"request_id": request_id})).first()
    if row is None:
        return None
    return StoredRequest(
        request_id=row.request_id,
        plan_id=row.plan_id,
        plan_version=row.plan_version,
        account=row.account,
        account_type=row.account_type,
        proposal_id=row.proposal_id,
        mock_ref=row.mock_ref,
        order_snapshot=row.order_snapshot,
        outcome=row.outcome,
        detail=row.detail,
    )


@dataclass(frozen=True, slots=True)
class IntentOwner:
    request_id: str
    outcome: str
    detail: Mapping[str, Any]


async def read_intent_owner(
    db: AsyncSession, *, account: str, intent_id: int
) -> IntentOwner | None:
    """The stored result of the send that held ``intent_id``, if one of ours."""
    row = (
        await db.execute(
            _READ_INTENT_OWNER, {"account": account, "intent_id": str(intent_id)}
        )
    ).first()
    if row is None:
        return None
    return IntentOwner(row.request_id, row.outcome, row.detail)


async def insert_request(db: AsyncSession, request: NewRequest) -> None:
    await db.execute(
        _INSERT_REQUEST,
        {
            "request_id": request.request_id,
            "plan_id": request.plan_id,
            "plan_version": request.plan_version,
            "market": request.market,
            "symbol": request.symbol,
            "account": request.account,
            "account_type": request.account_type,
            "side": request.side,
            "limit_price": request.limit_price,
            "quantity": request.quantity,
            "strategy": request.strategy,
            "requested_by": request.requested_by,
            "proposal_id": request.proposal_id,
            "mock_ref": request.mock_ref,
            "order_snapshot": json.dumps(dict(request.order_snapshot)),
        },
    )


async def insert_result(
    db: AsyncSession,
    *,
    request_id: str,
    kind: str,
    outcome: str,
    detail: Mapping[str, Any],
) -> None:
    await db.execute(
        _INSERT_RESULT,
        {
            "request_id": request_id,
            "kind": kind,
            "outcome": outcome,
            "detail": json.dumps(dict(detail)),
        },
    )
