"""Telegram callback-query handler for order_proposals approvals (ROB-816 PR 2).

Orchestrates the whole click-to-submit flow for a single Telegram webhook
update: shape -> chat allowlist -> exact present ``update_id`` gate ->
callback-data/action parse -> exact ``callback_query.from`` dict plus required
bounded user-id gate -> downstream callback core and authorization gates.

This module owns the DB session it opens via ``service_factory`` (default
``AsyncSessionLocal``) and DOES commit -- unlike ``OrderProposalsService``/
``OrderProposalRepository``, which only flush and never commit -- because
this handler is the top-level caller, same as any MCP tool handler in this
codebase.

Commit-before-notify ordering (load-bearing): each branch (``_handle_deny``,
both branches of ``_handle_approve``, and the early-return paths) calls
``session.commit()`` for its mutating work *before* making any Telegram
``edit_message``/``send_approval_message`` call. A Telegram API failure
(rate limit, "message not found", network blip) must never roll back a
DB-recorded broker-order outcome -- nonce consumption, the commit lease,
``record_approval``, and any acked/resting/unverified/rejected rung state
from ``revalidate_and_submit`` are all committed first. All notify calls
(``edit_message``/``send_approval_message``, in addition to the existing
``answer_callback``) are themselves best-effort and never raise, as
belt-and-suspenders on top of the commit ordering.

Every broker/Telegram/DB dependency is injectable (``notifier``,
``revalidate_fn``, ``service_factory``) so tests can supply fakes; real
broker/Telegram/httpx calls are never exercised by this module's test suite.

Nonce replay prevention is load-bearing: every manual, batch, auto-veto, and
loss-cut action crosses the shared published-snapshot gate before it can consume
a nonce or reach submit/cancel. After that non-consuming snapshot gate,
approval-window checks run before nonce consumption. An expired proposal
converges through the authoritative expiry transition while leaving the nonce
unconsumed. Deny retains its existing consume-before-reject ordering.

``handle_callback_update`` never raises: Telegram's webhook contract expects a
bounded result for every update, so any unexpected exception is caught, logged,
and turned into a failure result dict. Callback queries are answered
best-effort only after the non-consuming published-binding preflight succeeds;
an invalid callback causes no external Telegram/provider/broker side effect.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.mcp_server.caller_identity import caller_agent_id_var
from app.services.fill_notification import resolve_display_name_db
from app.services.order_proposals import mandate_send
from app.services.order_proposals.alerts import send_approval_dispatch_alert
from app.services.order_proposals.approval_message import (
    _escape_markdown,
    build_approval_dispatch_messages,
    build_batch_result_message,
    build_buying_power_shortfall_text,
    build_loss_cut_confirmation_message,
    parse_callback_data,
)
from app.services.order_proposals.approval_window import (
    ApprovalWindowCode,
    ApprovalWindowDecision,
    WindowEvaluator,
    approval_window_operator_text,
    approval_window_rung_result,
    evaluate_approval_window,
    evaluate_approval_window_boundary,
    recheck_approval_window_decision,
    toss_us_extended_order_shape_applies,
    valid_until_block,
)
from app.services.order_proposals.auto_digest import (
    render_auto_digest_veto_update,
    send_order_proposal_expiry_notice,
)
from app.services.order_proposals.auto_veto import (
    TargetCancelFn,
    TargetFetchFn,
    TossVetoReconcileFn,
    acquire_auto_veto_locks,
    cancel_auto_submitted_rungs,
    classify_veto_outcome,
    reconcile_toss_auto_veto_terminal,
)
from app.services.order_proposals.broker_gateway import (
    cancel_target_order,
    fetch_target_order,
)
from app.services.order_proposals.callback_inbox.contracts import (
    validate_telegram_update_id,
    validate_telegram_user_id,
)
from app.services.order_proposals.dispatch import (
    _resolve_card_display_name,
    publish_approval_messages,
)
from app.services.order_proposals.dispatch_contract import (
    ApprovalCardKind,
    ApprovalPublication,
    CallbackEnvelope,
    build_proposal_dispatch_binding,
)
from app.services.order_proposals.errors import OrderProposalError
from app.services.order_proposals.revalidation import (
    RungOutcome,
    revalidate_and_submit,
)
from app.services.order_proposals.service import (
    OrderProposalsService,
    batch_member_block_reason,
)
from app.telegram_contract import (
    TelegramErrorClassification,
    TelegramMethodResult,
    telegram_text_length,
)

logger = logging.getLogger(__name__)

ServiceFactory = Callable[[], Any]
RevalidateFn = Callable[..., Any]
Clock = Callable[[], datetime]

# Rung states from which a direct transition to "rejected" is legal (see
# app/services/order_proposals/state_machine.py). A Telegram deny only ever
# acts on rungs that are still awaiting/undergoing submission -- rungs already
# past "submitting" (acked/resting/partially_filled) cannot be rejected
# directly and are left untouched by this handler.
_DENY_REJECTABLE_STATES = frozenset(
    {"pending_approval", "needs_reconfirm", "submitting", "unverified"}
)

_RESULT_LABELS: dict[str, str] = {
    "submitted_acked": "체결 대기(접수)",
    "submitted_resting": "주문 유지(대기)",
    "guard_blocked": "가드에 의해 차단됨",
    "unverified": "확인 불가(수동 확인 필요)",
    "error": "오류",
    "needs_reconfirm": "재확인 필요",
    "cancelled": "취소 확인",
    "expired": "제안 만료",
    "invalid_valid_until": "유효기간 오류",
    "defer_session_closed": "주문 가능 세션 아님",
    "calendar_unknown": "시장 세션 확인 불가",
    "no_executable_window": "다음 가능 세션 전 만료",
}

_BATCH_SUCCESS_RESULTS = frozenset(
    {"submitted_acked", "submitted_resting", "cancelled"}
)
_BATCH_SKIP_RESULTS = frozenset({"guard_blocked", "approval_required"})
_WINDOW_BLOCK_RESULTS = frozenset(
    {
        "expired",
        "invalid_valid_until",
        "defer_session_closed",
        "calendar_unknown",
        "no_executable_window",
    }
)
_BATCH_SKIP_RESULTS = _BATCH_SKIP_RESULTS | _WINDOW_BLOCK_RESULTS


async def _evaluate_bound_window(
    group: Any,
    *,
    rungs: Sequence[Any] | None = None,
    window_evaluator: WindowEvaluator,
    now_fn: Clock | None = None,
    now: datetime | None = None,
) -> ApprovalWindowDecision:
    if now_fn is None:
        if now is None:
            raise ValueError("approval-window boundary requires a clock")

        def now_fn() -> datetime:
            return now

    expected = (group.source_asof or {}).get("approval_window_policy_stamp")
    return await evaluate_approval_window_boundary(
        group,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
        expected_policy_stamp=str(expected) if expected is not None else None,
        rungs=rungs,
    )


async def _reject_window_callback(
    *,
    session: AsyncSession,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    decision: ApprovalWindowDecision,
    now: datetime,
    notifier: Any,
    chat_id: Any,
    message_id: int | None,
    callback_query_id: str | None,
) -> dict[str, Any]:
    if decision.code is ApprovalWindowCode.EXPIRED:
        await service.expire_mutable_rungs_if_needed(proposal_id, now=now)
    await session.commit()
    text = approval_window_operator_text(decision)
    if message_id is not None:
        await _safe_edit_message(
            notifier,
            chat_id,
            message_id,
            text,
            reply_markup={"inline_keyboard": []},
        )
    if decision.code is ApprovalWindowCode.EXPIRED:
        # ROB-1052: expiry is a notice-class event -- mirror the same text
        # to the notices destination when configured.
        await send_order_proposal_expiry_notice(notifier=notifier, text=text)
    await _safe_answer(notifier, callback_query_id, text)
    return {
        "handled": False,
        "reason": decision.code.value,
        "proposal_id": str(proposal_id),
        "approval_window": decision.to_dict(),
    }


def _serialize_rung_outcomes(outcomes: list[RungOutcome]) -> list[dict[str, Any]]:
    """Preserve the original rung index for batch summaries and audits."""
    return [
        {"rung_index": outcome.rung_index, "result": outcome.result}
        for outcome in outcomes
    ]


def _batch_result_values(approval_result: Mapping[str, Any]) -> list[str]:
    """Read structured rung results, falling back to the legacy value list."""
    structured = approval_result.get("rung_results")
    if isinstance(structured, list):
        values = [
            str(item.get("result"))
            for item in structured
            if isinstance(item, Mapping) and item.get("result") is not None
        ]
        if values:
            return values
    return [str(value) for value in approval_result.get("results") or []]


def _outcome_error_summary(outcome: RungOutcome, *, limit: int = 240) -> str | None:
    error = str((outcome.detail or {}).get("error") or "").strip()
    if not error:
        return None
    compact = " ".join(error.split())
    if len(compact) > limit:
        compact = compact[: limit - 1] + "…"
    return _escape_markdown(compact)


def _window_outcome_text(outcome: RungOutcome) -> str | None:
    payload = (outcome.detail or {}).get("approval_window")
    if not isinstance(payload, Mapping):
        return None
    code = str(payload.get("code") or "")
    if code == ApprovalWindowCode.EXPIRED.value:
        return "제안 만료"
    if code == ApprovalWindowCode.INVALID_VALID_UNTIL.value:
        return "제안 유효기간 오류"
    if code == ApprovalWindowCode.CALENDAR_UNKNOWN.value:
        return "시장 세션 확인 불가"
    if code in {
        ApprovalWindowCode.NO_EXECUTABLE_WINDOW.value,
        ApprovalWindowCode.DEFER_SESSION_CLOSED.value,
    }:
        evidence = payload.get("session_evidence")
        next_at = (
            evidence.get("next_allowed_at") if isinstance(evidence, Mapping) else None
        )
        prefix = (
            "다음 주문 가능 세션 전에 만료"
            if code == ApprovalWindowCode.NO_EXECUTABLE_WINDOW.value
            else "주문 가능 세션 아님"
        )
        return f"{prefix} — 다음 허용 세션: {next_at or '확인 불가'}"
    return None


def _generate_nonce() -> str:
    return secrets.token_urlsafe(8)


async def _safe_answer(
    notifier: Any, callback_query_id: str | None, text: str | None = None
) -> None:
    """Best-effort ``answer_callback`` that never raises.

    Called only after the published-binding preflight succeeds. A notifier
    failure must not crash the handler.
    """
    if not callback_query_id:
        return
    try:
        await notifier.answer_callback(callback_query_id, text)
    except Exception as exc:  # noqa: BLE001 - best-effort, never propagate
        logger.error(
            "order_proposals.telegram.answer_callback_failed",
            extra={"exception_type": type(exc).__name__},
        )


async def _safe_edit_message(
    notifier: Any,
    chat_id: Any,
    message_id: int,
    text: str,
    reply_markup: dict | None = None,
) -> TelegramMethodResult:
    """Best-effort ``edit_message`` that never raises.

    Belt-and-suspenders alongside the commit-before-notify ordering in
    ``_handle_deny``/``_handle_approve``: by the time this is called the
    mutating DB work for this branch is already committed, so a Telegram
    failure here must not surface as an uncaught exception (which would hit
    the top-level ``except Exception`` and misreport a successful trade
    action as ``"internal_error"``).
    """
    try:
        return await notifier.edit_message(
            chat_id, message_id, text, reply_markup=reply_markup
        )
    except Exception:  # noqa: BLE001 - best-effort, never propagate
        logger.error(
            "order_proposals.telegram.edit_message_failed",
        )
        return TelegramMethodResult.failed(
            payload_chars=telegram_text_length(text),
            failure_code="telegram_transport_error",
            error_classification=TelegramErrorClassification.TRANSPORT_ERROR,
        )


async def _alert_non_sent_callback_dispatch(
    proposal_id: uuid.UUID,
    *,
    dispatch_state: str,
    dispatch_failure_code: str,
    now: datetime,
    service_factory: ServiceFactory,
) -> dict[str, Any]:
    """Alert without hiding an already-committed callback dispatch result."""
    try:
        return (
            await send_approval_dispatch_alert(
                proposal_id,
                dispatch_state=dispatch_state,
                dispatch_failure_code=dispatch_failure_code,
                now=now,
                service_factory=service_factory,
            )
        ).as_dict()
    except Exception as exc:  # noqa: BLE001 - preserve the durable dispatch outcome
        logger.error(
            "order_proposals.approval_dispatch_alert_boundary_failed",
            extra={
                "proposal_id": str(proposal_id),
                "dispatch_state": dispatch_state,
                "dispatch_failure_code": dispatch_failure_code,
                "alert_failure_code": "approval_dispatch_alert_internal_error",
                "exception_type": type(exc).__name__,
            },
        )
        return {
            "state": "failed",
            "channel": "discord",
            "failure_code": "approval_dispatch_alert_internal_error",
            "recorded": False,
        }


async def _resolve_proposal_id(service: Any, proposal_short: str) -> uuid.UUID | None:
    """Resolve a full ``proposal_id`` from its 8-char callback-data prefix.

    The candidate pool includes terminal/superseded groups so stale Telegram
    buttons resolve to the real proposal and reach the lifecycle guard, which
    can return an explicit ``proposal_superseded_by:<id>`` reason. Zero or
    multiple prefix matches are both treated as unresolved -- fail closed
    rather than guess.
    """
    return await service.resolve_proposal_id_prefix(proposal_short)


async def _preflight_proposal_callback(
    *,
    session: AsyncSession,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    notifier: Any,
    callback_query_id: str | None,
) -> dict[str, Any] | None:
    """Run the shared non-consuming gate before any callback-side external I/O."""
    try:
        await service.preflight_published_proposal_callback(
            proposal_id, callback=callback
        )
    except OrderProposalError as exc:
        # End the read transaction without writing. Invalid bindings must not
        # trigger even a Telegram callback answer, preview, provider fetch, or
        # dry-run broker path.
        await session.commit()
        return {"handled": False, "reason": str(exc), "proposal_id": str(proposal_id)}
    await _safe_answer(notifier, callback_query_id, "처리 중")
    return None


def _build_result_summary(outcomes: list[RungOutcome]) -> str:
    if not outcomes:
        return "처리할 대기 단계가 없습니다."
    lines = ["*처리 결과*"]
    for outcome in outcomes:
        label = _RESULT_LABELS.get(outcome.result, outcome.result)
        window_text = _window_outcome_text(outcome)
        if window_text is not None:
            label = window_text
        # Merged with main's parallel fix: PR-3a's summarizer (compacted,
        # length-capped, markdown-escaped) + main's "submit_rejected"
        # fallback for error outcomes whose detail carries no error text.
        reason = _outcome_error_summary(outcome)
        if outcome.result == "error" and not reason:
            reason = "submit\\_rejected"
        if (
            reason
            and window_text is None
            and outcome.result
            in {
                "guard_blocked",
                "error",
                *_WINDOW_BLOCK_RESULTS,
            }
        ):
            label = f"{label} — {reason}"
        lines.append(f"- #{outcome.rung_index + 1}: {label}")
    return "\n".join(lines)


def _classify_batch_approval_result(
    approval_result: dict[str, Any],
) -> tuple[str, str | None]:
    """Map the reused single-approval result without hiding rung failures."""
    if not approval_result.get("handled"):
        return "skipped", str(approval_result.get("reason") or "approval_skipped")
    if approval_result.get("reason") == "needs_reconfirm":
        return "needs_reconfirm", None

    outcomes = _batch_result_values(approval_result)
    if outcomes and all(value in _BATCH_SUCCESS_RESULTS for value in outcomes):
        return "approved", None
    if outcomes and all(value in _BATCH_SKIP_RESULTS for value in outcomes):
        return "skipped", ",".join(dict.fromkeys(outcomes))
    if outcomes:
        non_success = [
            value for value in outcomes if value not in _BATCH_SUCCESS_RESULTS
        ]
        return "failed", ",".join(dict.fromkeys(non_success or outcomes))
    return "skipped", "no_rung_outcomes"


def _build_extra_reconfirm_block(reconfirm_outcomes: list[RungOutcome]) -> str:
    """Render before/after diffs for reconfirming rungs beyond the first.

    ``build_approval_message`` only accepts a single ``diff`` and renders an
    explicit before/after highlight for it (see
    ``app/services/order_proposals/approval_message.py``) -- when more than
    one rung in the same ``revalidate_and_submit`` batch comes back
    ``needs_reconfirm``, every rung after the first would otherwise have no
    visible before/after in the outgoing message. This composes a
    supplementary block (in ``telegram_callback.py``, not inside
    ``build_approval_message``, to keep that function's single-diff contract
    unchanged) listing each remaining reconfirming rung's before/after.
    """
    lines = ["*추가 재확인 필요 단계*"]
    for outcome in reconfirm_outcomes:
        detail = outcome.detail or {}
        shortfall_text = build_buying_power_shortfall_text(detail)
        if shortfall_text is not None:
            lines.append(f"- #{outcome.rung_index + 1}: {shortfall_text}")
            continue
        before = detail.get("before")
        after = detail.get("after")
        lines.append(f"- #{outcome.rung_index + 1}: 변경 전 {before} → 변경 후 {after}")
    return "\n".join(lines)


async def _handle_deny(
    *,
    session: AsyncSession,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    now: datetime,
    notifier: Any,
    chat_id: Any,
    message_id: int | None,
    callback_query_id: str | None,
    actor_channel: str = "telegram",
    actor_subject: str | None = None,
) -> dict[str, Any]:
    preflight_failure = await _preflight_proposal_callback(
        session=session,
        service=service,
        proposal_id=proposal_id,
        callback=callback,
        notifier=notifier,
        callback_query_id=callback_query_id,
    )
    if preflight_failure is not None:
        return preflight_failure
    try:
        await service.consume_published_proposal_callback(
            proposal_id, callback=callback, now=now
        )
    except OrderProposalError as exc:
        # No mutation happened above (mismatch/replay both raise before any
        # flush) -- commit anyway to release the row lock taken by
        # the common callback gate's `for_update=True` SELECT.
        await session.commit()
        return {"handled": False, "reason": str(exc), "proposal_id": str(proposal_id)}

    _group, rungs = await service.get_proposal(proposal_id)
    rejected_rungs: list[int] = []
    for rung in rungs:
        if rung.state in _DENY_REJECTABLE_STATES:
            await service.record_rejected(
                proposal_id, rung.rung_index, reason="telegram_deny", now=now
            )
            rejected_rungs.append(rung.rung_index)

    if actor_channel != "telegram":
        # Keep the cross-channel audit projection explicit even for a deny.
        # The group-level audit fields are intentionally the shared reviewer
        # provenance fields used by the existing approval ledger.
        await service.record_channel_approval(
            proposal_id,
            channel=actor_channel,
            actor_subject=actor_subject or "web:unknown",
            now=now,
        )

    # Commit the reject transitions before any Telegram call -- a notify
    # failure below must never roll back an already-recorded deny.
    await session.commit()

    if message_id is not None:
        await _safe_edit_message(notifier, chat_id, message_id, "❌ 거부됨")
    return {
        "handled": True,
        "reason": "denied",
        "proposal_id": str(proposal_id),
        "rejected_rungs": rejected_rungs,
    }


async def _edit_auto_notice_after_veto(
    *,
    notifier: Any,
    service: OrderProposalsService,
    chat_id: Any,
    message_id: int,
    proposal_id: uuid.UUID,
    outcome_text: str,
) -> None:
    """Edit the auto notice a veto tapped without burning sibling buttons.

    ROB-1052: a shared digest binds N proposals to one ``(chat_id,
    message_id)`` via ``source_asof["auto_digest"]``.  Wipe-editing that
    message would strand every sibling's live ``vc`` nonce behind a dead
    button, so a multi-member digest is re-rendered instead: the tapped
    item shows the outcome and still-live siblings keep working buttons.
    A standalone card (no or one digest member) keeps the historical
    wipe-edit exactly.
    """
    try:
        members = await service.list_auto_digest_members(
            chat_id=str(chat_id), message_id=int(message_id)
        )
    except Exception:  # noqa: BLE001 - member discovery must not lose feedback
        logger.exception(
            "order_proposals.auto_veto.digest_members_lookup_failed",
            extra={"proposal_id": str(proposal_id)},
        )
        members = []
    if len(members) <= 1:
        await _safe_edit_message(
            notifier,
            chat_id,
            message_id,
            outcome_text,
            reply_markup={"inline_keyboard": []},
        )
        return
    display_names: dict[uuid.UUID, str | None] = {}
    for group, _rungs in members:
        try:
            display_names[group.proposal_id] = await resolve_display_name_db(
                {
                    "equity_kr": "kr",
                    "equity_us": "us",
                }.get(
                    str(getattr(group, "market", "") or ""),
                    str(getattr(group, "market", "") or ""),
                ),
                str(getattr(group, "symbol", "") or ""),
            )
        except Exception:  # noqa: BLE001 - a missing label must not lose feedback
            display_names[group.proposal_id] = None
    rendered_text, keyboard = render_auto_digest_veto_update(
        members,
        vetoed_proposal_id=proposal_id,
        outcome_text=outcome_text,
        display_names=display_names,
    )
    await _safe_edit_message(
        notifier,
        chat_id,
        message_id,
        rendered_text,
        reply_markup=keyboard,
    )


async def _handle_auto_veto(
    *,
    session: AsyncSession,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    now: datetime,
    notifier: Any,
    chat_id: Any,
    message_id: int | None,
    callback_query_id: str | None = None,
    telegram_user_id: str,
    cancel_fn: TargetCancelFn,
    fetch_fn: TargetFetchFn,
    toss_reconcile_fn: TossVetoReconcileFn = reconcile_toss_auto_veto_terminal,
) -> dict[str, Any]:
    """Cancel every still-open auto-submitted rung and converge evidence."""
    preflight_failure = await _preflight_proposal_callback(
        session=session,
        service=service,
        proposal_id=proposal_id,
        callback=callback,
        notifier=notifier,
        callback_query_id=callback_query_id,
    )
    if preflight_failure is not None:
        return preflight_failure
    group, rungs = await service.get_proposal(proposal_id)
    # Match replace/cancel lock ordering: broker target advisory locks before
    # the proposal-row nonce lock, with stable ordering for multi-rung groups.
    await acquire_auto_veto_locks(service=service, group=group, rungs=rungs)
    try:
        await service.consume_published_proposal_callback(
            proposal_id, callback=callback, now=now
        )
    except OrderProposalError as exc:
        await session.commit()
        return {"handled": False, "reason": str(exc), "proposal_id": str(proposal_id)}

    group, rungs = await service.get_proposal(proposal_id)
    outcomes = await cancel_auto_submitted_rungs(
        service=service,
        group=group,
        rungs=rungs,
        now=now,
        cancel_fn=cancel_fn,
        fetch_fn=fetch_fn,
        toss_reconcile_fn=toss_reconcile_fn,
    )
    outcome_kinds = {classify_veto_outcome(outcome) for outcome in outcomes}

    await service.record_auto_veto(
        proposal_id,
        telegram_user_id=telegram_user_id,
        outcomes=outcomes,
        now=now,
    )
    await session.commit()

    # Priority order: a fill always wins (nothing left to cancel); a confirmed
    # failure (broker still shows the target open after the cancel attempt,
    # or nothing was cancellable) must not be masked by an unconfirmed rung
    # elsewhere in the same batch; "unconfirmed" only wins over the default
    # success text when no rung is a definite fill/failure.
    if "filled" in outcome_kinds:
        reason = "auto_veto_filled"
        text = "✅ 체결됨 — 취소 시점에 이미 체결된 주문입니다."
    elif "failed" in outcome_kinds:
        reason = "auto_veto_failed"
        text = "⚠️ 취소 실패 — 브로커 주문 상태를 확인해 주세요."
    elif "unconfirmed" in outcome_kinds:
        reason = "auto_veto_unconfirmed"
        text = (
            "🔍 취소 확인 중 — 브로커 취소 처리를 아직 확정하지 못했습니다. "
            "잠시 후 다시 확인해 주세요."
        )
    else:
        reason = "auto_veto_cancelled"
        text = "🛑 취소됨"
    if message_id is not None:
        await _edit_auto_notice_after_veto(
            notifier=notifier,
            service=service,
            chat_id=chat_id,
            message_id=message_id,
            proposal_id=proposal_id,
            outcome_text=text,
        )
    return {
        "handled": True,
        "reason": reason,
        "proposal_id": str(proposal_id),
        "outcomes": outcomes,
    }


async def _mandate_pre_nonce_block(
    service: OrderProposalsService,
    group: Any,
    rungs: list[Any],
    *,
    now_fn: Clock,
    principal: str | None,
) -> str | None:
    """hk 3795 T4c: refusals that must leave the single-use nonce unspent.

    For a plan-bound card: the operator principal (§3.5, authority) and the send
    boundary the fence would apply (§4.7 blocking codes, lock-free advice). For a
    ``loss_cut``: the plan's ``thesis_broken`` evidence (I14). Only ever refuses; an
    ordinary proposal returns ``None`` without any call, clock sample or read.
    """
    if getattr(group, "mandate_plan_id", None) is not None:
        block = await mandate_send.pre_nonce_refusal(
            group, rungs, now=now_fn(), principal=principal
        )
        if block is not None:
            return block
    if getattr(group, "exit_intent", None) == "loss_cut":
        return await service.mandate_loss_cut_refusal(group)
    return None


async def _handle_approve(
    *,
    session: AsyncSession,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    now: datetime,
    notifier: Any,
    chat_id: Any,
    message_id: int | None,
    callback_query_id: str | None,
    telegram_user_id: str,
    revalidate_fn: RevalidateFn,
    window_evaluator: WindowEvaluator | None = None,
    now_fn: Clock | None = None,
    loss_cut_confirmation: bool = False,
    actor_channel: str = "telegram",
    actor_subject: str | None = None,
    web_confirmation_token: str | None = None,
    service_factory: ServiceFactory = AsyncSessionLocal,
) -> dict[str, Any]:
    window_evaluator = window_evaluator or evaluate_approval_window
    now_fn = now_fn or (lambda: now)
    preflight_failure = await _preflight_proposal_callback(
        session=session,
        service=service,
        proposal_id=proposal_id,
        callback=callback,
        notifier=notifier,
        callback_query_id=callback_query_id,
    )
    if preflight_failure is not None:
        return preflight_failure
    # Lock the broker target before taking any proposal row lock. Independently
    # created proposals may point at the same manual/session order, so the
    # proposal-scoped commit lease alone cannot prevent a double mutation.
    target_group, target_rungs = await service.get_proposal(proposal_id)
    mandate_block = await _mandate_pre_nonce_block(
        service,
        target_group,
        target_rungs,
        now_fn=now_fn,
        principal=telegram_user_id if actor_channel == "telegram" else actor_subject,
    )
    if mandate_block is not None:
        await session.commit()
        return {
            "handled": False,
            "reason": mandate_block,
            "proposal_id": str(proposal_id),
        }
    await service.acquire_target_mutation_lock(target_group)

    window = await _evaluate_bound_window(
        target_group,
        rungs=target_rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    approval_now = window.observed_at
    if not window.allowed:
        return await _reject_window_callback(
            session=session,
            service=service,
            proposal_id=proposal_id,
            decision=window,
            now=approval_now,
            notifier=notifier,
            chat_id=chat_id,
            message_id=message_id,
            callback_query_id=callback_query_id,
        )

    # Session resolution may await broker/calendar I/O. Re-sample and
    # re-evaluate at the nonce boundary so an edge crossed during that lookup
    # cannot consume the single-use approval token.
    window = await _evaluate_bound_window(
        target_group,
        rungs=target_rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    approval_now = window.observed_at
    if not window.allowed:
        return await _reject_window_callback(
            session=session,
            service=service,
            proposal_id=proposal_id,
            decision=window,
            now=approval_now,
            notifier=notifier,
            chat_id=chat_id,
            message_id=message_id,
            callback_query_id=callback_query_id,
        )

    try:
        if loss_cut_confirmation:
            await service.consume_published_proposal_callback(
                proposal_id,
                callback=callback,
                telegram_user_id=telegram_user_id,
                actor_channel=actor_channel,
                actor_subject=actor_subject,
                web_confirmation_token=web_confirmation_token,
                now=approval_now,
            )
        else:
            await service.consume_published_proposal_callback(
                proposal_id,
                callback=callback,
                now=approval_now,
            )
    except OrderProposalError as exc:
        # See `_handle_deny`'s matching comment: no mutation happened above,
        # but commit anyway to release the row lock.
        await session.commit()
        return {"handled": False, "reason": str(exc), "proposal_id": str(proposal_id)}

    acquired = await service.acquire_commit_lease(proposal_id, now=approval_now)
    if not acquired:
        # Same rationale -- release the `for_update=True` lock before return.
        await session.commit()
        return {
            "handled": False,
            "reason": "lease_held",
            "proposal_id": str(proposal_id),
        }

    if actor_channel == "telegram":
        await service.record_approval(
            proposal_id, telegram_user_id=telegram_user_id, now=approval_now
        )
    else:
        await service.record_channel_approval(
            proposal_id,
            channel=actor_channel,
            actor_subject=actor_subject or telegram_user_id,
            now=approval_now,
        )

    # A rung that came back `needs_reconfirm` on a previous approve click is
    # NOT `pending_approval` -- `revalidate_and_submit` only re-enters rungs
    # currently in `pending_approval` (see revalidation.py's module
    # docstring). Without this transition, a second Approve click on the
    # reconfirm message would find every rung still parked in
    # `needs_reconfirm`, skip all of them, and silently no-op forever (ROB-816
    # final-review Finding 2). `needs_reconfirm -> pending_approval` is
    # already a legal transition in state_machine.py; nothing before this fix
    # ever triggered it.
    _current_group, current_rungs = await service.get_proposal(proposal_id)
    for current_rung in current_rungs:
        if current_rung.state == "needs_reconfirm":
            await service.transition_rung(
                proposal_id, current_rung.rung_index, new_state="pending_approval"
            )

    submit_agent_id = settings.ORDER_PROPOSALS_SUBMIT_AGENT_ID.strip() or None
    caller_agent_id_token = caller_agent_id_var.set(submit_agent_id)
    try:
        revalidate_kwargs: dict[str, Any] = {
            "service": service,
            "proposal_id": proposal_id,
            "now": approval_now,
        }
        if revalidate_fn is revalidate_and_submit:
            revalidate_kwargs.update(
                window_evaluator=window_evaluator,
                expected_policy_stamp=window.policy_stamp,
                now_fn=now_fn,
            )
        outcomes: list[RungOutcome] = await revalidate_fn(**revalidate_kwargs)
    finally:
        caller_agent_id_var.reset(caller_agent_id_token)

    window_blocked = [
        outcome for outcome in outcomes if outcome.result in _WINDOW_BLOCK_RESULTS
    ]
    all_window_blocked = bool(outcomes) and len(window_blocked) == len(outcomes)
    target_was_cancelled = any(
        bool((outcome.detail or {}).get("target_cancelled"))
        for outcome in window_blocked
    )
    zero_send_results = _WINDOW_BLOCK_RESULTS | {
        "needs_reconfirm",
        "guard_blocked",
        "approval_required",
    }
    zero_send_window_block = bool(window_blocked) and all(
        outcome.result in zero_send_results for outcome in outcomes
    )
    if zero_send_window_block and not target_was_cancelled:
        expired = any(outcome.result == "expired" for outcome in window_blocked)
        if expired:
            await service.expire_mutable_rungs_if_needed(
                proposal_id,
                now=now_fn(),
            )
        await service.restore_approval_after_window_block(
            proposal_id,
            nonce=callback.nonce,
            expired=expired,
        )
        summary = _build_result_summary(outcomes)
        await session.commit()
        if message_id is not None:
            await _safe_edit_message(
                notifier,
                chat_id,
                message_id,
                summary,
                reply_markup={"inline_keyboard": []},
            )
        first_window = window_blocked[0]
        operator_reason = _window_outcome_text(first_window)
        return {
            "handled": False,
            "reason": str(
                (first_window.detail or {}).get("error") or "approval_window_blocked"
            ),
            "operator_reason": operator_reason,
            "proposal_id": str(proposal_id),
            "results": [outcome.result for outcome in outcomes],
            "rung_results": _serialize_rung_outcomes(outcomes),
        }

    fence_retryable = [
        o
        for o in outcomes
        if o.result == "guard_blocked"
        and (o.detail or {}).get("reason") == "mandate_fence_unavailable"
    ]
    if fence_retryable and len(fence_retryable) == len(outcomes):
        # hk 3795 §4.6: a fence that timed out or could not confirm its commit sent
        # nothing, and the approval stays usable: restore the nonce and answer.
        await service.restore_approval_after_window_block(
            proposal_id, nonce=callback.nonce, expired=False
        )
        await session.commit()
        return {
            "handled": False,
            "reason": "mandate_fence_unavailable",
            "proposal_id": str(proposal_id),
            "results": [outcome.result for outcome in outcomes],
            "rung_results": _serialize_rung_outcomes(outcomes),
        }

    reconfirm_outcomes = [o for o in outcomes if o.result == "needs_reconfirm"]
    if reconfirm_outcomes:
        reconfirm_group, reconfirm_rungs = await service.get_proposal(proposal_id)
        reconfirm_window = await _evaluate_bound_window(
            reconfirm_group,
            rungs=reconfirm_rungs,
            window_evaluator=window_evaluator,
            now_fn=now_fn,
        )
        reconfirm_now = reconfirm_window.observed_at
        if not reconfirm_window.allowed:
            return await _reject_window_callback(
                session=session,
                service=service,
                proposal_id=proposal_id,
                decision=reconfirm_window,
                now=reconfirm_now,
                notifier=notifier,
                chat_id=chat_id,
                message_id=message_id,
                callback_query_id=callback_query_id,
            )
        reconfirm_window = await _evaluate_bound_window(
            reconfirm_group,
            rungs=reconfirm_rungs,
            window_evaluator=window_evaluator,
            now_fn=now_fn,
        )
        reconfirm_now = reconfirm_window.observed_at
        if not reconfirm_window.allowed:
            return await _reject_window_callback(
                session=session,
                service=service,
                proposal_id=proposal_id,
                decision=reconfirm_window,
                now=reconfirm_now,
                notifier=notifier,
                chat_id=chat_id,
                message_id=message_id,
                callback_query_id=callback_query_id,
            )
        fresh_nonce = _generate_nonce()
        await service.set_approval_nonce(proposal_id, fresh_nonce)
        group, rungs = await service.get_proposal(proposal_id)
        dispatch_attempt_id = uuid.uuid4()
        binding = build_proposal_dispatch_binding(
            proposal_id=group.proposal_id,
            nonce=fresh_nonce,
            attempt_id=dispatch_attempt_id,
            card_kind=ApprovalCardKind.RECONFIRM,
            current_membership_revision=(group.approval_dispatch_membership_revision),
        )
        suffix_blocks: list[str] = []
        # `build_approval_message` only renders an explicit diff for the
        # first reconfirming rung -- surface every other reconfirming rung's
        # before/after here so a multi-rung reconfirm batch never silently
        # drops a rung's change (Finding 2, gap #1).
        if len(reconfirm_outcomes) > 1:
            suffix_blocks.append(_build_extra_reconfirm_block(reconfirm_outcomes[1:]))
        # Rungs in the same batch that did NOT come back `needs_reconfirm`
        # (e.g. one rung submitted while another needs reconfirmation) would
        # otherwise never be reported anywhere, since this branch
        # short-circuits before `_build_result_summary` runs below (Finding
        # 2, gap #2).
        other_outcomes = [o for o in outcomes if o.result != "needs_reconfirm"]
        if other_outcomes:
            suffix_blocks.append(_build_result_summary(other_outcomes))
        messages = build_approval_dispatch_messages(
            group=group,
            rungs=rungs,
            diff=reconfirm_outcomes[0].detail,
            suffix_blocks=suffix_blocks,
            display_name=await _resolve_card_display_name(group),
            binding=binding,
        )
        send_window = await _evaluate_bound_window(
            group,
            rungs=rungs,
            window_evaluator=window_evaluator,
            now_fn=now_fn,
        )
        if not send_window.allowed:
            if send_window.code is ApprovalWindowCode.EXPIRED:
                await service.expire_mutable_rungs_if_needed(
                    proposal_id,
                    now=send_window.observed_at,
                )
            await service.restore_approval_after_window_block(
                proposal_id,
                nonce=fresh_nonce,
                expired=send_window.code is ApprovalWindowCode.EXPIRED,
            )
            if send_window.code is not ApprovalWindowCode.EXPIRED:
                await service.clear_approval_nonce(
                    proposal_id,
                    expected_nonce=fresh_nonce,
                )
            await session.commit()
            rejection_text = approval_window_operator_text(send_window)
            if message_id is not None:
                await _safe_edit_message(
                    notifier,
                    chat_id,
                    message_id,
                    rejection_text,
                    reply_markup={"inline_keyboard": []},
                )
            return {
                "handled": False,
                "reason": send_window.code.value,
                "proposal_id": str(proposal_id),
                "approval_window": send_window.to_dict(),
                "results": [outcome.result for outcome in outcomes],
                "rung_results": _serialize_rung_outcomes(outcomes),
            }
        await service.start_approval_dispatch(
            proposal_id,
            attempt_id=dispatch_attempt_id,
            binding=binding,
            now=send_window.observed_at,
            payload_chars=messages.payload_chars,
            context_message_count=len(messages.context_messages),
        )

        # Commit the fresh nonce + record_approval + revalidate_and_submit's
        # rung-state transitions before any Telegram call -- a notify
        # failure below must never roll back real broker-order evidence.
        await session.commit()

        if message_id is not None:
            shortfall_notice = build_buying_power_shortfall_text(
                reconfirm_outcomes[0].detail or {}
            )
            await _safe_edit_message(
                notifier,
                chat_id,
                message_id,
                (
                    f"⚠️ 재확인 필요 — {shortfall_notice}"
                    if shortfall_notice is not None
                    else "⚠️ 재확인 필요 — 아래 새 메시지를 확인해 주세요."
                ),
            )
        publication = await publish_approval_messages(
            notifier=notifier,
            messages=messages,
            chat_id=str(chat_id),
        )
        dispatch_result = await service.finish_approval_dispatch(
            proposal_id,
            attempt_id=dispatch_attempt_id,
            publication=publication,
            chat_id=str(chat_id),
            now=send_window.observed_at,
            approval_window_policy_stamp=send_window.policy_stamp,
        )
        await session.commit()
        operator_alert = None
        if not dispatch_result.ok:
            operator_alert = await _alert_non_sent_callback_dispatch(
                proposal_id,
                dispatch_state=dispatch_result.state.value,
                dispatch_failure_code=(
                    dispatch_result.failure_code or "approval_dispatch_failed"
                ),
                now=send_window.observed_at,
                service_factory=service_factory,
            )
        new_message_id = dispatch_result.message_id if dispatch_result.ok else None
        return {
            "handled": True,
            "reason": "needs_reconfirm",
            "proposal_id": str(proposal_id),
            "new_message_id": new_message_id,
            "approval_dispatch": dispatch_result.as_dict(),
            "operator_alert": operator_alert,
            "results": [outcome.result for outcome in outcomes],
            "rung_results": _serialize_rung_outcomes(outcomes),
        }

    summary = _build_result_summary(outcomes)

    # Commit record_approval + revalidate_and_submit's rung-state
    # transitions (acked/resting/unverified/rejected) before any Telegram
    # call -- same rationale as the reconfirm branch above.
    await session.commit()

    if message_id is not None:
        await _safe_edit_message(notifier, chat_id, message_id, summary)
    return {
        "handled": not all_window_blocked,
        "reason": (
            str(
                (window_blocked[0].detail or {}).get("error")
                or "approval_window_blocked"
            )
            if all_window_blocked
            else "approved_with_window_block"
            if window_blocked
            else "approved"
        ),
        "proposal_id": str(proposal_id),
        "results": [outcome.result for outcome in outcomes],
        "rung_results": _serialize_rung_outcomes(outcomes),
    }


async def _handle_batch_approve(
    *,
    service_factory: ServiceFactory,
    batch_short: str,
    callback: CallbackEnvelope,
    now: datetime,
    notifier: Any,
    chat_id: Any,
    message_id: int | None,
    callback_query_id: str | None = None,
    telegram_user_id: str,
    revalidate_fn: RevalidateFn,
    window_evaluator: WindowEvaluator,
    now_fn: Clock,
) -> dict[str, Any]:
    """Consume one batch trigger and process every frozen member independently."""
    async with service_factory() as session:
        service = OrderProposalsService(session)
        await service.acquire_approval_batch_chat_lock(str(chat_id))
        batch_id = await service.resolve_approval_batch_id_prefix(batch_short)
        if batch_id is None:
            await session.commit()
            return {"handled": False, "reason": "approval_batch_not_found"}

        gate_now = now_fn()
        try:
            # Validate the #1646 publication owner/membership/nonce snapshot
            # before any calendar lookup or Telegram callback answer. An
            # expired batch may proceed only far enough to converge an expired
            # member; the consuming gate below still rejects the batch TTL.
            await service.preflight_published_batch_callback(
                batch_id,
                callback=callback,
                chat_id=str(chat_id),
                now=gate_now,
                allow_expired=True,
            )
        except OrderProposalError as exc:
            await session.commit()
            return {"handled": False, "reason": str(exc)}

        batch, proposals = await service.get_approval_batch_display(
            batch_id,
            for_update=True,
        )
        gate_now = now_fn()
        batch_expired = gate_now >= batch.expires_at
        if len(proposals) < 2:
            await session.commit()
            return {"handled": False, "reason": "approval_batch_too_small"}
        for group, member_rungs in proposals:
            mandate_block = await _mandate_pre_nonce_block(
                service,
                group,
                member_rungs,
                now_fn=lambda: gate_now,
                principal=telegram_user_id,
            )
            if mandate_block is not None:
                await session.commit()
                return {"handled": False, "reason": mandate_block}
        member_expired = False
        for group, _rungs in proposals:
            validity_block = valid_until_block(group.valid_until, now=gate_now)
            if (
                validity_block is not None
                and validity_block[0] is ApprovalWindowCode.EXPIRED
            ):
                member_expired = True
                break
        if batch_expired and not member_expired:
            # A stale batch TTL must not produce Telegram/provider side
            # effects. Continue only when the batch deadline was bounded by a
            # member's valid_until so that member can durably converge to
            # expired without consuming either nonce.
            await session.commit()
            return {"handled": False, "reason": "approval_batch_expired"}
        await _safe_answer(notifier, callback_query_id, "처리 중")

        preflight: list[tuple[Any, list[Any], str | None, ApprovalWindowDecision]] = []
        batch_window_blocked = False
        for group, rungs in proposals:
            block_reason = batch_member_block_reason(group, rungs, now=gate_now)
            decision = await _evaluate_bound_window(
                group, rungs=rungs, window_evaluator=window_evaluator, now_fn=now_fn
            )
            gate_now = decision.observed_at
            if block_reason is not None or not decision.allowed:
                batch_window_blocked = True
            preflight.append((group, rungs, block_reason, decision))

        if not batch_window_blocked:
            # The calendar lookups above are awaited member-by-member. Repeat
            # the exact frozen set at the nonce boundary so an open/expiry
            # boundary crossed while evaluating a large batch cannot consume
            # the batch trigger on stale evidence.
            gate_now = now_fn()
            preflight = []
            for group, rungs in proposals:
                block_reason = batch_member_block_reason(
                    group,
                    rungs,
                    now=gate_now,
                )
                decision = await _evaluate_bound_window(
                    group,
                    rungs=rungs,
                    window_evaluator=window_evaluator,
                    now_fn=now_fn,
                )
                gate_now = decision.observed_at
                if block_reason is not None or not decision.allowed:
                    batch_window_blocked = True
                preflight.append((group, rungs, block_reason, decision))

        gate_now = now_fn()
        preflight = [
            (
                group,
                rungs,
                batch_member_block_reason(group, rungs, now=gate_now),
                recheck_approval_window_decision(group, decision, now=gate_now),
            )
            for group, rungs, _block_reason, decision in preflight
        ]
        batch_window_blocked = any(
            block_reason is not None or not decision.allowed
            for _group, _rungs, block_reason, decision in preflight
        )

        if batch_window_blocked:
            blocked_results: list[dict[str, Any]] = []
            for group, rungs, block_reason, decision in preflight:
                if decision.code is ApprovalWindowCode.EXPIRED:
                    await service.expire_mutable_rungs_if_needed(
                        group.proposal_id,
                        now=gate_now,
                    )
                if block_reason is not None:
                    reason = block_reason
                    rung_results: list[dict[str, Any]] = []
                elif not decision.allowed:
                    reason = approval_window_operator_text(decision)
                    rung_result = approval_window_rung_result(decision)
                    rung_results = [
                        {"rung_index": rung.rung_index, "result": rung_result}
                        for rung in rungs
                        if rung.state in {"pending_approval", "needs_reconfirm"}
                    ]
                else:
                    reason = "batch_atomic_window_block"
                    rung_results = []
                blocked_results.append(
                    {
                        "proposal_id": str(group.proposal_id),
                        "status": "skipped",
                        "reason": reason,
                        "rung_results": rung_results,
                    }
                )
            await session.commit()
            if message_id is not None:
                await _safe_edit_message(
                    notifier,
                    chat_id,
                    message_id,
                    build_batch_result_message(
                        proposals=proposals, results=blocked_results
                    ),
                    reply_markup={"inline_keyboard": []},
                )
            return {
                "handled": False,
                "reason": "BATCH_WINDOW_BLOCKED",
                "batch_id": str(batch_id),
                "results": blocked_results,
            }

        if batch_expired:
            await session.commit()
            if message_id is not None:
                await _safe_edit_message(
                    notifier,
                    chat_id,
                    message_id,
                    "⌛ 일괄 승인 만료",
                    reply_markup={"inline_keyboard": []},
                )
            await send_order_proposal_expiry_notice(
                notifier=notifier, text="⌛ 일괄 승인 만료"
            )
            return {"handled": False, "reason": "approval_batch_expired"}

        try:
            _batch, members = await service.consume_approval_batch_nonce(
                batch_id,
                callback=callback,
                chat_id=str(chat_id),
                telegram_user_id=telegram_user_id,
                now=gate_now,
                expected_members=tuple(
                    (group.proposal_id, str(group.approval_nonce or ""))
                    for group, _rungs in proposals
                ),
            )
        except OrderProposalError as exc:
            await session.commit()
            if str(exc) == "approval_batch_expired" and message_id is not None:
                await _safe_edit_message(
                    notifier,
                    chat_id,
                    message_id,
                    "⌛ 일괄 승인 만료",
                    reply_markup={"inline_keyboard": []},
                )
            if str(exc) == "approval_batch_expired":
                await send_order_proposal_expiry_notice(
                    notifier=notifier, text="⌛ 일괄 승인 만료"
                )
            return {"handled": False, "reason": str(exc)}

        # Commit the single-use batch trigger before touching any member. A
        # crash or Telegram retry can then never execute the frozen set twice.
        await session.commit()

    now = gate_now
    results: list[dict[str, Any]] = []
    for member in members:
        member_result: dict[str, Any] = {
            "proposal_id": str(member.proposal_id),
            "status": "failed",
        }
        member_message: str | None = None
        async with service_factory() as member_session:
            member_service = OrderProposalsService(member_session)
            try:
                group, rungs = await member_service.get_proposal(member.proposal_id)
                block_reason = batch_member_block_reason(group, rungs, now=now)
                if block_reason is not None:
                    member_result.update(status="skipped", reason=block_reason)
                    member_message = (
                        f"⚠️ 일괄 승인 제외 — {_escape_markdown(block_reason)}"
                    )
                else:
                    approval_result = await _handle_approve(
                        session=member_session,
                        service=member_service,
                        proposal_id=member.proposal_id,
                        callback=CallbackEnvelope(
                            action="op",
                            subject_short=str(member.proposal_id)[:8],
                            attempt_id=member.dispatch_binding.attempt_id,
                            membership_revision=(
                                member.dispatch_binding.membership_revision
                            ),
                            membership_digest=(
                                member.dispatch_binding.membership_digest
                            ),
                            nonce=member.approval_nonce,
                        ),
                        now=now,
                        notifier=notifier,
                        chat_id=chat_id,
                        message_id=member.approval_message_id,
                        callback_query_id=None,
                        telegram_user_id=telegram_user_id,
                        revalidate_fn=revalidate_fn,
                        window_evaluator=window_evaluator,
                        now_fn=now_fn,
                        service_factory=service_factory,
                    )
                    rung_results = approval_result.get("rung_results")
                    if isinstance(rung_results, list):
                        member_result["rung_results"] = [
                            {
                                "rung_index": int(value["rung_index"]),
                                "result": str(value["result"]),
                            }
                            for value in rung_results
                            if isinstance(value, Mapping)
                            and "rung_index" in value
                            and "result" in value
                        ]
                    status, reason = _classify_batch_approval_result(approval_result)
                    member_result["status"] = status
                    operator_reason = approval_result.get("operator_reason")
                    if operator_reason:
                        reason = str(operator_reason)
                    if reason is not None:
                        member_result["reason"] = reason
                    if not approval_result.get("handled"):
                        member_message = (
                            f"⚠️ 일괄 승인 제외 — {_escape_markdown(reason)}"
                        )
            except Exception as exc:  # noqa: BLE001 - isolate each batch member
                logger.error(
                    "order_proposals.batch_member.approval_failed",
                    extra={
                        "proposal_id": str(member.proposal_id),
                        "exception_type": type(exc).__name__,
                    },
                )
                await member_session.rollback()
                member_result.update(status="failed", reason="internal_error")
                member_message = (
                    "❌ 일괄 승인 처리 실패 — 단건 승인을 다시 확인해 주세요."
                )

            # Record the member outcome before any batch-owned Telegram edit.
            # `_handle_approve` already commits its own broker/proposal work.
            try:
                await member_service.record_approval_batch_member_result(
                    member.member_id,
                    result=str(member_result["status"]),
                    detail={
                        "proposal_id": member_result["proposal_id"],
                        "reason": member_result.get("reason", ""),
                        "rung_results": ",".join(
                            f"{value['rung_index']}:{value['result']}"
                            for value in member_result.get("rung_results", [])
                        ),
                    },
                    now=now,
                )
                await member_session.commit()
            except Exception as exc:  # noqa: BLE001 - observation must not stop the batch
                logger.error(
                    "order_proposals.batch_member.result_record_failed",
                    extra={
                        "proposal_id": str(member.proposal_id),
                        "exception_type": type(exc).__name__,
                    },
                )
                await member_session.rollback()

        if member_message is not None:
            await _safe_edit_message(
                notifier,
                chat_id,
                member.approval_message_id,
                member_message,
                reply_markup={"inline_keyboard": []},
            )
        results.append(member_result)

    async with service_factory() as display_session:
        display_service = OrderProposalsService(display_session)
        _batch, proposals = await display_service.get_approval_batch_display(batch_id)
        await display_session.commit()
    if message_id is not None:
        await _safe_edit_message(
            notifier,
            chat_id,
            message_id,
            build_batch_result_message(proposals=proposals, results=results),
            reply_markup={"inline_keyboard": []},
        )
    return {
        "handled": True,
        "reason": "batch_approved",
        "batch_id": str(batch_id),
        "results": results,
    }


async def _handle_loss_cut_first_click(
    *,
    session: AsyncSession,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    now: datetime,
    notifier: Any,
    chat_id: Any,
    message_id: int | None,
    callback_query_id: str | None = None,
    telegram_user_id: str,
    actor_channel: str = "telegram",
    actor_subject: str | None = None,
    loss_cut_preview_fn: RevalidateFn,
    window_evaluator: WindowEvaluator | None = None,
    now_fn: Clock | None = None,
    service_factory: ServiceFactory = AsyncSessionLocal,
) -> dict[str, Any]:
    """Consume step one and edit the message into a bound confirmation."""
    window_evaluator = window_evaluator or evaluate_approval_window
    now_fn = now_fn or (lambda: now)
    preflight_failure = await _preflight_proposal_callback(
        session=session,
        service=service,
        proposal_id=proposal_id,
        callback=callback,
        notifier=notifier,
        callback_query_id=callback_query_id,
    )
    if preflight_failure is not None:
        return preflight_failure

    group = await service.preflight_published_proposal_callback(
        proposal_id,
        callback=callback,
    )
    # hk 3795 T4c, I14 (§5.2): the first click previews and spends the published
    # nonce, so a loss sale without its plan's thesis_broken evidence is refused here,
    # before either, and the original nonce stays unspent.
    first_click_block = await _mandate_pre_nonce_block(
        service, group, [], now_fn=now_fn, principal=None
    )
    if first_click_block is not None:
        await session.commit()
        return {
            "handled": False,
            "reason": first_click_block,
            "proposal_id": str(proposal_id),
        }
    # #1116: rung shape is immutable per proposal; read once for every gate,
    # and only when a Toss US extended session is enabled (the default key
    # keeps the exit exemption I/O-free, exactly as before).
    loss_cut_rungs = (
        (await service.get_proposal(proposal_id))[1]
        if toss_us_extended_order_shape_applies(group)
        else None
    )
    window = await _evaluate_bound_window(
        group,
        rungs=loss_cut_rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    click_now = window.observed_at
    if not window.allowed:
        return await _reject_window_callback(
            session=session,
            service=service,
            proposal_id=proposal_id,
            decision=window,
            now=click_now,
            notifier=notifier,
            chat_id=chat_id,
            message_id=message_id,
            callback_query_id=None,
        )

    # Repeat immediately before the external preview. The first calendar
    # resolution itself may have crossed a validity/session boundary.
    window = await _evaluate_bound_window(
        group,
        rungs=loss_cut_rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    click_now = window.observed_at
    if not window.allowed:
        return await _reject_window_callback(
            session=session,
            service=service,
            proposal_id=proposal_id,
            decision=window,
            now=click_now,
            notifier=notifier,
            chat_id=chat_id,
            message_id=message_id,
            callback_query_id=None,
        )

    submit_agent_id = settings.ORDER_PROPOSALS_SUBMIT_AGENT_ID.strip() or None
    caller_agent_id_token = caller_agent_id_var.set(submit_agent_id)
    try:
        evidence = await loss_cut_preview_fn(
            service=service, proposal_id=proposal_id, now=click_now
        )
    finally:
        caller_agent_id_var.reset(caller_agent_id_token)
    try:
        group = await service.preflight_published_proposal_callback(
            proposal_id,
            callback=callback,
        )
    except OrderProposalError as exc:
        await session.commit()
        return {"handled": False, "reason": str(exc), "proposal_id": str(proposal_id)}
    post_preview_window = await _evaluate_bound_window(
        group,
        rungs=loss_cut_rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    post_preview_now = post_preview_window.observed_at
    if not post_preview_window.allowed:
        return await _reject_window_callback(
            session=session,
            service=service,
            proposal_id=proposal_id,
            decision=post_preview_window,
            now=post_preview_now,
            notifier=notifier,
            chat_id=chat_id,
            message_id=message_id,
            callback_query_id=None,
        )

    post_preview_window = await _evaluate_bound_window(
        group,
        rungs=loss_cut_rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    post_preview_now = post_preview_window.observed_at
    if not post_preview_window.allowed:
        return await _reject_window_callback(
            session=session,
            service=service,
            proposal_id=proposal_id,
            decision=post_preview_window,
            now=post_preview_now,
            notifier=notifier,
            chat_id=chat_id,
            message_id=message_id,
            callback_query_id=None,
        )
    try:
        await service.consume_published_proposal_callback(
            proposal_id,
            callback=callback,
            now=post_preview_now,
        )
    except OrderProposalError as exc:
        await session.commit()
        return {"handled": False, "reason": str(exc), "proposal_id": str(proposal_id)}

    confirmation_nonce = _generate_nonce()
    web_confirmation_token = (
        secrets.token_urlsafe(32) if actor_channel == "web" else None
    )
    await service.issue_loss_cut_confirmation(
        proposal_id,
        first_nonce=callback.nonce,
        confirmation_nonce=confirmation_nonce,
        telegram_user_id=telegram_user_id,
        actor_channel=actor_channel,
        actor_subject=actor_subject,
        web_confirmation_token=web_confirmation_token,
        now=post_preview_now,
    )
    if actor_channel == "web":
        # A web ceremony has no Telegram message to edit.  Its second-step
        # capability is a browser-only opaque token, while the real callback
        # nonce stays server-side.  This commit is intentionally the complete
        # first step: a failure before it rolls back nonce consumption and
        # leaves the original Telegram card executable.
        group, _rungs = await service.get_proposal(proposal_id)
        dispatch_attempt_id = uuid.uuid4()
        binding = build_proposal_dispatch_binding(
            proposal_id=group.proposal_id,
            nonce=confirmation_nonce,
            attempt_id=dispatch_attempt_id,
            card_kind=ApprovalCardKind.LOSS_CUT_CONFIRMATION,
            current_membership_revision=group.approval_dispatch_membership_revision,
        )
        await service.start_approval_dispatch(
            proposal_id,
            attempt_id=dispatch_attempt_id,
            binding=binding,
            now=post_preview_now,
            payload_chars=0,
            context_message_count=0,
            channel="web",
        )
        await service.finish_web_approval_dispatch(
            proposal_id,
            attempt_id=dispatch_attempt_id,
            now=post_preview_now,
        )
        await session.commit()
        return {
            "handled": True,
            "reason": "loss_cut_confirmation_required",
            "proposal_id": str(proposal_id),
            "confirmation_token": web_confirmation_token,
        }
    group, rungs = await service.get_proposal(proposal_id)
    dispatch_attempt_id = uuid.uuid4()
    binding = build_proposal_dispatch_binding(
        proposal_id=group.proposal_id,
        nonce=confirmation_nonce,
        attempt_id=dispatch_attempt_id,
        card_kind=ApprovalCardKind.LOSS_CUT_CONFIRMATION,
        current_membership_revision=group.approval_dispatch_membership_revision,
    )
    text, keyboard = build_loss_cut_confirmation_message(
        group=group,
        rungs=rungs,
        evidence=evidence,
        display_name=await _resolve_card_display_name(group),
        binding=binding,
    )
    publish_window = await _evaluate_bound_window(
        group,
        rungs=rungs,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
    )
    if not publish_window.allowed:
        if publish_window.code is ApprovalWindowCode.EXPIRED:
            await service.expire_mutable_rungs_if_needed(
                proposal_id,
                now=publish_window.observed_at,
            )
        await service.restore_approval_after_window_block(
            proposal_id,
            nonce=confirmation_nonce,
            expired=publish_window.code is ApprovalWindowCode.EXPIRED,
        )
        if publish_window.code is not ApprovalWindowCode.EXPIRED:
            await service.clear_approval_nonce(
                proposal_id,
                expected_nonce=confirmation_nonce,
            )
        await session.commit()
        rejection_text = approval_window_operator_text(publish_window)
        if message_id is not None:
            await _safe_edit_message(
                notifier,
                chat_id,
                message_id,
                rejection_text,
                reply_markup={"inline_keyboard": []},
            )
        if publish_window.code is ApprovalWindowCode.EXPIRED:
            await send_order_proposal_expiry_notice(
                notifier=notifier, text=rejection_text
            )
        return {
            "handled": False,
            "reason": publish_window.code.value,
            "proposal_id": str(proposal_id),
            "approval_window": publish_window.to_dict(),
        }

    await service.start_approval_dispatch(
        proposal_id,
        attempt_id=dispatch_attempt_id,
        binding=binding,
        now=publish_window.observed_at,
        payload_chars=telegram_text_length(text),
        context_message_count=0,
    )
    await session.commit()

    if message_id is None:
        publication = ApprovalPublication.failed(
            payload_chars=telegram_text_length(text),
            failure_code="approval_edit_message_missing",
        )
    else:
        method_result = await _safe_edit_message(
            notifier,
            chat_id,
            message_id,
            text,
            reply_markup=keyboard,
        )
        publication = (
            ApprovalPublication.published(
                payload_chars=telegram_text_length(text),
                method_result=method_result,
            )
            if method_result.ok
            else ApprovalPublication.failed(
                payload_chars=telegram_text_length(text),
                failure_code="approval_card_edit_failed",
                method_result=method_result,
            )
        )
    dispatch_result = await service.finish_approval_dispatch(
        proposal_id,
        attempt_id=dispatch_attempt_id,
        publication=publication,
        chat_id=str(chat_id),
        now=publish_window.observed_at,
        approval_window_policy_stamp=publish_window.policy_stamp,
    )
    await session.commit()
    operator_alert = None
    if not dispatch_result.ok:
        operator_alert = await _alert_non_sent_callback_dispatch(
            proposal_id,
            dispatch_state=dispatch_result.state.value,
            dispatch_failure_code=(
                dispatch_result.failure_code or "approval_dispatch_failed"
            ),
            now=publish_window.observed_at,
            service_factory=service_factory,
        )
    return {
        "handled": dispatch_result.ok,
        "reason": (
            "loss_cut_confirmation_required"
            if dispatch_result.ok
            else "loss_cut_confirmation_dispatch_failed"
        ),
        "proposal_id": str(proposal_id),
        "approval_dispatch": dispatch_result.as_dict(),
        "operator_alert": operator_alert,
    }


@dataclass(frozen=True, slots=True)
class NormalizedCallback:
    """One authenticated, allowlisted, parsed Telegram approval click.

    Deliberately preserves the accepted canonical values used by the inline
    execution core. Telegram numeric identifiers are exact bounded integers,
    not arbitrary byte-identical wire values; ``chat_id_key`` is the
    stringified form the allowlist has always compared.
    """

    callback_query_id: str | None
    chat_id: Any
    chat_id_key: str
    message_id: Any
    telegram_user_id: int
    callback: CallbackEnvelope
    #: Carried for the durable ingress only, which digests it for tamper
    #: detection (R28). The inline path has never read it, and nothing here
    #: retains the raw value past that digest.
    update_id: int | None = None

    @property
    def telegram_user_id_str(self) -> str:
        return str(self.telegram_user_id)


class CallbackNotNormalizable(Exception):
    """The update is not an executable approval click.

    ``reason`` carries a fixed legacy rejection reason or the R37
    ``invalid_telegram_identifier`` trust-boundary category, so accepted
    canonical inputs keep the existing downstream behavior and durable ingress
    can reject invalid values without persisting anything.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _web_execution_digest(nonce: str) -> str:
    """Return the opaque durable identity for one web core entry."""
    return hashlib.sha256(nonce.encode()).hexdigest()


async def _web_execution_marker_state(
    *,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    actor_subject: str,
    action: str,
    now: datetime,
    service_factory: ServiceFactory,
) -> str:
    """Commit the web core-entry fact before a broker-capable handler runs.

    ``handler_entered`` and its terminal companion are append-only approval
    events keyed by the opaque nonce digest.  A session rollback inside the
    shared execution core therefore cannot make a subsequent browser click
    look safe to retry.
    """
    digest = _web_execution_digest(callback.nonce)
    try:
        async with service_factory() as marker_session:
            marker_service = OrderProposalsService(marker_session)
            group, _ = await marker_service.get_proposal(proposal_id)
            entered = await marker_service.get_approval_event(
                proposal_pk=group.id,
                ceremony_digest=digest,
                step="handler_entered",
            )
            if entered is not None:
                terminal = await marker_service.get_approval_event(
                    proposal_pk=group.id,
                    ceremony_digest=digest,
                    step="terminal",
                )
                await marker_session.commit()
                return (
                    "web_approval_dead_letter"
                    if terminal is not None and terminal.outcome == "dead_letter"
                    else "web_approval_in_progress"
                )
            await marker_service.append_approval_event(
                event_id=uuid.uuid4(),
                proposal_pk=group.id,
                ceremony_digest=digest,
                channel="web",
                step="handler_entered",
                outcome="entered",
                actor_kind="user",
                actor_subject=actor_subject,
                actor_role=None,
                dispatch_attempt_id=callback.attempt_id,
                membership_revision=callback.membership_revision,
                membership_digest=callback.membership_digest,
                nonce_digest=digest,
                proposal_payload_hash=group.payload_hash,
                scope_hash=None,
                evidence_hash=None,
                evidence_snapshot=None,
                reason_code=action,
                expires_at=None,
                observed_at=now,
            )
            await marker_session.commit()
            return "entered"
    except IntegrityError:
        # A concurrent entry won the unique append-only event.  Treat the
        # loser as in-flight; it must never reach the broker-capable core.
        return "web_approval_in_progress"


async def _record_web_execution_terminal(
    *,
    proposal_id: uuid.UUID,
    callback: CallbackEnvelope,
    actor_subject: str,
    outcome: str,
    now: datetime,
    service_factory: ServiceFactory,
) -> None:
    """Append a bounded terminal result after a marked web core invocation."""
    digest = _web_execution_digest(callback.nonce)
    async with service_factory() as terminal_session:
        terminal_service = OrderProposalsService(terminal_session)
        group, _ = await terminal_service.get_proposal(proposal_id)
        existing = await terminal_service.get_approval_event(
            proposal_pk=group.id,
            ceremony_digest=digest,
            step="terminal",
        )
        if existing is None:
            await terminal_service.append_approval_event(
                event_id=uuid.uuid4(),
                proposal_pk=group.id,
                ceremony_digest=digest,
                channel="web",
                step="terminal",
                outcome=outcome,
                actor_kind="user",
                actor_subject=actor_subject,
                actor_role=None,
                dispatch_attempt_id=callback.attempt_id,
                membership_revision=callback.membership_revision,
                membership_digest=callback.membership_digest,
                nonce_digest=digest,
                proposal_payload_hash=group.payload_hash,
                scope_hash=None,
                evidence_hash=None,
                evidence_snapshot=None,
                reason_code=None,
                expires_at=None,
                observed_at=now,
            )
        await terminal_session.commit()


def _binding_mismatch(
    callback: CallbackEnvelope, expected: tuple[str, str] | None
) -> bool:
    if expected is None:
        return False
    nonce, digest = expected
    return callback.nonce != nonce or callback.membership_digest != digest


def _binding_stale(proposal_id: uuid.UUID) -> dict[str, Any]:
    return {
        "handled": False,
        "reason": "binding_stale",
        "proposal_id": str(proposal_id),
    }


async def handle_web_approval(
    proposal_id: uuid.UUID,
    *,
    action: str,
    actor_subject: str,
    now: datetime,
    confirmation_token: str | None = None,
    service_factory: ServiceFactory = AsyncSessionLocal,
    revalidate_fn: RevalidateFn = revalidate_and_submit,
    loss_cut_preview_fn: RevalidateFn | None = None,
    window_evaluator: WindowEvaluator | None = None,
    now_fn: Clock | None = None,
    expected_binding: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Run the Telegram approval execution core for an authenticated web actor.

    hk 8469: ``expected_binding`` is the ``(nonce, membership_digest)`` the
    board operator reviewed. Each session refuses with ``binding_stale``
    before any mutation unless the envelope it rebuilt matches it; the core's
    row-locked published-binding gate then proves the locked row still equals
    that envelope, so the executed binding is the reviewed one.

    The browser never receives the approval nonce or a dispatch binding.  This
    adapter reconstructs both from the current server-side published snapshot,
    then calls the exact approve/deny/loss-cut handlers used by
    :func:`handle_normalized_callback`.  Consequently the published-binding
    preflight, window checks, nonce consumption, commit lease, target lock,
    approval hash and fresh preview remain in their original order.

    ``Idempotency-Key`` is an HTTP admission requirement owned by the router;
    it deliberately is not substituted for the secret, single-use approval
    nonce held by the server.
    """
    if action not in {"approve", "deny", "loss-cut-confirm"}:
        return {"handled": False, "reason": "invalid_web_approval_action"}
    if not actor_subject:
        return {"handled": False, "reason": "approval_actor_invalid"}

    evaluate_window = window_evaluator or evaluate_approval_window
    clock = now_fn or (lambda: now)
    callback_action = {
        "approve": "op",
        "deny": "dn",
        "loss-cut-confirm": "lc",
    }[action]
    marker_callback: CallbackEnvelope | None = None
    marker_started = False
    try:
        # Deny and loss-cut step one are DB-only paths.  In particular, the
        # first loss-cut step must remain one transaction so a local failure
        # rolls back its nonce consumption and leaves Telegram usable.
        async with service_factory() as session:
            service = OrderProposalsService(session)
            callback = await service.current_callback_envelope(
                proposal_id, action=callback_action
            )
            if _binding_mismatch(callback, expected_binding):
                return _binding_stale(proposal_id)
            group, _rungs = await service.get_proposal(proposal_id)
            if action == "deny":
                return await _handle_deny(
                    session=session,
                    service=service,
                    proposal_id=proposal_id,
                    callback=callback,
                    now=now,
                    notifier=None,
                    chat_id=None,
                    message_id=None,
                    callback_query_id=None,
                    actor_channel="web",
                    actor_subject=actor_subject,
                )
            if action == "approve" and group.exit_intent == "loss_cut":
                if loss_cut_preview_fn is None:
                    from app.services.order_proposals.revalidation import (
                        preview_loss_cut_confirmation,
                    )

                    loss_cut_preview_fn = preview_loss_cut_confirmation
                return await _handle_loss_cut_first_click(
                    session=session,
                    service=service,
                    proposal_id=proposal_id,
                    callback=callback,
                    now=now,
                    notifier=None,
                    chat_id=None,
                    message_id=None,
                    callback_query_id=None,
                    telegram_user_id=actor_subject,
                    actor_channel="web",
                    actor_subject=actor_subject,
                    loss_cut_preview_fn=loss_cut_preview_fn,
                    window_evaluator=evaluate_window,
                    now_fn=clock,
                    service_factory=service_factory,
                )
            marker_callback = callback
            await session.commit()

        marker_state = await _web_execution_marker_state(
            proposal_id=proposal_id,
            callback=marker_callback,
            actor_subject=actor_subject,
            action=action,
            now=now,
            service_factory=service_factory,
        )
        if marker_state != "entered":
            return {
                "handled": False,
                "reason": marker_state,
                "proposal_id": str(proposal_id),
            }
        marker_started = True

        async with service_factory() as session:
            service = OrderProposalsService(session)
            callback = await service.current_callback_envelope(
                proposal_id, action=callback_action
            )
            if _binding_mismatch(callback, expected_binding):
                result = _binding_stale(proposal_id)
                await _record_web_execution_terminal(
                    proposal_id=proposal_id,
                    callback=marker_callback,
                    actor_subject=actor_subject,
                    outcome="completed",
                    now=now,
                    service_factory=service_factory,
                )
                return result
            result = await _handle_approve(
                session=session,
                service=service,
                proposal_id=proposal_id,
                callback=callback,
                now=now,
                notifier=None,
                chat_id=None,
                message_id=None,
                callback_query_id=None,
                telegram_user_id=actor_subject,
                actor_channel="web",
                actor_subject=actor_subject,
                web_confirmation_token=confirmation_token,
                revalidate_fn=revalidate_fn,
                window_evaluator=evaluate_window,
                now_fn=clock,
                loss_cut_confirmation=action == "loss-cut-confirm",
                service_factory=service_factory,
            )
        await _record_web_execution_terminal(
            proposal_id=proposal_id,
            callback=marker_callback,
            actor_subject=actor_subject,
            outcome="completed",
            now=now,
            service_factory=service_factory,
        )
        return result
    except Exception as exc:  # noqa: BLE001 - durable failure boundary
        if marker_started and marker_callback is not None:
            try:
                await _record_web_execution_terminal(
                    proposal_id=proposal_id,
                    callback=marker_callback,
                    actor_subject=actor_subject,
                    outcome="dead_letter",
                    now=now,
                    service_factory=service_factory,
                )
            except Exception as marker_exc:  # noqa: BLE001 - fail closed
                logger.error(
                    "order_proposals.web_approval.marker_terminal_failed",
                    extra={"exception_type": type(marker_exc).__name__},
                )
        logger.error(
            "order_proposals.web_approval.failed",
            extra={"exception_type": type(exc).__name__},
        )
        return {
            "handled": False,
            "reason": (
                "web_approval_dead_letter" if marker_started else "internal_error"
            ),
            "proposal_id": str(proposal_id),
        }


def normalize_callback_update(update: dict[str, Any]) -> NormalizedCallback:
    """Extract, authorise and parse one update -- and nothing else.

    Accepted canonical inputs reach the same post-normalization execution core
    and pre-existing downstream authorization gates as the inline path. R37
    additionally validates the numeric identifier trust boundary here; none of
    the gates that follow (published-binding preflight, nonce consumption,
    commit lease, target lock, approval hash) is reachable from this function,
    which keeps durable ingress from executing anything.
    """
    callback_query = update.get("callback_query")
    if not isinstance(callback_query, dict):
        raise CallbackNotNormalizable("not_callback")

    message = callback_query.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    from_user = callback_query.get("from")

    if str(chat_id) not in settings.order_proposals_telegram_chat_allowlist:
        raise CallbackNotNormalizable("chat_not_allowed")

    update_id_value = update.get("update_id")
    update_id = (
        None
        if update_id_value is None
        else validate_telegram_update_id(update_id_value)
    )
    if update_id_value is not None and update_id is None:
        raise CallbackNotNormalizable("invalid_telegram_identifier")

    try:
        callback = parse_callback_data(callback_query.get("data"))
    except ValueError as exc:
        raise CallbackNotNormalizable("malformed_callback_data") from exc

    if type(from_user) is not dict:
        raise CallbackNotNormalizable("invalid_telegram_identifier")
    telegram_user_id = validate_telegram_user_id(from_user.get("id"))
    if telegram_user_id is None:
        raise CallbackNotNormalizable("invalid_telegram_identifier")

    return NormalizedCallback(
        callback_query_id=callback_query.get("id"),
        chat_id=chat_id,
        chat_id_key=str(chat_id),
        message_id=message.get("message_id"),
        telegram_user_id=telegram_user_id,
        callback=callback,
        update_id=update_id,
    )


async def handle_normalized_callback(
    normalized: NormalizedCallback,
    *,
    now: datetime,
    service_factory: ServiceFactory = AsyncSessionLocal,
    notifier: Any = None,
    revalidate_fn: RevalidateFn = revalidate_and_submit,
    loss_cut_preview_fn: RevalidateFn | None = None,
    veto_cancel_fn: TargetCancelFn = cancel_target_order,
    veto_fetch_fn: TargetFetchFn = fetch_target_order,
    veto_toss_reconcile_fn: TossVetoReconcileFn = reconcile_toss_auto_veto_terminal,
    window_evaluator: WindowEvaluator | None = None,
    now_fn: Clock | None = None,
) -> dict[str, Any]:
    """Execute one already-normalized callback. Never raises (fail-closed).

    Shared by the inline webhook path and the W5 durable worker. The chat
    allowlist is re-checked here on purpose: a durable job can sit in the
    inbox while an operator revokes a chat, and a stored envelope must be
    re-authorised against current settings rather than trusted because it was
    authorised once.
    """
    active_notifier = notifier
    evaluate_window = window_evaluator or evaluate_approval_window
    clock = now_fn or (lambda: now)
    try:
        if str(normalized.chat_id_key) not in (
            settings.order_proposals_telegram_chat_allowlist
        ):
            return {"handled": False, "reason": "chat_not_allowed"}

        if active_notifier is None:
            from app.monitoring.trade_notifier.notifier import get_trade_notifier

            active_notifier = get_trade_notifier()

        callback = normalized.callback
        callback_query_id = normalized.callback_query_id
        chat_id = normalized.chat_id
        message_id = normalized.message_id
        telegram_user_id = normalized.telegram_user_id

        if callback.action == "ba":
            return await _handle_batch_approve(
                service_factory=service_factory,
                batch_short=callback.subject_short,
                callback=callback,
                now=now,
                notifier=active_notifier,
                chat_id=chat_id,
                message_id=message_id,
                callback_query_id=callback_query_id,
                telegram_user_id=(
                    str(telegram_user_id) if telegram_user_id is not None else ""
                ),
                revalidate_fn=revalidate_fn,
                window_evaluator=evaluate_window,
                now_fn=clock,
            )

        async with service_factory() as session:
            service = OrderProposalsService(session)
            proposal_id = await _resolve_proposal_id(service, callback.subject_short)
            if proposal_id is None:
                await session.commit()
                return {"handled": False, "reason": "proposal_not_found"}

            if callback.action == "vc":
                result = await _handle_auto_veto(
                    session=session,
                    service=service,
                    proposal_id=proposal_id,
                    callback=callback,
                    now=now,
                    notifier=active_notifier,
                    chat_id=chat_id,
                    message_id=message_id,
                    callback_query_id=callback_query_id,
                    telegram_user_id=(
                        str(telegram_user_id) if telegram_user_id is not None else ""
                    ),
                    cancel_fn=veto_cancel_fn,
                    fetch_fn=veto_fetch_fn,
                    toss_reconcile_fn=veto_toss_reconcile_fn,
                )
            elif callback.action == "dn":
                result = await _handle_deny(
                    session=session,
                    service=service,
                    proposal_id=proposal_id,
                    callback=callback,
                    now=now,
                    notifier=active_notifier,
                    chat_id=chat_id,
                    message_id=message_id,
                    callback_query_id=callback_query_id,
                )
            elif callback.action == "op":
                group, _rungs = await service.get_proposal(proposal_id)
                if group.exit_intent == "loss_cut":
                    if loss_cut_preview_fn is None:
                        from app.services.order_proposals.revalidation import (
                            preview_loss_cut_confirmation,
                        )

                        loss_cut_preview_fn = preview_loss_cut_confirmation
                    result = await _handle_loss_cut_first_click(
                        session=session,
                        service=service,
                        proposal_id=proposal_id,
                        callback=callback,
                        now=now,
                        notifier=active_notifier,
                        chat_id=chat_id,
                        message_id=message_id,
                        callback_query_id=callback_query_id,
                        telegram_user_id=(
                            str(telegram_user_id)
                            if telegram_user_id is not None
                            else ""
                        ),
                        loss_cut_preview_fn=loss_cut_preview_fn,
                        window_evaluator=evaluate_window,
                        now_fn=clock,
                        service_factory=service_factory,
                    )
                    return result
                result = await _handle_approve(
                    session=session,
                    service=service,
                    proposal_id=proposal_id,
                    callback=callback,
                    now=now,
                    notifier=active_notifier,
                    chat_id=chat_id,
                    message_id=message_id,
                    callback_query_id=callback_query_id,
                    telegram_user_id=(
                        str(telegram_user_id) if telegram_user_id is not None else ""
                    ),
                    revalidate_fn=revalidate_fn,
                    window_evaluator=evaluate_window,
                    now_fn=clock,
                    service_factory=service_factory,
                )
            else:
                result = await _handle_approve(
                    session=session,
                    service=service,
                    proposal_id=proposal_id,
                    callback=callback,
                    now=now,
                    notifier=active_notifier,
                    chat_id=chat_id,
                    message_id=message_id,
                    callback_query_id=callback_query_id,
                    telegram_user_id=(
                        str(telegram_user_id) if telegram_user_id is not None else ""
                    ),
                    revalidate_fn=revalidate_fn,
                    window_evaluator=evaluate_window,
                    now_fn=clock,
                    loss_cut_confirmation=True,
                    service_factory=service_factory,
                )
            # `_handle_deny`/`_handle_approve` each commit their own
            # mutating work internally before making any Telegram notify
            # call (see module docstring: commit-before-notify ordering) --
            # no end-of-function commit here.
            return result
    except Exception as exc:  # noqa: BLE001 - fail-closed webhook contract
        logger.error(
            "order_proposals.telegram.normalized_callback_failed",
            extra={"exception_type": type(exc).__name__},
        )
        return {"handled": False, "reason": "internal_error"}


async def handle_callback_update(
    update: dict[str, Any],
    *,
    now: datetime,
    service_factory: ServiceFactory = AsyncSessionLocal,
    notifier: Any = None,
    revalidate_fn: RevalidateFn = revalidate_and_submit,
    loss_cut_preview_fn: RevalidateFn | None = None,
    veto_cancel_fn: TargetCancelFn = cancel_target_order,
    veto_fetch_fn: TargetFetchFn = fetch_target_order,
    veto_toss_reconcile_fn: TossVetoReconcileFn = reconcile_toss_auto_veto_terminal,
    window_evaluator: WindowEvaluator | None = None,
    now_fn: Clock | None = None,
) -> dict[str, Any]:
    """Handle one Telegram webhook update inline. Never raises (fail-closed).

    For accepted canonical inputs, normalize then execute through the unchanged
    downstream core. R37 rejects noncanonical Telegram numeric identifiers
    before core execution; durable ingress can normalize without executing and
    the worker can execute a stored envelope.
    """
    try:
        try:
            normalized = normalize_callback_update(update)
        except CallbackNotNormalizable as rejection:
            return {"handled": False, "reason": rejection.reason}
        return await handle_normalized_callback(
            normalized,
            now=now,
            service_factory=service_factory,
            notifier=notifier,
            revalidate_fn=revalidate_fn,
            loss_cut_preview_fn=loss_cut_preview_fn,
            veto_cancel_fn=veto_cancel_fn,
            veto_fetch_fn=veto_fetch_fn,
            veto_toss_reconcile_fn=veto_toss_reconcile_fn,
            window_evaluator=window_evaluator,
            now_fn=now_fn,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed webhook contract
        logger.error(
            "order_proposals.telegram.callback_handling_failed",
            extra={"exception_type": type(exc).__name__},
        )
        return {"handled": False, "reason": "internal_error"}
