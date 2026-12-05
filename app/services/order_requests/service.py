"""hk 8471 — preview and create an order request from one stored level plan.

``preview`` only reads. ``create`` is idempotent on ``request_id``: under a
per-id lock it replays a stored request, or validates the plan and account
(every refusal before any write) and then

* live: creates one board-channel proposal and stores the request in the same
  transaction, then publishes the approval binding. No broker call.
* mock: stores the request as a claim, sends once through the existing mock
  path, then stores the result. A claim without a result replays as
  ``unresolved`` and is never sent again.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.core.timezone import KST, now_kst
from app.services.level_plans.service import read_plan_v2
from app.services.order_requests import mock as mock_paths
from app.services.order_requests import quote as quote_reader
from app.services.order_requests import store as request_store
from app.services.order_requests.plan import (
    PlanOrder,
    PlanSnapshot,
    check_account,
    order_payload,
    plan_state_refusal,
    shape_order,
)
from app.services.order_requests.vocabulary import (
    ACCOUNTS,
    AccountSpec,
    OrderRequestRefused,
    accounts_for_market,
)

logger = logging.getLogger(__name__)

_SUCCESS_OUTCOMES = frozenset({"pending_operator_approval", "accepted"})


@dataclass(frozen=True, slots=True)
class CreateCommand:
    plan_id: int
    account: str
    request_id: str
    operator_email: str


async def _read_plan(db: AsyncSession, plan_id: int) -> PlanSnapshot | None:
    found = await read_plan_v2(db, plan_id)
    if found is None:
        return None
    return PlanSnapshot(
        market=found["market"],
        row=found["plan"],
        latest_version=found["latest_version"],
        batch_account=found["batch_account"],
    )


async def _create_proposal(db: AsyncSession, **kwargs: Any) -> UUID:
    """The one proposal writer. The caller commits."""
    from app.services.order_proposals.service import OrderProposalsService

    group = await OrderProposalsService(db).create_proposal(**kwargs)
    return group.proposal_id


async def _publish(proposal_id: UUID, now: Callable[[], datetime]) -> tuple[str, dict]:
    """Publish the board binding. Never dispatches: no auto-approve, no broker."""
    from app.services.order_proposals.approval_window import ApprovalWindowDecision
    from app.services.order_proposals.dispatch import send_proposal_for_approval
    from app.services.order_proposals.dispatch_contract import ApprovalDispatchState

    try:
        # ``notifier=None``: the board channel publishes without any message.
        result = await send_proposal_for_approval(
            proposal_id, notifier=None, now=now(), now_fn=now
        )
    except Exception as exc:  # noqa: BLE001 - the proposal is already stored
        logger.warning("order request publish: %s", type(exc).__name__)
        return "unresolved", {"error_class": type(exc).__name__}
    if isinstance(result, ApprovalWindowDecision):
        return "not_published", {"code": result.code.value}
    if result.state is ApprovalDispatchState.SENT_CURRENT:
        return "pending_operator_approval", {}
    return "not_published", {"code": result.failure_code or result.state.value}


@dataclass(frozen=True, slots=True)
class Deps:
    """Every effect of the service, replaceable in tests."""

    sessions: Callable[[], AbstractAsyncContextManager[AsyncSession]]
    now: Callable[[], datetime]
    read_plan: Callable[[AsyncSession, int], Awaitable[PlanSnapshot | None]]
    read_quote: Callable[..., Awaitable[tuple[dict | None, str | None]]]
    store: Any
    create_proposal: Callable[..., Awaitable[UUID]]
    publish: Callable[[UUID, Callable[[], datetime]], Awaitable[tuple[str, dict]]]
    mock_send: Callable[..., AbstractAsyncContextManager[mock_paths.Send]]
    board_enabled: Callable[[], bool]
    proposals_enabled: Callable[[], bool]


def default_deps() -> Deps:
    return Deps(
        sessions=AsyncSessionLocal,
        now=now_kst,
        read_plan=_read_plan,
        read_quote=quote_reader.read_stored_quote,
        store=request_store,
        create_proposal=_create_proposal,
        publish=_publish,
        mock_send=mock_paths.prepared_mock_send,
        board_enabled=lambda: settings.ORDER_APPROVAL_BOARD_ENABLED is True,
        proposals_enabled=lambda: settings.ORDER_PROPOSALS_ENABLED is True,
    )


def _plan_summary(snapshot: PlanSnapshot) -> dict[str, Any]:
    row = snapshot.row
    keys = (
        "plan_id",
        "plan_version",
        "batch_id",
        "scoring_run_id",
        "symbol",
        "state",
        "reason_code",
        "side",
        "session",
        "venue",
        "account_type",
        "mock_only",
        "rule_version",
        "expiry",
    )
    return {
        "market": snapshot.market,
        **{key: row.get(key) for key in keys},
        "latest_plan_version": snapshot.latest_version,
    }


def _refusal_for(
    order: PlanOrder | None,
    blocked: OrderRequestRefused | None,
    account: str,
    deps: Deps,
) -> OrderRequestRefused | None:
    if blocked is not None or order is None:
        return blocked
    try:
        check_account(
            order,
            account,
            board_channel_enabled=deps.board_enabled(),
            proposals_enabled=deps.proposals_enabled(),
        )
    except OrderRequestRefused as exc:
        return exc
    return None


async def preview(
    db: AsyncSession, *, plan_id: int, account: str | None, deps: Deps
) -> dict[str, Any]:
    """The order the plan would make. Reads only."""
    snapshot = await deps.read_plan(db, plan_id)
    if snapshot is None:
        raise OrderRequestRefused("plan_not_found")
    now = deps.now()
    blocked = plan_state_refusal(snapshot, now)
    order: PlanOrder | None = None
    try:
        order = shape_order(snapshot)
    except OrderRequestRefused as exc:
        blocked = blocked or exc

    accounts = []
    for name, account_type in accounts_for_market(snapshot.market):
        if snapshot.batch_account not in (None, name):
            continue
        refusal = _refusal_for(order, blocked, name, deps)
        accounts.append(
            {
                "account": name,
                "account_type": account_type,
                "refusal": None if refusal is None else refusal.to_detail(),
            }
        )
    refusal = blocked
    account_type = None
    if account is not None:
        spec = ACCOUNTS.get(account)
        account_type = None if spec is None else spec.account_type
        refusal = _refusal_for(order, blocked, account, deps)
    quote, quote_reason = await deps.read_quote(
        db, market=snapshot.market, symbol=snapshot.row["symbol"], now=now
    )
    return {
        "success": True,
        "plan": _plan_summary(snapshot),
        "accounts": accounts,
        "account": account,
        "account_type": account_type,
        "refusal": None if refusal is None else refusal.to_detail(),
        "order": None if order is None else order_payload(order),
        "quote": quote,
        "quote_reason": quote_reason,
    }


def mock_ref_of(request_id: str) -> str:
    """Our own reference of a mock send (36 characters, from the request id)."""
    return "orq-" + hashlib.sha256(request_id.encode()).hexdigest()[:32]


def _response(
    *,
    request_id: str,
    plan_id: int,
    plan_version: int,
    account: str,
    account_type: str,
    proposal_id: UUID | None,
    mock_ref: str | None,
    order: Mapping[str, Any],
    outcome: str,
    detail: Mapping[str, Any],
    replayed: bool,
) -> dict[str, Any]:
    return {
        "success": outcome in _SUCCESS_OUTCOMES,
        "request_id": request_id,
        "replayed": replayed,
        "plan_id": plan_id,
        "plan_version": plan_version,
        "account": account,
        "account_type": account_type,
        "outcome": outcome,
        "proposal_id": None if proposal_id is None else str(proposal_id),
        "approval_channel": "board" if account_type == "live" else None,
        "mock_ref": mock_ref,
        "order": dict(order),
        "detail": dict(detail),
    }


def _replay(
    stored: request_store.StoredRequest, command: CreateCommand
) -> dict[str, Any]:
    if stored.plan_id != command.plan_id or stored.account != command.account:
        raise OrderRequestRefused("request_id_conflict")
    return _response(
        request_id=stored.request_id,
        plan_id=stored.plan_id,
        plan_version=stored.plan_version,
        account=stored.account,
        account_type=stored.account_type,
        proposal_id=stored.proposal_id,
        mock_ref=stored.mock_ref,
        order=stored.order_snapshot,
        # A claim without a result: the send or publication may have happened.
        outcome=stored.outcome or "unresolved",
        detail=stored.detail or {},
        replayed=True,
    )


async def create(command: CreateCommand, *, deps: Deps) -> dict[str, Any]:
    """Create the request once; a repeated ``request_id`` replays it."""
    async with deps.sessions() as db:
        await deps.store.lock_request(db, command.request_id)
        stored = await deps.store.read_request(db, command.request_id)
        if stored is not None:
            return _replay(stored, command)
        snapshot = await deps.read_plan(db, command.plan_id)
        if snapshot is None:
            raise OrderRequestRefused("plan_not_found")
        now = deps.now()
        refusal = plan_state_refusal(snapshot, now)
        if refusal is not None:
            raise refusal
        order = shape_order(snapshot)
        spec = check_account(
            order,
            command.account,
            board_channel_enabled=deps.board_enabled(),
            proposals_enabled=deps.proposals_enabled(),
        )
        payload = order_payload(order)
        if spec.account_type == "live":
            return await _create_live(db, command, order, spec, payload, now, deps)
        return await _create_mock(db, command, order, payload, deps)


def _new_request(
    command: CreateCommand,
    order: PlanOrder,
    account_type: str,
    payload: Mapping[str, Any],
    *,
    proposal_id: UUID | None,
    mock_ref: str | None,
) -> request_store.NewRequest:
    return request_store.NewRequest(
        request_id=command.request_id,
        plan_id=order.plan_id,
        plan_version=order.plan_version,
        market=order.market,
        symbol=order.symbol,
        account=command.account,
        account_type=account_type,
        side=order.side,
        limit_price=order.limit_price,
        quantity=order.quantity,
        strategy=order.strategy,
        requested_by=f"board:{command.operator_email}",
        proposal_id=proposal_id,
        mock_ref=mock_ref,
        order_snapshot=payload,
    )


def _proposal_kwargs(
    command: CreateCommand, order: PlanOrder, spec: AccountSpec, now: datetime
) -> dict[str, Any]:
    from app.services.order_proposals.service import RungInput

    reference = {
        "request_id": command.request_id,
        "plan_id": order.plan_id,
        "plan_version": order.plan_version,
        "batch_id": order.batch_id,
        "scoring_run_id": order.scoring_run_id,
        "plan_market": order.market,
        "rule_version": order.rule_version,
        "leg": order.leg,
        "invalidation_price": (
            None if order.invalidation_price is None else str(order.invalidation_price)
        ),
        "plan_valid_until": order.expiry.isoformat(),
    }
    side_label = "매수" if order.side == "buy" else "익절 매도"
    next_midnight = (now.astimezone(KST) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return {
        "symbol": order.symbol,
        "market": spec.markets[order.market],
        "account_mode": command.account,
        "side": order.side,
        "order_type": "limit",
        "proposer": f"board:{command.operator_email}",
        "rungs": [
            RungInput(
                rung_index=0,
                side=order.side,
                quantity=order.quantity,
                limit_price=order.limit_price,
                notional=None,
            )
        ],
        "strategy": order.strategy,
        "thesis": (
            f"보드 주문 요청: 레벨 플랜 {order.plan_id} v{order.plan_version}"
            f" ({order.symbol}) {side_label} 지정가 {order.limit_price}"
        ),
        "rationale": {"order_request": reference},
        "source_asof": {"order_request": reference},
        # Never past the plan; never past the proposal default (next KST day).
        "valid_until": min(order.expiry, next_midnight),
        "approval_channel": "board",
        "now": now,
    }


async def _create_live(
    db: AsyncSession,
    command: CreateCommand,
    order: PlanOrder,
    spec: AccountSpec,
    payload: Mapping[str, Any],
    now: datetime,
    deps: Deps,
) -> dict[str, Any]:
    from app.services.order_proposals.service import OrderProposalError

    try:
        proposal_id = await deps.create_proposal(
            db, **_proposal_kwargs(command, order, spec, now)
        )
    except (OrderProposalError, ValueError) as exc:
        await db.rollback()
        raise OrderRequestRefused("proposal_refused", reason=str(exc)[:200]) from exc
    await deps.store.insert_request(
        db,
        _new_request(
            command, order, "live", payload, proposal_id=proposal_id, mock_ref=None
        ),
    )
    await db.commit()
    outcome, detail = await deps.publish(proposal_id, deps.now)
    await _record_result(deps, command.request_id, "dispatch", outcome, detail)
    return _response(
        request_id=command.request_id,
        plan_id=order.plan_id,
        plan_version=order.plan_version,
        account=command.account,
        account_type="live",
        proposal_id=proposal_id,
        mock_ref=None,
        order=payload,
        outcome=outcome,
        detail=detail,
        replayed=False,
    )


async def _create_mock(
    db: AsyncSession,
    command: CreateCommand,
    order: PlanOrder,
    payload: Mapping[str, Any],
    deps: Deps,
) -> dict[str, Any]:
    mock_ref = mock_ref_of(command.request_id)
    async with deps.mock_send(
        command.account, order, mock_ref=mock_ref, request_id=command.request_id
    ) as send:
        await deps.store.insert_request(
            db,
            _new_request(
                command, order, "mock", payload, proposal_id=None, mock_ref=mock_ref
            ),
        )
        # The claim is durable before the broker sees anything.
        await db.commit()
        outcome, detail = await _replay_duplicate(deps, command, *await send())
        await _record_result(deps, command.request_id, "mock_send", outcome, detail)
    return _response(
        request_id=command.request_id,
        plan_id=order.plan_id,
        plan_version=order.plan_version,
        account=command.account,
        account_type="mock",
        proposal_id=None,
        mock_ref=mock_ref,
        order=payload,
        outcome=outcome,
        detail=detail,
        replayed=False,
    )


async def _replay_duplicate(
    deps: Deps, command: CreateCommand, outcome: str, detail: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """A KIS mock duplicate sent nothing: answer with the first send's stored
    outcome. Unknown (in flight, another surface, a failed read) stays
    ``uncertain`` and is never sent again."""
    intent_id = detail.get(mock_paths.DUPLICATE_INTENT_ID)
    if type(intent_id) is not int:
        return outcome, detail
    try:
        async with deps.sessions() as db:
            owner = await deps.store.read_intent_owner(
                db, account=command.account, intent_id=intent_id
            )
    except Exception as exc:  # noqa: BLE001 - an unread owner is unknown
        logger.warning("order request duplicate lookup: %s", type(exc).__name__)
        return outcome, detail
    if owner is None:
        return outcome, detail
    first = {
        name: value
        for name, value in owner.detail.items()
        if name not in {mock_paths.RESERVED_INTENT_KEY, mock_paths.RESERVED_INTENT_ID}
    }
    return owner.outcome, {**first, **detail, "replayed_from": owner.request_id}


async def _record_result(
    deps: Deps, request_id: str, kind: str, outcome: str, detail: dict[str, Any]
) -> None:
    """A lost result write leaves the claim: it replays as ``unresolved``."""
    try:
        async with deps.sessions() as db:
            await deps.store.insert_result(
                db, request_id=request_id, kind=kind, outcome=outcome, detail=detail
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error("order request result write: %s", type(exc).__name__)
        detail["result_unrecorded"] = True
