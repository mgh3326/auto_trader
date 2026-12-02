"""Fresh re-validation + submit orchestration for order_proposals (ROB-816 PR-2).

``revalidate_and_submit`` is the click-time orchestrator: it re-runs the full
guard chain (loss-sell, market-sell-loss) plus the advisory sector-concentration
signal via a fresh dry-run
preview, mints a brand-new ``approval_hash`` (age ~0s — this is the
server-internalized TTL that resolves the human-round-trip concern from
ROB-815), compares the normalized wire price/qty against what the operator
approved, and only submits when nothing has moved. All writes go through
``OrderProposalsService`` — this module never touches the DB directly and
never calls ``commit()`` (the caller owns the transaction, per the
service-layer convention in ``service.py``).

Principle #6 (accepted != filled): a broker ACK/resting confirmation is
recorded via ``record_ack``/``record_resting`` — never as a fill.
``record_fill_evidence`` is out of scope here; fills are booked later from
broker evidence (reconcile), not from this click-time path.

Principle #4 (never auto-void on ambiguity): a submit that raises, times out,
or returns a response this orchestrator cannot classify is recorded via
``record_unverified`` — never a terminal state.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from app.core.timezone import now_kst
from app.models.order_proposals import OrderProposal, OrderProposalRung
from app.services.brokers.kis.pre_send import PreSendFreshnessError
from app.services.live_correlation import live_correlation_id
from app.services.mechanical_loss_cut.gate import regular_session_open
from app.services.mechanical_loss_cut.plans import (
    EXIT_PLAN_SOURCE_KEY,
    record_buy_exit_plan,
)
from app.services.order_proposals import mandate_send
from app.services.order_proposals.approval_window import (
    ApprovalWindowCode,
    ApprovalWindowDecision,
    WindowEvaluator,
    approval_window_rung_result,
    evaluate_approval_window,
    evaluate_approval_window_boundary,
)
from app.services.order_proposals.auto_approve_audit import (
    AutoApproveNotEvaluatedReason,
)
from app.services.order_proposals.broker_gateway import (
    cancel_target_order,
    fetch_submit_evidence,
    fetch_target_order,
)
from app.services.order_proposals.buying_power import (
    BuyingPowerClaim,
    BuyingPowerClaimer,
    BuyingPowerReleaser,
    currency_for_market,
    decimal_text,
    default_buying_power_claimer,
    default_buying_power_releaser,
    required_cash,
)
from app.services.order_proposals.cash_funding_exemption import (
    CASH_FUNDING_EXIT_INTENT,
)
from app.services.order_proposals.errors import (
    OrderProposalDispatchNoLongerAuthorized,
    OrderProposalError,
    OrderProposalInvalidStateTransition,
)
from app.services.order_proposals.exit_handoff_card import (
    card_unsent_reason,
    exit_handoff_place_fn,
)
from app.services.order_proposals.parking_sell_exemption import (
    ParkingSellContext,
    bind_parking_sell_context,
)
from app.services.order_proposals.service import (
    OrderProposalsService,
    proposal_approval_block_reason,
)
from app.services.order_proposals.target_order import TargetOrderSnapshot

logger = logging.getLogger(__name__)

RungOutcomeResult = Literal[
    "submitted_acked",
    "submitted_resting",
    "needs_reconfirm",
    "guard_blocked",
    "unverified",
    "error",
    "cancelled",
    "approval_required",
    "expired",
    "invalid_valid_until",
    "defer_session_closed",
    "calendar_unknown",
    "no_executable_window",
]


@dataclass
class RungOutcome:
    rung_index: int
    result: RungOutcomeResult
    detail: dict[str, Any]


PlaceOrderFn = Callable[..., Any]
CorrelationMint = Callable[..., Any]
TargetFetchFn = Callable[..., Any]
TargetCancelFn = Callable[..., Any]
SubmitEvidenceFetchFn = Callable[..., Any]
RetrospectiveLookupFn = Callable[[int], Any]
EligibilityGate = Callable[..., Any]
OppositePendingCheckFn = Callable[..., Any]
Clock = Callable[[], datetime]

_PREVIEW_REASON = "order_proposal revalidation (rung {rung})"
_SUBMIT_REASON = "order_proposal submit after revalidation (rung {rung})"
_GUARD_ERROR_CODES = frozenset(
    {"loss_cut_preconditions_failed", "nxt_session_not_tradable"}
)
_GUARD_ERROR_MARKERS = (
    "loss_sell_blocked",
    "sell price ",
    "live market sell blocked",
    "loss_cut sell price",
    "no holdings found",
    "no sellable holdings",
    "insufficient ",
    "stop-loss cooldown",
    "opposite pending order",
)
_TOSS_CLIENT_ORDER_ID_MAX_LENGTH = 36
_TOSS_CLIENT_ORDER_ID_PATTERN = re.compile(r"[a-zA-Z0-9\-_]+")
_SUBMIT_DIAGNOSTIC_MAX_LENGTH = 240


async def _converge_window_block(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    decision: ApprovalWindowDecision,
    now: datetime,
    restore_pre_send_state: bool,
) -> RungOutcome:
    expired = decision.code is ApprovalWindowCode.EXPIRED
    if restore_pre_send_state and rung.state in {
        "revalidating",
        "approved",
        "submitting",
    }:
        await service.restore_rung_after_pre_send_block(
            group.proposal_id,
            rung.rung_index,
            now=now,
            expired=expired,
        )
    elif expired:
        await service.expire_rung_if_needed(
            group.proposal_id,
            rung.rung_index,
            now=now,
        )
    return RungOutcome(
        rung.rung_index,
        approval_window_rung_result(decision),
        {"approval_window": decision.to_dict(), "error": decision.code.value},
    )


async def _pre_mutation_window_gate(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
) -> RungOutcome | None:
    decision = await evaluate_approval_window_boundary(
        group,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
        expected_policy_stamp=expected_policy_stamp,
        rungs=(rung,),
    )
    if decision.allowed:
        return None
    return await _converge_window_block(
        service=service,
        group=group,
        rung=rung,
        decision=decision,
        now=decision.observed_at,
        restore_pre_send_state=True,
    )


async def _pre_submit_lifecycle_gate(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now_fn: Clock,
) -> RungOutcome | None:
    """Atomic last look at the proposal row before any broker mutation (ROB-1238).

    ``revalidate_and_submit`` reads the group once and then awaits preview,
    eligibility, buying-power and calendar I/O for every rung. ``group`` is a
    snapshot from before all of that. A concurrent ``order_proposal_void`` --
    a different session, a different transaction -- can retire the proposal in
    that gap, and nothing downstream would notice: the submit would proceed off
    the stale snapshot.

    This re-reads the row ``FOR UPDATE`` and keeps that lock for the remainder
    of the transaction, i.e. across the submit itself. So the check is not
    merely "recent": no writer can interleave between the verdict and the send.
    ``assert_dispatch_still_authorized`` also burns the approval nonce when it
    refuses, so a stale Telegram card cannot be tapped into a retry.
    """
    try:
        await service.assert_dispatch_still_authorized(
            group.proposal_id,
            now=now_fn(),
            expected_nonce=group.approval_nonce,
        )
    except OrderProposalDispatchNoLongerAuthorized as exc:
        try:
            await service.transition_rung(
                group.proposal_id, rung.rung_index, new_state="pending_approval"
            )
        except OrderProposalInvalidStateTransition:
            # The concurrent writer that retired the proposal already moved this
            # rung to a terminal state (voided/expired). That is the durable
            # outcome we want; do not fight it back to pending_approval.
            logger.info(
                "proposal %s rung %s already terminal at lifecycle recheck (%s)",
                group.proposal_id,
                rung.rung_index,
                exc.reason,
            )
        return RungOutcome(
            rung.rung_index,
            "guard_blocked",
            {
                "error": f"dispatch_no_longer_authorized:{exc.reason}",
                "lifecycle_recheck": exc.reason,
            },
        )
    return None


async def _post_cancel_replace_window_gate(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
) -> RungOutcome | None:
    """Recheck immediately before the replacement submit.

    Replace is necessarily a two-leg broker operation in the current gateway:
    cancel the original, confirm that cancellation, then place the replacement.
    If the approval window closes while the cancel leg is in flight, the
    replacement must still fail closed. The original cancellation is already
    authoritative broker evidence at that point, so preserve it as
    ``cancelled`` instead of pretending the whole proposal can return to
    ``pending_approval`` or ``expired``.
    """
    decision = await evaluate_approval_window_boundary(
        group,
        window_evaluator=window_evaluator,
        now_fn=now_fn,
        expected_policy_stamp=expected_policy_stamp,
        rungs=(rung,),
    )
    if decision.allowed:
        return None
    return await _record_post_cancel_window_block(
        service=service,
        group=group,
        rung=rung,
        decision=decision,
    )


async def _record_post_cancel_window_block(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    decision: ApprovalWindowDecision,
) -> RungOutcome:
    target_id = group.target_broker_order_id
    if target_id is None:
        raise AssertionError("target id validated before replacement cancellation")
    await service.record_cancelled(
        group.proposal_id,
        rung.rung_index,
        broker_order_id=target_id,
        now=decision.observed_at,
    )
    return RungOutcome(
        rung.rung_index,
        approval_window_rung_result(decision),
        {
            "approval_window": decision.to_dict(),
            "error": (
                f"{decision.code.value}:target_cancelled_replacement_not_submitted"
            ),
            "target_cancelled": True,
            "replacement_submitted": False,
        },
    )


async def _record_post_cancel_mandate_block(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    refused_code: str,
    now: datetime,
) -> RungOutcome:
    """The replacement loss sale was refused at its POST after the target was cancelled.

    Same shape as the adjacent approval-window handling: the confirmed cancellation is
    recorded, the replacement was not submitted, and the mandate refusal is kept.
    """
    target_id = group.target_broker_order_id
    if target_id is None:
        raise AssertionError("target id validated before replacement cancellation")
    await service.record_cancelled(
        group.proposal_id,
        rung.rung_index,
        broker_order_id=target_id,
        now=now,
    )
    return RungOutcome(
        rung.rung_index,
        "guard_blocked",
        {
            "reason": refused_code,
            "error": f"{refused_code}:target_cancelled_replacement_not_submitted",
            "target_cancelled": True,
            "replacement_submitted": False,
        },
    )


class ApprovalWindowPreSendGate:
    """Transport hook that aborts immediately before an HTTP mutation."""

    def __init__(
        self,
        *,
        group: OrderProposal,
        rung: OrderProposalRung,
        window_evaluator: WindowEvaluator,
        expected_policy_stamp: str,
        now_fn: Clock,
        require_regular_session: bool = False,
    ) -> None:
        self._group = group
        self._rung = rung
        self._window_evaluator = window_evaluator
        self._expected_policy_stamp = expected_policy_stamp
        self._now_fn = now_fn
        self._require_regular_session = require_regular_session
        self.blocked_decision: ApprovalWindowDecision | None = None

    async def __call__(self) -> None:
        # #1116: the session can change between the last rung gate and this
        # hook (e.g. regular -> post), so the rung shape is re-applied here.
        decision = await evaluate_approval_window_boundary(
            self._group,
            window_evaluator=self._window_evaluator,
            now_fn=self._now_fn,
            expected_policy_stamp=self._expected_policy_stamp,
            rungs=(self._rung,),
        )
        if (
            decision.allowed
            and self._require_regular_session
            and not regular_session_open(self._group.market, decision.observed_at)
        ):
            decision = replace(
                decision,
                code=ApprovalWindowCode.DEFER_SESSION_CLOSED,
                detail="mechanical_loss_cut_session_closed",
            )
        if decision.allowed:
            return
        self.blocked_decision = decision
        raise PreSendFreshnessError((f"approval_window:{decision.code.value}",))


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _is_guard_blocked_preview(preview: dict[str, Any]) -> bool:
    if preview.get("success") is not False:
        return False
    if preview.get("insufficient_balance") is True or preview.get("violations"):
        return True
    error_code = str(preview.get("error_code") or "").lower()
    error = str(preview.get("error") or "").lower()
    return error_code in _GUARD_ERROR_CODES or any(
        marker in error for marker in _GUARD_ERROR_MARKERS
    )


# ROB-1238: the strict subset of guard blocks that mean "this proposal's price
# violates the avg-cost loss guard". Deliberately narrower than
# _GUARD_ERROR_MARKERS -- insufficient balance, opposite-pending and stop-loss
# cooldown are guard blocks too, but they are transient account conditions, not
# proof that the proposal itself is invalid, and must not grant void authority.
# Both messages this matches are emitted by evaluate_limit_sell_price_guard /
# evaluate_market_sell_loss_guard, the single source of truth for the threshold
# (order_validation.py); nothing here re-derives avg x 1.01.
_LOSS_GUARD_ERROR_CODES = frozenset({"loss_sell_blocked"})
_LOSS_GUARD_ERROR_MARKERS = (
    "avg_buy_price * 1.01",
    "strategy fifo cost with fees * 1.01",
)


def _is_loss_guard_preview(preview: dict[str, Any]) -> bool:
    error_code = str(preview.get("error_code") or "").lower()
    error = str(preview.get("error") or "").lower()
    return error_code in _LOSS_GUARD_ERROR_CODES or any(
        marker in error for marker in _LOSS_GUARD_ERROR_MARKERS
    )


def _norm(value: Any) -> str | None:
    """Canonical string form for a price/quantity value.

    ``rung.limit_price``/``rung.quantity`` round-trip through a
    ``NUMERIC(38, 12)`` column, so a freshly-fetched value like
    ``Decimal("2226000.000000000000")`` must compare equal (and render
    identically in the reconfirm diff) to a dry-run preview's
    ``Decimal("2226000")``/"2226000" — Postgres pads to the declared scale,
    the preview does not. Strip both to the same canonical fixed-point form
    (no scientific notation, no trailing zeros) before comparing.
    """
    if value is None:
        return None
    if not isinstance(value, Decimal):
        try:
            value = Decimal(str(value))
        except Exception:
            return str(value)
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _toss_decimal_arg(value: Decimal | None) -> str | int | None:
    """Convert proposal numerics to Toss's exact ``str | int`` contract."""
    if value is None:
        return None
    normalized = value.normalize()
    if normalized == normalized.to_integral_value():
        return int(normalized)
    return format(normalized, "f")


def _toss_proposal_client_order_id(proposal_id: uuid.UUID, rung_index: int) -> str:
    """Return a proposal/rung-stable, Toss-safe private idempotency key."""
    digest = hashlib.sha256(f"{proposal_id}:{rung_index}".encode()).hexdigest()[:24]
    return f"tosprop-{digest}"


def _is_valid_toss_client_order_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= _TOSS_CLIENT_ORDER_ID_MAX_LENGTH
        and _TOSS_CLIENT_ORDER_ID_PATTERN.fullmatch(value) is not None
    )


def _proposal_client_order_id(proposal_id: uuid.UUID, rung_index: int) -> str:
    digest = hashlib.sha256(f"{proposal_id}:{rung_index}".encode()).hexdigest()[:32]
    return f"oprop-{digest}"


def _truncate_submit_diagnostic(value: object) -> str:
    compact = " ".join(str(value).split())
    if len(compact) > _SUBMIT_DIAGNOSTIC_MAX_LENGTH:
        return compact[: _SUBMIT_DIAGNOSTIC_MAX_LENGTH - 1] + "…"
    return compact


def _toss_submit_error_summary(submit: dict[str, Any]) -> str | None:
    code = str(submit.get("code") or "").strip()
    if not code:
        return None
    message = str(submit.get("message") or "").strip()
    return _truncate_submit_diagnostic(
        f"Toss {code}: {message}" if message else f"Toss {code}"
    )


def _adapt_toss_preview_response(preview: dict[str, Any]) -> dict[str, Any]:
    """Expose Toss's normalized wire payload through the proposal contract."""
    payload = preview.get("payload_preview")
    if not isinstance(payload, dict):
        return preview
    adapted = dict(preview)
    adapted["price"] = payload.get("price")
    adapted["quantity"] = payload.get("quantity")
    adapted["idempotency_key"] = payload.get("clientOrderId")
    return adapted


def _invalid_toss_preview_reason(
    preview: dict[str, Any], *, expected_client_order_id: str, order_type: str
) -> str | None:
    if preview.get("success") is not True:
        return "success_not_true"
    payload = preview.get("payload_preview")
    if not isinstance(payload, dict):
        return "payload_preview_missing_or_malformed"
    approval_hash = preview.get("approval_hash")
    if not isinstance(approval_hash, str) or not approval_hash.strip():
        return "approval_hash_missing"
    client_order_id = payload.get("clientOrderId")
    if not isinstance(client_order_id, str) or not client_order_id.strip():
        return "client_order_id_missing"
    if client_order_id != expected_client_order_id:
        return "client_order_id_mismatch"
    quantity = payload.get("quantity")
    if quantity is None or not str(quantity).strip():
        return "quantity_missing"
    if order_type == "limit":
        price = payload.get("price")
        if price is None or not str(price).strip():
            return "limit_price_missing"
    return None


async def _default_toss_opposite_pending_check(
    *, account_mode: str, market: str, symbol: str, side: str
) -> dict[str, Any] | None:
    """Toss-only pre-cancel atomicity guard (ROB-972 R1 fix).

    Toss's live place path rejects on an opposite-side pending order just
    before POST (``orders_toss_variants._opposite_pending_error``), but that
    scan never runs during the dry-run preview
    ``_revalidate_replace_preview`` uses -- so a replace could cancel the
    original resting order, then have the replacement rejected by that same
    guard, leaving the operator with nothing resting (the original ROB-972
    round-1 finding). Re-running the scan here, before any cancel, catches a
    losing race while the original order is still intact. Deliberately
    toss_live-only: kis_live/upbit replace weren't implicated by the
    incident that reproduced this gap, and neither broker's replace path
    shares Toss's cancel-then-place two-step.
    """
    if account_mode != "toss_live":
        return None
    from app.mcp_server.tooling.orders_toss_variants import (
        _client_context,
        _opposite_pending_error,
    )

    async with _client_context() as client:
        return await _opposite_pending_error(client, symbol, side, {})


def _adapt_toss_submit_response(
    submit: dict[str, Any], *, order_type: str
) -> dict[str, Any]:
    """Translate Toss accepted-only sends to the proposal submit contract."""
    adapted = dict(submit)
    diagnostic = _toss_submit_error_summary(submit)
    if diagnostic is not None:
        adapted["error"] = diagnostic

    if submit.get("success") is False and submit.get("mutation_sent") is True:
        status_code = submit.get("status_code")
        typed_client_rejection = (
            isinstance(status_code, int)
            and 400 <= status_code < 500
            and status_code != 429
            and bool(str(submit.get("code") or "").strip())
        )
        if typed_client_rejection:
            adapted["broker_status"] = "rejected"
        elif submit.get("broker_status") != "rejected":
            adapted["success"] = None
            return adapted
    if adapted.get("success") is False or adapted.get("broker_status") == "rejected":
        adapted["success"] = False
        adapted["error"] = (
            adapted.get("error")
            or adapted.get("response_message")
            or adapted.get("message")
            or "toss_order_rejected"
        )
        return adapted
    if (
        adapted.get("success") is not True
        or adapted.get("order_id") is None
        or adapted.get("approval_hash_digest") is None
    ):
        return adapted
    adapted["status"] = "acked" if order_type == "market" else "resting"
    adapted["broker_order_id"] = submit.get("order_id")
    adapted["idempotency_key"] = submit.get("client_order_id")
    return adapted


def _adapt_live_submit_response(
    submit: dict[str, Any], *, order_type: str
) -> dict[str, Any]:
    """Translate a real live-submit response into ``_classify_submit``'s shape.

    The real ``_place_order_impl(dry_run=False)`` response (see
    ``_record_kis_live_order`` in ``kis_live_ledger.py`` and
    ``_record_live_order`` in ``live_order_ledger.py``) is accepted-only at
    send: it carries ``broker_status in ("accepted", "rejected")`` and
    ``order_id``/``correlation_id`` — never a synchronous acked-vs-resting
    distinction, because that distinction doesn't exist in the broker's
    real-time API contract (it's an order_proposals-internal concept; fills
    are booked later by reconcile from broker evidence, per the KIS Live
    Order Fill-Evidence Gate / US & Crypto Live Order Fill-Evidence Gate
    design). Adapt the real shape into ``{status, broker_order_id}`` here so
    ``_classify_submit``'s existing tested contract stays untouched.
    """
    broker_status = submit.get("broker_status")
    if broker_status == "rejected":
        adapted = dict(submit)
        adapted["success"] = False
        adapted["error"] = (
            submit.get("response_message") or submit.get("message") or "broker_rejected"
        )
        return adapted
    if broker_status == "accepted":
        adapted = dict(submit)
        adapted["broker_order_id"] = submit.get("order_id")
        adapted["status"] = "acked" if order_type == "market" else "resting"
        return adapted
    # Defensive: unknown/missing broker_status shouldn't happen given
    # `_derive_live_send_status` only ever returns "accepted"/"rejected", but
    # leave the response untouched rather than raise — `_classify_submit`'s
    # existing ambiguous-response fallback (`record_unverified`) still
    # applies to whatever shape falls through here.
    return submit


_KIWOOM_MOCK_ACCOUNT_MODE = "kiwoom_mock"
_KIWOOM_MOCK_US_ACCOUNT_MODE = "kiwoom_mock_us"
_SLEEVE_LOT_ACCOUNTS = frozenset(
    {"upbit", "toss_live", _KIWOOM_MOCK_ACCOUNT_MODE, _KIWOOM_MOCK_US_ACCOUNT_MODE}
)


def _kiwoom_sleeve_kwargs(group: Any, rung: Any) -> dict[str, Any]:
    """hk 5421: the sleeve a Kiwoom mock rung is sent for, and the rung itself.

    Only the Kiwoom mock adapters read these: the place path checks the
    sleeve's exit quantity and budget on the shared account, excluding the
    rung being sent from the sleeve's open orders. Every other account mode
    gets nothing, so its submit call is unchanged.
    """
    if group.account_mode not in {
        _KIWOOM_MOCK_ACCOUNT_MODE,
        _KIWOOM_MOCK_US_ACCOUNT_MODE,
    }:
        return {}
    sleeve_id = getattr(group, "sleeve_id", None)
    rung_id = getattr(rung, "id", None)
    if sleeve_id is None or rung_id is None:
        return {}
    return {"sleeve_id": int(sleeve_id), "sleeve_rung_id": int(rung_id)}


def _kiwoom_mock_refusal(error_code: str, message: str) -> dict[str, Any]:
    """Pre-send refusal in the shape ``_classify_submit`` reads."""
    return {
        "success": False,
        "error_code": error_code,
        "error": message,
        "mutation_sent": False,
    }


def _kiwoom_mock_int_amount(value: Any) -> int | None:
    """Exact positive integer for a KR mock quantity/price, else ``None``.

    The mock order body carries integer KRW/share amounts and ``int(Decimal)``
    would silently floor a fractional rung. Refuse instead of truncating.
    """
    if value is None:
        return None
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if (
        not decimal_value.is_finite()
        or decimal_value <= 0
        or decimal_value != decimal_value.to_integral_value()
    ):
        return None
    return int(decimal_value)


def _adapt_kiwoom_preview_response(preview: dict[str, Any]) -> dict[str, Any]:
    """Pass the shared place preview through unchanged.

    ``_revalidate_place_rung`` reads ``success``/``price``/``quantity`` and the
    mock preview already carries exactly those.
    """
    return preview


def _adapt_kiwoom_submit_response(submit: dict[str, Any]) -> dict[str, Any]:
    """Map the shared KR mock place response into ``_classify_submit``'s shape.

    Three closed outcomes, never a guess:

    * accepted with a provable order number -> ``resting`` + ``broker_order_id``
      (a DAY limit order the broker acknowledged; fills are reconcile's job);
    * provably not sent (``status="not_submitted"``) -> explicit rejection with
      the service's own ``error_code`` as the reason;
    * anything else — ``acceptance_uncertain``, an unprovable ACK, a ledger
      write that failed after the ACK, or a duplicate key whose earlier outcome
      is unknown — drops ``success`` so the classifier records ``unverified``
      and never terminalizes an order that may exist at the broker.
    """
    from app.services.kiwoom_mock_place import broker_order_id_from

    status = submit.get("status")
    if submit.get("success") is True and submit.get("ledger_status") == "accepted":
        broker_order_id = broker_order_id_from(submit)
        if broker_order_id is not None:
            adapted = dict(submit)
            adapted["status"] = "resting"
            adapted["broker_order_id"] = broker_order_id
            adapted["idempotency_key"] = submit.get("client_order_id")
            return adapted
    if submit.get("ledger_status") == "rejected" or (
        status == "not_submitted" and submit.get("reconcile_required") is not True
    ):
        # The broker answered with an explicit rejection, or the place path
        # refused provably before any send. Both are terminal, not ambiguous.
        return {
            **submit,
            "success": False,
            "error": str(
                submit.get("error_code")
                or submit.get("error")
                or submit.get("return_msg")
                or "kiwoom_mock_order_rejected"
            ),
        }
    ambiguous = dict(submit)
    ambiguous.pop("success", None)
    return ambiguous


async def _place_kiwoom_mock_proposal_order(
    *,
    dry_run: bool,
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Proposal binding for the KR mock lane (hk 4732).

    Calls the same service-layer place function the ``kiwoom_mock_*`` MCP tool
    calls, so attribution, the send reservation and the ledger row land at the
    same boundary on both paths. Every refusal below happens before any broker
    call: the default-disabled config gate, the KRX/limit shape, and exact
    integer quantity/price.
    """
    from app.services.kiwoom_mock_place import (
        mock_config_error,
        place_kiwoom_mock_order,
    )

    config_error = mock_config_error()
    if config_error is not None:
        return config_error
    if str(kwargs.get("market") or "") != "equity_kr":
        return _kiwoom_mock_refusal(
            "kiwoom_mock_market_unsupported",
            "kiwoom_mock proposals support market='equity_kr' only",
        )
    if str(kwargs.get("order_type") or "") != "limit":
        return _kiwoom_mock_refusal(
            "kiwoom_mock_order_type_unsupported",
            "kiwoom_mock proposals support order_type='limit' only",
        )
    quantity = _kiwoom_mock_int_amount(kwargs.get("quantity"))
    price = _kiwoom_mock_int_amount(kwargs.get("price"))
    if quantity is None or price is None:
        return _kiwoom_mock_refusal(
            "kiwoom_mock_quantity_price_invalid",
            "kiwoom_mock requires a positive integer quantity and limit price",
        )
    response = await place_kiwoom_mock_order(
        symbol=kwargs.get("symbol"),
        side=kwargs.get("side"),
        quantity=quantity,
        price=price,
        exchange=None,
        dry_run=dry_run,
        strategy=kwargs.get("strategy"),
        rung=kwargs.get("rung"),
        correlation_id=kwargs.get("correlation_id"),
        pre_send_hook=kwargs.get("pre_send_hook"),
        sleeve_id=kwargs.get("sleeve_id"),
        sleeve_rung_id=kwargs.get("sleeve_rung_id"),
    )
    if dry_run:
        return _adapt_kiwoom_preview_response(response)
    return _adapt_kiwoom_submit_response(response)


def _kiwoom_mock_us_price(value: Any) -> Decimal | None:
    """Exact positive decimal for a US mock limit price, else ``None``.

    Unlike the KR lane the US body accepts fractional prices, so the check is
    "positive and finite", not "integer". ``float(str(...))`` is never used:
    the rung's Decimal is carried through unchanged.
    """
    if value is None:
        return None
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not decimal_value.is_finite() or decimal_value <= 0:
        return None
    return decimal_value


async def _place_kiwoom_mock_us_proposal_order(
    *,
    dry_run: bool,
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Proposal binding for the US mock lane (hk 4754).

    Calls the same service-layer place function the ``kiwoom_mock_us_*`` MCP
    tool calls, so attribution, the send reservation and the ledger row land at
    the same boundary on both paths. Every refusal below happens before any
    broker call: the default-disabled US config gate, the US/limit shape, and
    an exact positive quantity/price.
    """
    from app.services.kiwoom_mock_place import (
        place_kiwoom_mock_us_order,
        us_config_error,
    )

    config_error = us_config_error()
    if config_error is not None:
        return config_error
    if str(kwargs.get("market") or "") != "equity_us":
        return _kiwoom_mock_refusal(
            "kiwoom_mock_us_market_unsupported",
            "kiwoom_mock_us proposals support market='equity_us' only",
        )
    if str(kwargs.get("order_type") or "") != "limit":
        return _kiwoom_mock_refusal(
            "kiwoom_mock_us_order_type_unsupported",
            "kiwoom_mock_us proposals support order_type='limit' only",
        )
    quantity = _kiwoom_mock_int_amount(kwargs.get("quantity"))
    price = _kiwoom_mock_us_price(kwargs.get("price"))
    if quantity is None or price is None:
        return _kiwoom_mock_refusal(
            "kiwoom_mock_us_quantity_price_invalid",
            "kiwoom_mock_us requires a positive integer quantity and limit price",
        )
    response = await place_kiwoom_mock_us_order(
        symbol=kwargs.get("symbol"),
        side=kwargs.get("side"),
        quantity=quantity,
        price=price,
        trde_tp="00",
        market="us",
        dry_run=dry_run,
        strategy=kwargs.get("strategy"),
        rung=kwargs.get("rung"),
        correlation_id=kwargs.get("correlation_id"),
        pre_send_hook=kwargs.get("pre_send_hook"),
        sleeve_id=kwargs.get("sleeve_id"),
        sleeve_rung_id=kwargs.get("sleeve_rung_id"),
    )
    if dry_run:
        return response
    return _adapt_kiwoom_submit_response(response)


@contextmanager
def _optional_order_link_context(**kwargs: Any):
    """Bind observational identity without making it a submission gate."""
    try:
        from app.mcp_server.tooling.orders_toss_variants import (
            _bind_order_proposal_context,
        )

        binding = _bind_order_proposal_context(**kwargs)
        binding.__enter__()
    except Exception:  # noqa: BLE001 - observation must not gate submission
        logger.error("decision_order_evidence reason=context_unavailable")
        yield
        return
    try:
        yield
    finally:
        try:
            binding.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 - observation must not replace the result
            logger.error("decision_order_evidence reason=context_cleanup_failed")


async def _default_place_order_fn(**kwargs: Any) -> dict[str, Any]:
    """Production binding — delegates to the real order-execution impl.

    Tests exercise the dry-run preview chain with local seams; real
    broker/httpx calls are always mocked in tests per the ROB-816 global
    constraints. The dry-run preview response is passed through unchanged —
    ``_revalidate_rung`` already reads its real top-level keys
    (``price``/``quantity``/``success``/``approval_hash``).
    The live-submit (``dry_run=False``) response is translated via
    ``_adapt_live_submit_response`` before being handed to
    ``_classify_submit`` — see that helper's docstring and Task 13 report
    Finding 1 for why the raw response can't be classified directly.
    """
    account_mode = kwargs.pop("account_mode", None)
    proposal_client_order_id = kwargs.pop("proposal_client_order_id", None)
    cash_funding_target = kwargs.pop("cash_funding_target", None)
    cash_funding_shortfall = kwargs.pop("cash_funding_shortfall", None)
    parking_sell_ctx: ParkingSellContext | None = kwargs.pop("parking_sell_ctx", None)
    attributed_unit_cost: Decimal | None = kwargs.pop("attributed_unit_cost", None)
    if account_mode not in _SLEEVE_LOT_ACCOUNTS:
        attributed_unit_cost = None
    lot_kwargs = (
        {"attributed_unit_cost": attributed_unit_cost}
        if attributed_unit_cost is not None
        else {}
    )
    if parking_sell_ctx is not None and not parking_sell_ctx.matches(
        symbol=kwargs.get("symbol"),
        market=kwargs.get("market"),
        account_mode=account_mode,
        side=kwargs.get("side"),
        order_type=kwargs.get("order_type"),
        quantity=kwargs.get("quantity"),
        price=kwargs.get("price"),
    ):
        return {
            "success": False,
            "mutation_sent": False,
            "error_code": "parking_sell_binding_invalid",
        }
    if parking_sell_ctx is not None:
        original_hook = kwargs.get("pre_send_hook")

        async def parking_pre_send_hook() -> None:
            if original_hook is not None:
                await original_hook()
            if not parking_sell_ctx.send_ready():
                raise PreSendFreshnessError(("parking_sell_boundary",))

        kwargs["pre_send_hook"] = parking_pre_send_hook
    if account_mode == "toss_live":
        from app.mcp_server.tooling.orders_toss_variants import (
            _bind_order_proposal_context,
            _bind_toss_pre_send_hook,
            toss_place_order,
            toss_preview_order,
        )

        market = {"equity_kr": "kr", "equity_us": "us"}[str(kwargs["market"])]
        toss_kwargs = {
            "symbol": kwargs["symbol"],
            "side": kwargs["side"],
            "order_type": kwargs["order_type"],
            "quantity": _toss_decimal_arg(kwargs.get("quantity")),
            "price": _toss_decimal_arg(kwargs.get("price")),
            "market": market,
            "account_mode": account_mode,
            "rung": kwargs.get("rung"),
            "exit_intent": kwargs.get("exit_intent"),
            "exit_reason": kwargs.get("exit_reason"),
            "retrospective_id": kwargs.get("retrospective_id"),
            "approval_issue_id": kwargs.get("approval_issue_id"),
        }
        if kwargs.get("dry_run") is True:
            with _bind_order_proposal_context(
                client_order_id=str(proposal_client_order_id),
                correlation_id=None,
                rung=kwargs.get("rung"),
                cash_funding_target=cash_funding_target,
                cash_funding_shortfall=cash_funding_shortfall,
                parking_sell_ctx=parking_sell_ctx,
                **lot_kwargs,
            ):
                preview = await toss_preview_order(**toss_kwargs)
            return _adapt_toss_preview_response(preview)

        approval_hash = kwargs.get("approval_hash")
        if not _is_valid_toss_client_order_id(proposal_client_order_id):
            return {
                "success": False,
                "mutation_sent": False,
                "error_code": "invalid_toss_client_order_id",
                "error": (
                    "Toss clientOrderId must be at most 36 characters and match "
                    "[a-zA-Z0-9\\-_]+"
                ),
            }
        with (
            _bind_order_proposal_context(
                client_order_id=str(proposal_client_order_id),
                correlation_id=kwargs.get("correlation_id"),
                rung=kwargs.get("rung"),
                cash_funding_target=cash_funding_target,
                cash_funding_shortfall=cash_funding_shortfall,
                parking_sell_ctx=parking_sell_ctx,
                **lot_kwargs,
            ),
            _bind_toss_pre_send_hook(kwargs.get("pre_send_hook")),
        ):
            submit = await toss_place_order(
                **toss_kwargs,
                dry_run=False,
                confirm=True,
                approval_hash=approval_hash,
                reason=kwargs.get("reason"),
                thesis=kwargs.get("thesis"),
                strategy=kwargs.get("strategy"),
            )
        return _adapt_toss_submit_response(
            submit,
            order_type=str(kwargs.get("order_type")),
        )

    if (
        account_mode in {_KIWOOM_MOCK_ACCOUNT_MODE, _KIWOOM_MOCK_US_ACCOUNT_MODE}
        and attributed_unit_cost is not None
        and kwargs.get("order_type") == "limit"
        and kwargs.get("price") is not None
    ):
        floor = attributed_unit_cost * Decimal("1.01")
        if Decimal(str(kwargs["price"])) < floor:
            return _kiwoom_mock_refusal(
                "loss_sell_blocked",
                f"Sell price below strategy FIFO cost with fees * 1.01 = {floor:f}.",
            )

    if account_mode == _KIWOOM_MOCK_ACCOUNT_MODE:
        # hk 4732: the KR mock lane reuses the shared service-layer place
        # sequence (attribution → reservation → POST → ledger) instead of the
        # KIS/Upbit fallback below, which has no mock client. Preview and submit
        # are the same call; ``dry_run`` decides whether anything is sent.
        return await _place_kiwoom_mock_proposal_order(
            dry_run=kwargs.get("dry_run") is True,
            kwargs=kwargs,
        )

    if account_mode == _KIWOOM_MOCK_US_ACCOUNT_MODE:
        # hk 4754: same shared sequence, US seams (separate app keys, 9-digit
        # ord_no, ET trading day).
        return await _place_kiwoom_mock_us_proposal_order(
            dry_run=kwargs.get("dry_run") is True,
            kwargs=kwargs,
        )

    from app.mcp_server.tooling.order_execution import _place_order_impl

    # The proposal ledger stores quantity/limit_price as Decimal, but
    # `_place_order_impl`'s numeric paths assume the MCP tool layer's
    # float/int inputs — e.g. `_preview_buy` computes the fee as
    # `estimated_value * 0.0005`, which raises TypeError on Decimal and
    # surfaced to the operator as a bogus "guard_blocked" (2026-07-11
    # activation smoke, KRW-BTC canary). Normalize at this caller boundary;
    # the impl's float contract stays unchanged for every other caller.
    kwargs = {k: (float(v) if isinstance(v, Decimal) else v) for k, v in kwargs.items()}
    if cash_funding_target is not None:
        kwargs["cash_funding_target"] = cash_funding_target
    if cash_funding_shortfall is not None:
        # Keep this classifier input Decimal across the MCP float boundary.
        kwargs["cash_funding_shortfall"] = cash_funding_shortfall
    if parking_sell_ctx is not None:
        kwargs["parking_sell_ctx"] = parking_sell_ctx
    if proposal_client_order_id is not None:
        kwargs["client_order_id"] = str(proposal_client_order_id)

    submit = await _place_order_impl(
        **kwargs,
        **lot_kwargs,
        proposal_flow=True,
        proposal_account_mode=account_mode,
    )
    if kwargs.get("dry_run") is False:
        return _adapt_live_submit_response(
            submit, order_type=str(kwargs.get("order_type"))
        )
    return submit


async def _sleeve_lot_kwargs(
    service: OrderProposalsService, group: OrderProposal, rung: OrderProposalRung
) -> dict[str, Decimal]:
    if (
        rung.side != "sell"
        or group.account_mode not in _SLEEVE_LOT_ACCOUNTS
        or getattr(group, "sleeve_id", None) is None
        or getattr(group, "exit_handoff_id", None) is not None
        or group.exit_intent in {"loss_cut", CASH_FUNDING_EXIT_INTENT}
        or rung.quantity is None
    ):
        return {}
    quantity = Decimal(str(rung.quantity))
    if group.account_mode != "toss_live":
        if group.market == "crypto":
            # The order adapter sends eight decimal places. An adjusted
            # quantity could use a different FIFO slice.
            if Decimal(f"{float(quantity):.8f}") != quantity:
                return {}
            if rung.limit_price is not None:
                from app.services.brokers.upbit.orders import adjust_price_to_upbit_unit

                price = Decimal(str(rung.limit_price))
                if Decimal(str(adjust_price_to_upbit_unit(float(price)))) != price:
                    return {}
        elif (
            quantity != quantity.to_integral_value()
            or Decimal(str(float(quantity))) != quantity
            or (
                group.market == "equity_kr"
                and rung.limit_price is not None
                and Decimal(str(rung.limit_price)) % 1 != 0
            )
        ):
            return {}
    cost = await service.sleeve_sell_unit_cost(group, rung)
    return {} if cost is None else {"attributed_unit_cost": cost}


def _cash_funding_revalidation_kwargs(group: OrderProposal) -> dict[str, Any]:
    """Extract only durable §S177 inputs for execution revalidation.

    The source envelope was written by proposal creation after its fail-closed
    shortage read.  A malformed legacy/manual envelope intentionally yields
    ``None`` values so the downstream pure classifier rejects it; this helper
    never repairs or infers funding evidence.
    """
    if group.exit_intent != CASH_FUNDING_EXIT_INTENT:
        return {}
    source_asof = group.source_asof
    cash_funding = (
        source_asof.get("cash_funding") if isinstance(source_asof, dict) else None
    )
    raw_target = (
        cash_funding.get("funding_target")
        if isinstance(cash_funding, dict)
        and type(cash_funding.get("funding_target")) is dict
        else None
    )
    raw_shortfall = (
        cash_funding.get("measured_shortfall")
        if isinstance(cash_funding, dict)
        else None
    )
    shortfall: Decimal | None = None
    if type(raw_shortfall) is str:
        try:
            candidate = Decimal(raw_shortfall)
        except (InvalidOperation, ValueError):
            candidate = None
        if candidate is not None and candidate.is_finite():
            shortfall = candidate
    return {
        "cash_funding_target": raw_target,
        "cash_funding_shortfall": shortfall,
    }


async def _default_retrospective_lookup(retrospective_id: int) -> Any:
    from app.mcp_server.tooling.order_validation import (
        _get_retrospective_by_id_for_loss_cut,
    )

    return await _get_retrospective_by_id_for_loss_cut(retrospective_id)


async def preview_loss_cut_confirmation(
    *,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    now: datetime,
    place_order_fn: PlaceOrderFn = _default_place_order_fn,
    retrospective_lookup_fn: RetrospectiveLookupFn = _default_retrospective_lookup,
) -> dict[str, Any]:
    """Build read-only, fresh evidence for either loss-cut approval channel."""
    group, rungs = await service.get_proposal(proposal_id)
    if group.exit_intent != "loss_cut" or group.retrospective_id is None:
        raise OrderProposalError("loss_cut_confirmation_requires_loss_cut")
    retrospective = await _maybe_await(retrospective_lookup_fn(group.retrospective_id))
    if retrospective is None:
        raise OrderProposalError("loss_cut_confirmation_retrospective_missing")

    evidence_rungs: list[dict[str, Any]] = []
    for rung in rungs:
        if rung.state not in {"pending_approval", "needs_reconfirm"}:
            continue
        proposal_client_order_id = (
            _toss_proposal_client_order_id(proposal_id, rung.rung_index)
            if group.account_mode == "toss_live"
            else _proposal_client_order_id(proposal_id, rung.rung_index)
            if group.account_mode == "upbit"
            else None
        )
        preview = await _maybe_await(
            place_order_fn(
                dry_run=True,
                account_mode=group.account_mode,
                symbol=group.symbol,
                side=rung.side,
                market=group.market,
                order_type=group.order_type,
                quantity=rung.quantity,
                price=rung.limit_price,
                thesis=group.thesis,
                strategy=group.strategy,
                exit_intent=group.exit_intent,
                exit_reason=group.exit_reason,
                retrospective_id=group.retrospective_id,
                approval_issue_id=group.approval_issue_id,
                reason=_PREVIEW_REASON.format(rung=rung.rung_index),
                rung=rung.rung_index,
                **(
                    {"proposal_client_order_id": proposal_client_order_id}
                    if proposal_client_order_id is not None
                    else {}
                ),
            )
        )
        if preview.get("success") is False:
            raise OrderProposalError(
                str(preview.get("error") or "loss_cut_confirmation_preview_blocked")
            )
        try:
            current_price = Decimal(str(preview["current_price"]))
            avg_buy_price = Decimal(str(preview["avg_buy_price"]))
            slip_band = Decimal(str(preview["loss_cut_slip_band"]))
            observed_sellable_qty = Decimal(str(preview["observed_sellable_qty"]))
            observed_total_qty = Decimal(str(preview["observed_total_qty"]))
        except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
            raise OrderProposalError(
                "loss_cut_confirmation_preview_missing_price_context"
            ) from exc
        if avg_buy_price <= 0:
            raise OrderProposalError("loss_cut_confirmation_invalid_average_cost")
        requested_quantity = Decimal(str(rung.quantity))
        if (
            requested_quantity <= 0
            or observed_sellable_qty < 0
            or observed_total_qty < 0
            or observed_sellable_qty > observed_total_qty
        ):
            raise OrderProposalError("loss_cut_confirmation_position_scope_invalid")
        if requested_quantity > observed_sellable_qty:
            raise OrderProposalError("loss_cut_confirmation_quantity_exceeds_sellable")
        loss_pct = ((current_price - avg_buy_price) / avg_buy_price * 100).quantize(
            Decimal("0.01")
        )
        evidence_rungs.append(
            {
                "rung_index": rung.rung_index,
                "current_price": _norm(current_price),
                "avg_buy_price": _norm(avg_buy_price),
                "loss_pct": format(loss_pct, "f"),
                "loss_cut_slip_band": _norm(slip_band),
                "requested_quantity": _norm(requested_quantity),
                "limit_price": _norm(rung.limit_price),
                "observed_sellable_qty": _norm(observed_sellable_qty),
                "observed_total_qty": _norm(observed_total_qty),
                "observed_locked_qty": _norm(preview.get("observed_locked_qty")),
                "fill_distance": preview.get("fill_distance"),
                "warnings": list(preview.get("warnings") or []),
                "quote_observed_at": now.isoformat(),
            }
        )
    if not evidence_rungs:
        raise OrderProposalError("loss_cut_confirmation_has_no_eligible_rungs")
    lesson = " ".join(str(getattr(retrospective, "lesson", None) or "미기재").split())
    if len(lesson) > 240:
        lesson = lesson[:239] + "…"
    return {
        "rungs": evidence_rungs,
        "retrospective_id": group.retrospective_id,
        "lesson_excerpt": lesson,
        "retrospective_trigger_type": getattr(retrospective, "trigger_type", None),
        "retrospective_created_at": (
            value.isoformat()
            if isinstance(
                (value := getattr(retrospective, "created_at", None)), datetime
            )
            else None
        ),
        "exit_reason": group.exit_reason,
        "proposal_created_at": group.created_at.isoformat(),
        "observed_at": now.isoformat(),
    }


def _default_correlation_mint(
    *, group: OrderProposal, rung: OrderProposalRung, now: datetime
) -> str:
    discriminator: int | str = rung.rung_index
    if _kiwoom_sleeve_kwargs(group, rung).get("sleeve_rung_id") is not None:
        # hk 5421: a sleeve rung on a shared Kiwoom mock account names itself,
        # matching the send key the place path builds for it.
        from app.services.strategy_sleeves.shared_account import (
            sleeve_rung_discriminator,
        )

        discriminator = sleeve_rung_discriminator(rung.rung_index, rung.id)
    return live_correlation_id(
        account_scope=group.account_mode,
        symbol=group.symbol,
        side=rung.side,
        price=rung.limit_price if rung.limit_price is not None else Decimal("0"),
        quantity=rung.quantity,
        kst_trade_day=now_kst().strftime("%Y-%m-%d"),
        rung=discriminator,
    )


async def revalidate_and_submit(
    *,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    now: datetime,
    place_order_fn: PlaceOrderFn = _default_place_order_fn,
    correlation_mint: CorrelationMint = _default_correlation_mint,
    fetch_target_fn: TargetFetchFn = fetch_target_order,
    cancel_target_fn: TargetCancelFn = cancel_target_order,
    fetch_submit_evidence_fn: SubmitEvidenceFetchFn = fetch_submit_evidence,
    buying_power_claimer: BuyingPowerClaimer = default_buying_power_claimer,
    buying_power_releaser: BuyingPowerReleaser = default_buying_power_releaser,
    eligibility_gate: EligibilityGate | None = None,
    opposite_pending_check_fn: OppositePendingCheckFn = _default_toss_opposite_pending_check,
    window_evaluator: WindowEvaluator | None = None,
    expected_policy_stamp: str | None = None,
    now_fn: Clock | None = None,
    parking_sell_auto_enabled: bool = False,
    mandate_port: mandate_send.MandateSendPort | None = None,
) -> list[RungOutcome]:
    """Revalidate + (maybe) submit every ``pending_approval`` rung.

    Rungs not currently in ``pending_approval`` (already submitted, already
    terminal, etc.) are skipped — they are not eligible to re-enter the
    revalidation cycle from this call.
    """
    group, rungs = await service.get_proposal(proposal_id)
    if mandate_send.is_plan_bound(group):
        # hk 3795 T4c: a plan-bound send has no automatic path yet (T5) and one
        # shape (a single resting buy). Everything else is refused before any
        # broker work; the fence itself is committed in ``_revalidate_place_rung``.
        mandate_block = mandate_send.unsupported_shape_refusal(group, rungs)
        if mandate_block is None and eligibility_gate is not None:
            return [
                RungOutcome(
                    rung.rung_index,
                    "approval_required",
                    {"reason": "mandate_switch_off"},
                )
                for rung in rungs
                if rung.state == "pending_approval"
            ]
        if mandate_block is not None:
            return [
                RungOutcome(rung.rung_index, "guard_blocked", {"reason": mandate_block})
                for rung in rungs
                if rung.state == "pending_approval"
            ]
    block_reason = proposal_approval_block_reason(group)
    if block_reason is not None:
        return [
            RungOutcome(rung.rung_index, "error", {"error": block_reason})
            for rung in rungs
        ]
    pending_rungs = [rung for rung in rungs if rung.state == "pending_approval"]
    evaluate_window = window_evaluator or evaluate_approval_window
    clock = now_fn or (lambda: now)
    persisted_stamp = (group.source_asof or {}).get("approval_window_policy_stamp")
    active_policy_stamp = (
        expected_policy_stamp
        if expected_policy_stamp is not None
        else str(persisted_stamp)
        if persisted_stamp is not None
        else None
    )
    initial_window = await evaluate_approval_window_boundary(
        group,
        window_evaluator=evaluate_window,
        now_fn=clock,
        expected_policy_stamp=active_policy_stamp,
        rungs=pending_rungs,
    )
    if not initial_window.allowed:
        outcomes: list[RungOutcome] = []
        for rung in pending_rungs:
            outcomes.append(
                await _converge_window_block(
                    service=service,
                    group=group,
                    rung=rung,
                    decision=initial_window,
                    now=initial_window.observed_at,
                    restore_pre_send_state=False,
                )
            )
        return outcomes
    assert active_policy_stamp is not None
    if eligibility_gate is not None and len(pending_rungs) > 1:
        # Auto-dispatch must be lossless: submitting one ladder rung before a
        # later rung fails eligibility or buying-power checks would violate
        # the all-or-human-fallback contract. Until the submit path supports a
        # broker-side atomic ladder, multi-rung proposals stay human-gated.
        return [
            RungOutcome(
                rung.rung_index,
                "approval_required",
                {"reason": "multi_rung_requires_approval"},
            )
            for rung in pending_rungs
        ]
    outcomes: list[RungOutcome] = []
    for rung in rungs:
        if rung.state != "pending_approval":
            continue
        action = group.action or "place"
        if action == "replace":
            outcome = await _revalidate_replace_rung(
                service=service,
                group=group,
                rung=rung,
                now=now,
                place_order_fn=place_order_fn,
                fetch_target_fn=fetch_target_fn,
                cancel_target_fn=cancel_target_fn,
                correlation_mint=correlation_mint,
                fetch_submit_evidence_fn=fetch_submit_evidence_fn,
                eligibility_gate=eligibility_gate,
                window_evaluator=evaluate_window,
                expected_policy_stamp=active_policy_stamp,
                now_fn=clock,
                opposite_pending_check_fn=opposite_pending_check_fn,
            )
        elif action == "cancel":
            outcome = await _revalidate_cancel_rung(
                service=service,
                group=group,
                rung=rung,
                now=now,
                fetch_target_fn=fetch_target_fn,
                cancel_target_fn=cancel_target_fn,
                eligibility_gate=eligibility_gate,
                window_evaluator=evaluate_window,
                expected_policy_stamp=active_policy_stamp,
                now_fn=clock,
            )
        else:
            outcome = await _revalidate_place_rung(
                service=service,
                group=group,
                rung=rung,
                now=now,
                place_order_fn=place_order_fn,
                correlation_mint=correlation_mint,
                fetch_submit_evidence_fn=fetch_submit_evidence_fn,
                buying_power_claimer=buying_power_claimer,
                buying_power_releaser=buying_power_releaser,
                eligibility_gate=eligibility_gate,
                window_evaluator=evaluate_window,
                expected_policy_stamp=active_policy_stamp,
                now_fn=clock,
                parking_sell_auto_enabled=parking_sell_auto_enabled,
                mandate_port=mandate_port or mandate_send.DEFAULT_PORT,
            )
        outcomes.append(outcome)
    return outcomes


async def _apply_eligibility_gate(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    preview: dict[str, Any],
    now: datetime,
    eligibility_gate: EligibilityGate | None,
) -> RungOutcome | None:
    """Run the auto-dispatch eligibility gate, failing closed on any error.

    Returns ``None`` when the rung is eligible (or no gate is wired -- the
    manual Telegram-click path never passes one). Otherwise reverts the rung
    to ``pending_approval`` and returns an ``approval_required`` outcome so
    the caller falls back to the normal human-approval message instead of
    completing whatever broker action it was about to take.

    ROB-972 round-1 finding: this used to run only from
    ``_revalidate_place_rung``, so ``dispatch_proposal``'s auto-approve path
    could reach a toss_live/kis_live/upbit cancel or replace's broker
    mutation without ``evaluate_auto_approve_eligibility`` ever being
    consulted -- a same-day resting order could be auto-cancelled before the
    Telegram approval message was even sent.
    ``_revalidate_cancel_rung``/``_revalidate_replace_rung`` call this too.

    §141차: what those two callers pass as ``preview`` now differs, because the
    classifier no longer short-circuits on ``action_not_place``. A replace
    passes its real fresh preview (it is gated as a new resting rung and needs
    ``current_price``/``avg_buy_price``); a cancel still passes ``{}`` because
    it places no order and the classifier's cancel branch returns before it
    reads ``preview``. Both still run strictly before any broker mutation.
    """
    if eligibility_gate is None:
        return None
    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    try:
        decision = await _maybe_await(
            eligibility_gate(
                group=group,
                rung=rung,
                preview=preview,
                now=now,
            )
        )
        eligible = (
            decision.get("eligible")
            if isinstance(decision, dict)
            else getattr(decision, "eligible", False)
        )
        reason = (
            decision.get("reason")
            if isinstance(decision, dict)
            else getattr(decision, "reason", "eligibility_unknown")
        )
        details = (
            decision.get("details", {})
            if isinstance(decision, dict)
            else getattr(decision, "details", {})
        )
    except Exception as exc:  # noqa: BLE001 - auto path fails closed
        eligible = False
        reason = "eligibility_error"
        details = {"error": str(exc)}
        # #1053: the preview ran, so keep its diagnostic on the outcome for the
        # dispatch fallback row -- the gate never returned a decision to carry
        # it. The audit projector bounds it before storage.
        price_context = (
            preview.get("price_context_message") if isinstance(preview, dict) else None
        )
        if isinstance(price_context, str) and price_context.strip():
            details["price_context_message"] = price_context
    if eligible is True:
        return None
    await service.transition_rung(proposal_id, rung_index, new_state="pending_approval")
    return RungOutcome(
        rung_index,
        "approval_required",
        {"reason": str(reason), **dict(details or {})},
    )


async def _revalidate_place_rung(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    place_order_fn: PlaceOrderFn,
    correlation_mint: CorrelationMint,
    fetch_submit_evidence_fn: SubmitEvidenceFetchFn,
    buying_power_claimer: BuyingPowerClaimer,
    buying_power_releaser: BuyingPowerReleaser,
    eligibility_gate: EligibilityGate | None,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
    parking_sell_auto_enabled: bool,
    mandate_port: mandate_send.MandateSendPort | None = None,
) -> RungOutcome:
    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    # hk 5441 (design 5438 S5 d): an exit handoff card's live send is fenced on
    # its handoff and re-checks the account before the POST. Any other proposal
    # gets ``place_order_fn`` back unchanged.
    place_order_fn = exit_handoff_place_fn(group, place_order_fn)
    proposal_client_order_id = (
        _toss_proposal_client_order_id(proposal_id, rung_index)
        if group.account_mode == "toss_live"
        else _proposal_client_order_id(proposal_id, rung_index)
        if group.account_mode == "upbit"
        else None
    )
    parking_sell_ctx = (
        bind_parking_sell_context(group, rung) if parking_sell_auto_enabled else None
    )

    await service.transition_rung(proposal_id, rung_index, new_state="revalidating")

    if mandate_send.is_plan_bound(group):
        # hk 3795 §4.3 (나): the same best-effort blocking predicate runs before any
        # broker-backed preview, so a plan that became blocked after the callback's
        # read reaches neither preview nor mutation. Advice; the fence decides.
        early = await mandate_send.pre_preview_refusal(
            group, rung, now=now_fn(), port=mandate_port or mandate_send.DEFAULT_PORT
        )
        if early is not None:
            await service.transition_rung(
                proposal_id, rung_index, new_state="pending_approval"
            )
            return RungOutcome(rung_index, "guard_blocked", {"reason": early})

    # #1116 r4: the transition is awaited, so the session can roll across it.
    # The gate therefore runs after it, immediately before the broker preview
    # (a block restores the rung to pending_approval).
    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    try:
        preview = await _maybe_await(
            place_order_fn(
                dry_run=True,
                account_mode=group.account_mode,
                symbol=group.symbol,
                side=rung.side,
                market=group.market,
                order_type=group.order_type,
                quantity=rung.quantity,
                price=rung.limit_price,
                thesis=group.thesis,
                strategy=group.strategy,
                exit_intent=group.exit_intent,
                exit_reason=group.exit_reason,
                retrospective_id=group.retrospective_id,
                approval_issue_id=group.approval_issue_id,
                reason=_PREVIEW_REASON.format(rung=rung_index),
                rung=rung_index,
                **await _sleeve_lot_kwargs(service, group, rung),
                **_cash_funding_revalidation_kwargs(group),
                **(
                    {"parking_sell_ctx": parking_sell_ctx}
                    if parking_sell_ctx is not None
                    else {}
                ),
                **(
                    {"proposal_client_order_id": proposal_client_order_id}
                    if proposal_client_order_id is not None
                    else {}
                ),
            )
        )
    except Exception as exc:  # noqa: BLE001 - preview never reached the broker
        # Unlike a submit-phase exception, a preview-phase exception carries
        # no ambiguity about broker state (nothing was sent) — safe and
        # correct to make this retryable rather than parking it in a
        # non-revisitable holding state (see Task 13 review Finding 3).
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        return RungOutcome(
            rung_index,
            "error",
            {
                "error": str(exc),
                "not_evaluated_reason": AutoApproveNotEvaluatedReason.PREVIEW_EXCEPTION.value,
            },
        )

    if preview.get("success") is False:
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        guard_blocked = _is_guard_blocked_preview(preview)
        if guard_blocked and _is_loss_guard_preview(preview):
            # ROB-1238: the server just proved this proposal violates the
            # loss-sell guard. Record it so the row becomes retirable via the
            # ``server_loss_guard_invalid`` void authority instead of surviving
            # as a phantom behind a live approval button (BSX dd7a68d7).
            await service.record_loss_guard_verdict(
                proposal_id,
                rung_index=rung_index,
                error=str(preview.get("error") or ""),
                now=now_fn(),
            )
        return RungOutcome(
            rung_index,
            "guard_blocked" if guard_blocked else "error",
            {
                "error": preview.get("error"),
                "preview": preview,
                "not_evaluated_reason": AutoApproveNotEvaluatedReason.PREVIEW_FAILED.value,
            },
        )

    if group.account_mode == "toss_live":
        invalid_reason = _invalid_toss_preview_reason(
            preview,
            expected_client_order_id=proposal_client_order_id,
            order_type=group.order_type,
        )
        if invalid_reason is not None:
            await service.transition_rung(
                proposal_id, rung_index, new_state="pending_approval"
            )
            return RungOutcome(
                rung_index,
                "error",
                {
                    "error": f"invalid_toss_preview:{invalid_reason}",
                    "preview": preview,
                    "not_evaluated_reason": AutoApproveNotEvaluatedReason.PREVIEW_INVALID.value,
                },
            )

    # Market-order rungs have no `limit_price` by design (it's always None),
    # but `_build_preview` always backfills `preview["price"]` with the live
    # current price for market orders — comparing that against the stored
    # `None` would deterministically mismatch on every attempt. Degrade the
    # comparison to quantity-only for market-order rungs (Task 13 review
    # Finding 2); limit-order rungs keep the full price+quantity comparison.
    if rung.limit_price is None:
        before = {"limit_price": None, "quantity": _norm(rung.quantity)}
        after = {"limit_price": None, "quantity": _norm(preview.get("quantity"))}
    else:
        before = {
            "limit_price": _norm(rung.limit_price),
            "quantity": _norm(rung.quantity),
        }
        after = {
            "limit_price": _norm(preview.get("price")),
            "quantity": _norm(preview.get("quantity")),
        }
    if before != after:
        await service.mark_needs_reconfirm(proposal_id, rung_index, now=now)
        return RungOutcome(
            rung_index, "needs_reconfirm", {"before": before, "after": after}
        )

    gate_outcome = await _apply_eligibility_gate(
        service=service,
        group=group,
        rung=rung,
        preview=preview,
        now=now,
        eligibility_gate=eligibility_gate,
    )
    if gate_outcome is not None:
        return gate_outcome

    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    buying_power_reservation: tuple[str, Decimal, str | None] | None = None
    if rung.side == "buy" and rung.limit_price is not None:
        currency = currency_for_market(group.market)
        required = required_cash(
            quantity=Decimal(rung.quantity),
            limit_price=Decimal(rung.limit_price),
            preview=preview,
        )
        try:
            # The default claimer reads and provisionally subtracts under one
            # per-account/currency lock. This closes the gap where two rapid
            # approvals could both observe the same cached balance before
            # either broker POST was sent.
            claim = await _maybe_await(
                buying_power_claimer(
                    account_mode=group.account_mode,
                    broker_account_id=group.broker_account_id,
                    currency=currency,
                    amount=required,
                )
            )
        except Exception:  # noqa: BLE001 - UX gate deliberately fails open
            # This pre-submit comparison improves operator feedback; it is not
            # the authoritative safety control. If the advisory read is down,
            # preserve the existing submit path and let the broker make the
            # final buying-power decision.
            logger.warning(
                "order proposal buying-power lookup failed; continuing fail-open",
                exc_info=True,
            )
            claim = None
        claim_token: str | None = None
        if isinstance(claim, BuyingPowerClaim):
            available = claim.available
            claim_token = claim.token
        else:
            available = claim
        if available is not None and Decimal(available) < required:
            available_decimal = Decimal(available)
            await service.mark_needs_reconfirm(proposal_id, rung_index, now=now)
            return RungOutcome(
                rung_index,
                "needs_reconfirm",
                {
                    "reason": "insufficient_buying_power",
                    "currency": currency,
                    "available": decimal_text(available_decimal),
                    "required": decimal_text(required),
                    "shortfall": decimal_text(required - available_decimal),
                },
            )
        if available is not None:
            buying_power_reservation = (currency, required, claim_token)

    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        await _release_after_rejection(
            buying_power_releaser=buying_power_releaser,
            group=group,
            reservation=buying_power_reservation,
        )
        return window_outcome

    lifecycle_outcome = await _pre_submit_lifecycle_gate(
        service=service,
        group=group,
        rung=rung,
        now_fn=now_fn,
    )
    if lifecycle_outcome is not None:
        await _release_after_rejection(
            buying_power_releaser=buying_power_releaser,
            group=group,
            reservation=buying_power_reservation,
        )
        return lifecycle_outcome

    send_fence: mandate_send.SendFence | None = None
    if mandate_send.is_plan_bound(group):
        # hk 3795 T4c (§4.6): the fence is committed on its own session before the
        # rung leaves ``revalidating``; without a committed fence nothing is sent.
        fenced = await mandate_send.commit_fence_for_rung(
            group,
            rung,
            preview,
            now=now_fn(),
            port=mandate_port or mandate_send.DEFAULT_PORT,
        )
        if not isinstance(fenced, mandate_send.SendFence):
            await _release_after_rejection(
                buying_power_releaser=buying_power_releaser,
                group=group,
                reservation=buying_power_reservation,
            )
            await service.transition_rung(
                proposal_id, rung_index, new_state="pending_approval"
            )
            return RungOutcome(
                rung_index,
                "guard_blocked",
                {"reason": fenced.refusal, **fenced.detail},
            )
        send_fence = fenced

    await service.transition_rung(proposal_id, rung_index, new_state="approved")
    await service.transition_rung(proposal_id, rung_index, new_state="submitting")

    corr = await _maybe_await(correlation_mint(group=group, rung=rung, now=now))
    transport_gate = ApprovalWindowPreSendGate(
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
        # ROB-1460: only the auto path. A loss_cut is exempt from the approval
        # window so that a person can act at any hour; an automatic sell is not.
        # The classifier checked this too, but the send can land after the close.
        require_regular_session=(
            eligibility_gate is not None and group.exit_intent == "loss_cut"
        ),
    )

    send_hook: Callable[[], Awaitable[None]] = transport_gate
    loss_cut_hook: mandate_send.LossCutGuardHook | None = None
    if group.exit_intent == "loss_cut":
        # hk 3795 T4c, I14: just before the broker call a loss sale is checked once
        # more against its plan's thesis_broken evidence (best effort, refuses only).
        loss_cut_hook = mandate_send.LossCutGuardHook(
            inner=send_hook,
            refusal_fn=lambda: service.mandate_loss_cut_refusal(group),
        )
        send_hook = loss_cut_hook
    if send_fence is not None:
        send_hook = send_fence.hook(send_hook)

    try:
        with _optional_order_link_context(
            client_order_id=str(proposal_client_order_id or ""),
            correlation_id=corr,
            rung=rung_index,
            proposal_id=group.proposal_id,
            rung_index=rung_index,
            decision_id=getattr(group, "decision_id", None),
        ):
            submit = await _maybe_await(
                place_order_fn(
                    dry_run=False,
                    account_mode=group.account_mode,
                    symbol=group.symbol,
                    side=rung.side,
                    market=group.market,
                    order_type=group.order_type,
                    quantity=rung.quantity,
                    price=rung.limit_price,
                    thesis=group.thesis,
                    strategy=group.strategy,
                    exit_intent=group.exit_intent,
                    exit_reason=group.exit_reason,
                    retrospective_id=group.retrospective_id,
                    approval_issue_id=group.approval_issue_id,
                    reason=_SUBMIT_REASON.format(rung=rung_index),
                    approval_hash=preview.get("approval_hash"),
                    **(
                        {"proposal_client_order_id": proposal_client_order_id}
                        if proposal_client_order_id is not None
                        else {}
                    ),
                    rung=rung_index,
                    correlation_id=corr,
                    pre_send_hook=send_hook,
                    **await _sleeve_lot_kwargs(service, group, rung),
                    **_cash_funding_revalidation_kwargs(group),
                    **(
                        {"parking_sell_ctx": parking_sell_ctx}
                        if parking_sell_ctx is not None
                        else {}
                    ),
                    **_kiwoom_sleeve_kwargs(group, rung),
                )
            )
    except Exception as exc:  # noqa: BLE001 - broker call; ambiguous, not a void
        refused = _mandate_refusal_code(send_fence, loss_cut_hook)
        if refused is not None:
            return await _mandate_pre_send_refused(
                service=service,
                group=group,
                rung=rung,
                send_fence=send_fence,
                refused_code=refused,
                buying_power_releaser=buying_power_releaser,
                reservation=buying_power_reservation,
                now=now,
            )
        if transport_gate.blocked_decision is not None:
            if send_fence is not None:
                await send_fence.close_unsent("pre_send_refused")
            await _release_after_rejection(
                buying_power_releaser=buying_power_releaser,
                group=group,
                reservation=buying_power_reservation,
            )
            return await _converge_window_block(
                service=service,
                group=group,
                rung=rung,
                decision=transport_gate.blocked_decision,
                now=transport_gate.blocked_decision.observed_at,
                restore_pre_send_state=True,
            )
        if group.account_mode == "upbit":
            outcome = await _classify_submit(
                service=service,
                proposal_id=proposal_id,
                rung_index=rung_index,
                preview=preview,
                submit={"success": False, "error": str(exc)},
                corr=corr,
                now=now,
                account_mode=group.account_mode,
                market=group.market,
                identifier=proposal_client_order_id,
                fetch_submit_evidence_fn=fetch_submit_evidence_fn,
            )
        else:
            await service.record_unverified(
                proposal_id,
                rung_index,
                reason=f"submit_exception:{exc}",
                now=now,
                correlation_id=corr,
                idempotency_key=preview.get("idempotency_key"),
            )
            outcome = RungOutcome(rung_index, "unverified", {"error": str(exc)})
        return outcome

    refused = _mandate_refusal_code(send_fence, loss_cut_hook)
    if refused is not None:
        return await _mandate_pre_send_refused(
            service=service,
            group=group,
            rung=rung,
            send_fence=send_fence,
            refused_code=refused,
            buying_power_releaser=buying_power_releaser,
            reservation=buying_power_reservation,
            now=now,
        )
    if transport_gate.blocked_decision is not None:
        if send_fence is not None:
            await send_fence.close_unsent("pre_send_refused")
        await _release_after_rejection(
            buying_power_releaser=buying_power_releaser,
            group=group,
            reservation=buying_power_reservation,
        )
        return await _converge_window_block(
            service=service,
            group=group,
            rung=rung,
            decision=transport_gate.blocked_decision,
            now=transport_gate.blocked_decision.observed_at,
            restore_pre_send_state=True,
        )

    if (
        send_fence is not None
        and isinstance(submit, dict)
        and submit.get("success") is False
        and not mandate_send.is_affirmative_rejection(submit)
    ):
        # An untyped failure or an unknown outcome (a timeout after the request left,
        # ``outcome_unknown``) proves nothing about the broker (§4.6): the rung stays
        # unverified and the fence stays open, never released.
        await service.record_unverified(
            proposal_id,
            rung_index,
            reason=f"mandate_submit_unproven:{_truncate_submit_diagnostic(submit.get('error') or 'failure')}",
            now=now,
            correlation_id=corr,
            idempotency_key=preview.get("idempotency_key"),
        )
        return RungOutcome(rung_index, "unverified", {"submit": submit})

    # hk 5441 (design 5438 O1): an exit handoff card whose send provably made
    # no request ends here, in this approval's transaction, on the proof its
    # own send boundary returned. No identifier lookup: there is no order to
    # find, and a failed lookup would leave the rung ``unverified`` with a key,
    # which a card that never posted must not look like. The rung is rejected
    # with no key and no broker id; the nonce this approval consumed stays
    # consumed, so the card cannot be approved again.
    unsent_reason = card_unsent_reason(group, submit)
    if unsent_reason is not None:
        await _release_after_rejection(
            buying_power_releaser=buying_power_releaser,
            group=group,
            reservation=buying_power_reservation,
        )
        await service.record_rejected(
            proposal_id, rung_index, reason=unsent_reason, now=now
        )
        return RungOutcome(
            rung_index,
            "error",
            {"error": unsent_reason, "exit_handoff_proven_unsent": True},
        )

    outcome = await _classify_submit(
        service=service,
        proposal_id=proposal_id,
        rung_index=rung_index,
        preview=preview,
        submit=submit,
        corr=corr,
        now=now,
        account_mode=group.account_mode,
        market=group.market,
        identifier=proposal_client_order_id,
        fetch_submit_evidence_fn=fetch_submit_evidence_fn,
    )
    if outcome.result == "error":
        if send_fence is not None:
            # An explicit rejection proves nothing was accepted (§4.6): the fence
            # closes. Every other outcome (acked, resting, unverified) keeps it.
            await send_fence.close_rejected()
        await _release_after_rejection(
            buying_power_releaser=buying_power_releaser,
            group=group,
            reservation=buying_power_reservation,
        )
    await _record_exit_plan_after_accepted_buy(group, rung, outcome, now=now)
    return outcome


def _mandate_refusal_code(
    send_fence: mandate_send.SendFence | None,
    loss_cut_hook: mandate_send.LossCutGuardHook | None,
) -> str | None:
    if send_fence is not None and send_fence.refused_code is not None:
        return send_fence.refused_code
    if loss_cut_hook is not None:
        return loss_cut_hook.refused_code
    return None


async def _mandate_pre_send_refused(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    send_fence: mandate_send.SendFence | None,
    refused_code: str,
    buying_power_releaser: BuyingPowerReleaser,
    reservation: tuple[str, Decimal, str | None] | None,
    now: datetime,
) -> RungOutcome:
    """A mandate recheck at the HTTP edge refused: nothing was sent, a fence closes."""
    if send_fence is not None:
        await send_fence.close_unsent("pre_send_refused")
    await _release_after_rejection(
        buying_power_releaser=buying_power_releaser,
        group=group,
        reservation=reservation,
    )
    await service.restore_rung_after_pre_send_block(
        group.proposal_id, rung.rung_index, now=now, expired=False
    )
    return RungOutcome(rung.rung_index, "guard_blocked", {"reason": refused_code})


async def _record_exit_plan_after_accepted_buy(
    group: OrderProposal,
    rung: OrderProposalRung,
    outcome: RungOutcome,
    *,
    now: datetime,
) -> None:
    """ROB-1460: a buy the broker accepted gets an exit plan. Never raises."""
    if rung.side != "buy" or outcome.result not in {
        "submitted_acked",
        "submitted_resting",
    }:
        return
    source_asof = group.source_asof if isinstance(group.source_asof, dict) else {}
    await record_buy_exit_plan(
        account_mode=group.account_mode,
        market=group.market,
        symbol=group.symbol,
        price=rung.limit_price,
        quantity=rung.quantity,
        now=now,
        stated=source_asof.get(EXIT_PLAN_SOURCE_KEY),
        proposal_id=group.proposal_id,
        rung_index=rung.rung_index,
    )


async def _release_after_rejection(
    *,
    buying_power_releaser: BuyingPowerReleaser,
    group: OrderProposal,
    reservation: tuple[str, Decimal, str | None] | None,
) -> None:
    if reservation is None:
        return
    currency, amount, claim_token = reservation
    try:
        await _maybe_await(
            buying_power_releaser(
                account_mode=group.account_mode,
                broker_account_id=group.broker_account_id,
                currency=currency,
                claim_token=claim_token,
                amount=amount,
            )
        )
    except Exception:  # noqa: BLE001 - cache adjustment never changes broker outcome
        logger.warning(
            "order proposal buying-power claim release failed; ignoring",
            exc_info=True,
        )


def _target_mismatch_reason(
    approved: TargetOrderSnapshot,
    fresh: TargetOrderSnapshot,
) -> str | None:
    if fresh.status != "open":
        return f"target_not_open:{fresh.status}"
    if Decimal(fresh.remaining_quantity) <= 0:
        return "target_has_no_remaining_quantity"
    for field in (
        "broker_order_id",
        "symbol",
        "side",
        "order_type",
        "limit_price",
        "remaining_quantity",
    ):
        if getattr(approved, field) != getattr(fresh, field):
            return f"target_snapshot_mismatch:{field}"
    return None


async def _validate_target_action(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    fetch_target_fn: TargetFetchFn,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
) -> RungOutcome | None:
    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    await service.transition_rung(proposal_id, rung_index, new_state="revalidating")

    # #1116 r4: the window gate runs after the awaited transition, immediately
    # before the broker target read, so a session roll across the transition
    # is caught (a block restores the rung to pending_approval).
    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    try:
        target_id = group.target_broker_order_id
        if target_id is None:
            raise ValueError("target_broker_order_id_missing")
        approved = TargetOrderSnapshot.from_payload(
            (group.source_asof or {})["target_order_snapshot"]
        )
    except Exception as exc:
        await service.record_rejected(
            proposal_id, rung_index, reason=f"target_evidence_invalid:{exc}", now=now
        )
        return RungOutcome(rung_index, "error", {"error": str(exc)})

    try:
        fresh = await _maybe_await(
            fetch_target_fn(
                order_id=target_id,
                symbol=group.symbol,
                market=group.market,
                account_mode=group.account_mode,
                now=now,
            )
        )
        mismatch_reason = _target_mismatch_reason(approved, fresh)
    except Exception as exc:
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        return RungOutcome(rung_index, "error", {"error": f"target_fetch_error:{exc}"})

    if fresh is None:
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        return RungOutcome(rung_index, "error", {"error": "target_evidence_missing"})

    if mismatch_reason is not None:
        await service.record_rejected(
            proposal_id, rung_index, reason=mismatch_reason, now=now
        )
        return RungOutcome(rung_index, "error", {"error": mismatch_reason})
    return None


async def _revalidate_replace_preview(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    place_order_fn: PlaceOrderFn,
    proposal_client_order_id: str | None,
) -> tuple[dict[str, Any] | None, RungOutcome | None]:
    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    try:
        preview = await _maybe_await(
            place_order_fn(
                dry_run=True,
                symbol=group.symbol,
                side=rung.side,
                market=group.market,
                order_type=group.order_type,
                quantity=rung.quantity,
                price=rung.limit_price,
                thesis=group.thesis,
                strategy=group.strategy,
                exit_intent=group.exit_intent,
                exit_reason=group.exit_reason,
                retrospective_id=group.retrospective_id,
                approval_issue_id=group.approval_issue_id,
                reason=_PREVIEW_REASON.format(rung=rung_index),
                rung=rung_index,
                account_mode=group.account_mode,
                **_cash_funding_revalidation_kwargs(group),
                **(
                    {"proposal_client_order_id": proposal_client_order_id}
                    if proposal_client_order_id is not None
                    else {}
                ),
            )
        )
    except Exception as exc:
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        return None, RungOutcome(
            rung_index,
            "error",
            {
                "error": str(exc),
                "not_evaluated_reason": AutoApproveNotEvaluatedReason.PREVIEW_EXCEPTION.value,
            },
        )

    if preview.get("success") is False:
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        return None, RungOutcome(
            rung_index,
            "guard_blocked" if _is_guard_blocked_preview(preview) else "error",
            {
                "error": preview.get("error"),
                "preview": preview,
                "not_evaluated_reason": AutoApproveNotEvaluatedReason.PREVIEW_FAILED.value,
            },
        )

    if rung.limit_price is None:
        before = {"limit_price": None, "quantity": _norm(rung.quantity)}
        after = {"limit_price": None, "quantity": _norm(preview.get("quantity"))}
    else:
        before = {
            "limit_price": _norm(rung.limit_price),
            "quantity": _norm(rung.quantity),
        }
        after = {
            "limit_price": _norm(preview.get("price")),
            "quantity": _norm(preview.get("quantity")),
        }
    if before != after:
        await service.mark_needs_reconfirm(proposal_id, rung_index, now=now)
        return None, RungOutcome(
            rung_index, "needs_reconfirm", {"before": before, "after": after}
        )
    return preview, None


async def _cancel_and_confirm_target(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    fetch_target_fn: TargetFetchFn,
    cancel_target_fn: TargetCancelFn,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
) -> RungOutcome | None:
    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    target_id = group.target_broker_order_id
    if target_id is None:
        await service.record_rejected(
            proposal_id, rung_index, reason="target_broker_order_id_missing", now=now
        )
        return RungOutcome(
            rung_index, "error", {"error": "target_broker_order_id_missing"}
        )

    transport_gate = ApprovalWindowPreSendGate(
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    try:
        cancel_result = await _maybe_await(
            cancel_target_fn(
                order_id=target_id,
                symbol=group.symbol,
                market=group.market,
                account_mode=group.account_mode,
                pre_send_hook=transport_gate,
            )
        )
    except Exception as exc:
        if transport_gate.blocked_decision is not None:
            return await _converge_window_block(
                service=service,
                group=group,
                rung=rung,
                decision=transport_gate.blocked_decision,
                now=transport_gate.blocked_decision.observed_at,
                restore_pre_send_state=True,
            )
        await service.record_unverified(
            proposal_id, rung_index, reason=f"cancel_exception:{exc}", now=now
        )
        return RungOutcome(rung_index, "unverified", {"error": str(exc)})

    if transport_gate.blocked_decision is not None:
        return await _converge_window_block(
            service=service,
            group=group,
            rung=rung,
            decision=transport_gate.blocked_decision,
            now=transport_gate.blocked_decision.observed_at,
            restore_pre_send_state=True,
        )

    if not isinstance(cancel_result, dict) or cancel_result.get("success") is not True:
        reason = (
            str(cancel_result.get("error") or "cancel_rejected")
            if isinstance(cancel_result, dict)
            else "cancel_rejected"
        )
        await service.record_rejected(proposal_id, rung_index, reason=reason, now=now)
        return RungOutcome(rung_index, "error", {"error": "cancel_rejected"})

    try:
        confirmed = await _maybe_await(
            fetch_target_fn(
                order_id=target_id,
                symbol=group.symbol,
                market=group.market,
                account_mode=group.account_mode,
                now=now,
            )
        )
        confirmed_status = getattr(confirmed, "status", None)
    except Exception as exc:
        await service.record_unverified(
            proposal_id,
            rung_index,
            reason=f"cancel_confirmation_error:{exc}",
            now=now,
        )
        return RungOutcome(rung_index, "unverified", {"error": str(exc)})

    if confirmed is None:
        await service.record_unverified(
            proposal_id,
            rung_index,
            reason="cancel_confirmation_missing_evidence",
            now=now,
        )
        return RungOutcome(
            rung_index, "unverified", {"error": "cancel_confirmation_missing_evidence"}
        )
    if confirmed_status != "cancelled":
        await service.record_unverified(
            proposal_id,
            rung_index,
            reason=f"cancel_unconfirmed:{confirmed_status}",
            now=now,
        )
        return RungOutcome(rung_index, "unverified", {"error": "cancel_unconfirmed"})
    return None


async def _check_replace_opposite_pending(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    opposite_pending_check_fn: OppositePendingCheckFn,
) -> RungOutcome | None:
    """Pre-cancel guard: block a replace before it cancels the original.

    ``opposite_pending_check_fn`` is a no-op (returns ``None``) for every
    account_mode except toss_live -- see
    ``_default_toss_opposite_pending_check``. Any exception (e.g. the Toss
    client being unconfigured) fails closed: the rung reverts to
    ``pending_approval`` and the original order is never touched, same as a
    confirmed opposite-pending hit.
    """
    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    try:
        guard = await _maybe_await(
            opposite_pending_check_fn(
                account_mode=group.account_mode,
                market=group.market,
                symbol=group.symbol,
                side=rung.side,
            )
        )
    except Exception as exc:  # noqa: BLE001 - fail closed: never cancel on an unknown guard state
        await service.transition_rung(
            proposal_id, rung_index, new_state="pending_approval"
        )
        return RungOutcome(
            rung_index, "error", {"error": f"opposite_pending_check_error:{exc}"}
        )
    if guard is None:
        return None
    await service.transition_rung(proposal_id, rung_index, new_state="pending_approval")
    error = (
        guard.get("error") if isinstance(guard, dict) else None
    ) or "opposite_pending_order_exists"
    return RungOutcome(rung_index, "guard_blocked", {"error": error})


async def _revalidate_replace_rung(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    place_order_fn: PlaceOrderFn,
    fetch_target_fn: TargetFetchFn,
    cancel_target_fn: TargetCancelFn,
    correlation_mint: CorrelationMint,
    fetch_submit_evidence_fn: SubmitEvidenceFetchFn,
    eligibility_gate: EligibilityGate | None = None,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
    opposite_pending_check_fn: OppositePendingCheckFn = _default_toss_opposite_pending_check,
) -> RungOutcome:
    proposal_client_order_id = (
        _toss_proposal_client_order_id(group.proposal_id, rung.rung_index)
        if group.account_mode == "toss_live"
        else _proposal_client_order_id(group.proposal_id, rung.rung_index)
        if group.account_mode == "upbit"
        else None
    )
    target_outcome = await _validate_target_action(
        service=service,
        group=group,
        rung=rung,
        now=now,
        fetch_target_fn=fetch_target_fn,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if target_outcome is not None:
        return target_outcome

    if group.exit_intent == "loss_cut":
        # hk 3795 T4c, I14: a replacement loss sale is checked against its plan before
        # the first broker mutation (the cancel of the target), fail closed.
        loss_refusal = await service.mandate_loss_cut_refusal(group)
        if loss_refusal is not None:
            await service.restore_rung_after_pre_send_block(
                group.proposal_id, rung.rung_index, now=now, expired=False
            )
            return RungOutcome(
                rung.rung_index, "guard_blocked", {"reason": loss_refusal}
            )

    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    preview, preview_outcome = await _revalidate_replace_preview(
        service=service,
        group=group,
        rung=rung,
        now=now,
        place_order_fn=place_order_fn,
        proposal_client_order_id=proposal_client_order_id,
    )
    if preview_outcome is not None:
        return preview_outcome

    # ROB-972 round-1 finding: an auto-dispatch eligibility gate previously
    # only ran for `place` rungs, so a toss_live/kis_live/upbit auto-dispatch
    # could reach the cancel below without ever consulting
    # `evaluate_auto_approve_eligibility`. It is still consulted here, and
    # still before any broker mutation -- the preview above is a `dry_run`.
    #
    # §141차 moved this call from *before* the preview to *after* it. It used
    # to be able to run with `preview={}` because the classifier rejected
    # `action_not_place` before it ever read `preview`. Now that a replace is
    # classified as the new limit rung it actually is, the classifier needs the
    # same fresh preview a `place` gets -- `current_price` for marketability
    # and `avg_buy_price` for the sell profit proof. That is also the evidence
    # §156 requires before its narrow marketable take-profit-sell exception can
    # apply. Handing it an empty preview would demote every replace to
    # `preview_guard_failed`, i.e. re-implement the categorical exclusion
    # §141차 removed.
    gate_outcome = await _apply_eligibility_gate(
        service=service,
        group=group,
        rung=rung,
        preview=preview,
        now=now,
        eligibility_gate=eligibility_gate,
    )
    if gate_outcome is not None:
        return gate_outcome

    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    # ROB-972 round-1 finding: Toss's live place path rejects an
    # opposite-side pending order just before POST, but the dry-run preview
    # above never runs that scan -- so without this check, a replace could
    # cancel the original order below and then have the replacement
    # rejected by that same guard, leaving the operator with nothing
    # resting. Re-check here, before any cancel, so a losing race is caught
    # while the original order is still intact.
    opposite_outcome = await _check_replace_opposite_pending(
        service=service,
        group=group,
        rung=rung,
        now=now,
        opposite_pending_check_fn=opposite_pending_check_fn,
    )
    if opposite_outcome is not None:
        return opposite_outcome

    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    await service.transition_rung(proposal_id, rung_index, new_state="approved")
    await service.transition_rung(proposal_id, rung_index, new_state="submitting")
    cancel_outcome = await _cancel_and_confirm_target(
        service=service,
        group=group,
        rung=rung,
        now=now,
        fetch_target_fn=fetch_target_fn,
        cancel_target_fn=cancel_target_fn,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if cancel_outcome is not None:
        return cancel_outcome

    corr = await _maybe_await(correlation_mint(group=group, rung=rung, now=now))
    window_outcome = await _post_cancel_replace_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    transport_gate = ApprovalWindowPreSendGate(
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    # hk 3795 T4c, I14: the hook instance is kept so a refusal at the replacement's
    # POST is recorded with the already-confirmed cancellation, never lost.
    loss_hook: mandate_send.LossCutGuardHook | None = None
    replace_hook: Callable[[], Awaitable[None]] = transport_gate
    if group.exit_intent == "loss_cut":
        loss_hook = mandate_send.LossCutGuardHook(
            inner=transport_gate,
            refusal_fn=lambda: service.mandate_loss_cut_refusal(group),
        )
        replace_hook = loss_hook
    try:
        with _optional_order_link_context(
            client_order_id=str(proposal_client_order_id or ""),
            correlation_id=corr,
            rung=rung_index,
            proposal_id=group.proposal_id,
            rung_index=rung_index,
            decision_id=getattr(group, "decision_id", None),
        ):
            submit = await _maybe_await(
                place_order_fn(
                    dry_run=False,
                    symbol=group.symbol,
                    side=rung.side,
                    market=group.market,
                    order_type=group.order_type,
                    quantity=rung.quantity,
                    price=rung.limit_price,
                    thesis=group.thesis,
                    strategy=group.strategy,
                    exit_intent=group.exit_intent,
                    exit_reason=group.exit_reason,
                    retrospective_id=group.retrospective_id,
                    approval_issue_id=group.approval_issue_id,
                    reason=_SUBMIT_REASON.format(rung=rung_index),
                    approval_hash=preview.get("approval_hash"),
                    rung=rung_index,
                    correlation_id=corr,
                    account_mode=group.account_mode,
                    **_cash_funding_revalidation_kwargs(group),
                    **(
                        {"proposal_client_order_id": proposal_client_order_id}
                        if proposal_client_order_id is not None
                        else {}
                    ),
                    pre_send_hook=replace_hook,
                )
            )
    except Exception as exc:
        if loss_hook is not None and loss_hook.refused_code is not None:
            return await _record_post_cancel_mandate_block(
                service=service,
                group=group,
                rung=rung,
                refused_code=loss_hook.refused_code,
                now=now,
            )
        if transport_gate.blocked_decision is not None:
            return await _record_post_cancel_window_block(
                service=service,
                group=group,
                rung=rung,
                decision=transport_gate.blocked_decision,
            )
        if group.account_mode == "upbit":
            return await _classify_submit(
                service=service,
                proposal_id=proposal_id,
                rung_index=rung_index,
                preview=preview,
                submit={"success": False, "error": str(exc)},
                corr=corr,
                now=now,
                account_mode=group.account_mode,
                market=group.market,
                identifier=proposal_client_order_id,
                fetch_submit_evidence_fn=fetch_submit_evidence_fn,
            )
        await service.record_unverified(
            proposal_id,
            rung_index,
            reason=f"submit_exception:{exc}",
            now=now,
            correlation_id=corr,
            idempotency_key=preview.get("idempotency_key"),
        )
        return RungOutcome(rung_index, "unverified", {"error": str(exc)})
    if loss_hook is not None and loss_hook.refused_code is not None:
        return await _record_post_cancel_mandate_block(
            service=service,
            group=group,
            rung=rung,
            refused_code=loss_hook.refused_code,
            now=now,
        )
    if transport_gate.blocked_decision is not None:
        return await _record_post_cancel_window_block(
            service=service,
            group=group,
            rung=rung,
            decision=transport_gate.blocked_decision,
        )
    return await _classify_submit(
        service=service,
        proposal_id=proposal_id,
        rung_index=rung_index,
        preview=preview,
        submit=submit,
        corr=corr,
        now=now,
        account_mode=group.account_mode,
        market=group.market,
        identifier=proposal_client_order_id,
        fetch_submit_evidence_fn=fetch_submit_evidence_fn,
    )


async def _revalidate_cancel_rung(
    *,
    service: OrderProposalsService,
    group: OrderProposal,
    rung: OrderProposalRung,
    now: datetime,
    fetch_target_fn: TargetFetchFn,
    cancel_target_fn: TargetCancelFn,
    eligibility_gate: EligibilityGate | None = None,
    window_evaluator: WindowEvaluator,
    expected_policy_stamp: str,
    now_fn: Clock,
) -> RungOutcome:
    target_outcome = await _validate_target_action(
        service=service,
        group=group,
        rung=rung,
        now=now,
        fetch_target_fn=fetch_target_fn,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if target_outcome is not None:
        return target_outcome

    # ROB-972 round-1 finding: see the matching comment in
    # `_revalidate_replace_rung` -- without this, auto-dispatch could reach
    # `BROKER_CANCEL` below for a toss_live/kis_live/upbit cancel proposal
    # without ever consulting the eligibility gate.
    #
    # §141차: the empty `preview` here is now load-bearing rather than
    # incidental. A cancel places no order, so there is nothing to preview and
    # no amount to price; the classifier's `cancel` branch returns before it
    # reads `preview` and gates on target-ownership evidence + the tag scan
    # instead. Do not "fix" this by threading a preview through -- a cancel has
    # no order for `place_order_fn(dry_run=True)` to describe.
    gate_outcome = await _apply_eligibility_gate(
        service=service,
        group=group,
        rung=rung,
        preview={},
        now=now,
        eligibility_gate=eligibility_gate,
    )
    if gate_outcome is not None:
        return gate_outcome

    window_outcome = await _pre_mutation_window_gate(
        service=service,
        group=group,
        rung=rung,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if window_outcome is not None:
        return window_outcome

    proposal_id = group.proposal_id
    rung_index = rung.rung_index
    await service.transition_rung(proposal_id, rung_index, new_state="approved")
    await service.transition_rung(proposal_id, rung_index, new_state="submitting")
    cancel_outcome = await _cancel_and_confirm_target(
        service=service,
        group=group,
        rung=rung,
        now=now,
        fetch_target_fn=fetch_target_fn,
        cancel_target_fn=cancel_target_fn,
        window_evaluator=window_evaluator,
        expected_policy_stamp=expected_policy_stamp,
        now_fn=now_fn,
    )
    if cancel_outcome is not None:
        return cancel_outcome

    target_id = group.target_broker_order_id
    if target_id is None:
        raise AssertionError("target id validated before cancellation")
    await service.record_cancelled(
        proposal_id, rung_index, broker_order_id=target_id, now=now
    )
    return RungOutcome(rung_index, "cancelled", {})


async def _classify_submit(
    *,
    service: OrderProposalsService,
    proposal_id: uuid.UUID,
    rung_index: int,
    preview: dict[str, Any],
    submit: dict[str, Any],
    corr: str,
    now: datetime,
    account_mode: str,
    market: str,
    identifier: str | None,
    fetch_submit_evidence_fn: SubmitEvidenceFetchFn,
) -> RungOutcome:
    success = submit.get("success")

    if success is False:
        original_error = str(submit.get("error") or "submit_rejected")
        if account_mode == "upbit" and identifier is not None:
            evidence = await _maybe_await(
                fetch_submit_evidence_fn(
                    identifier=identifier,
                    account_mode=account_mode,
                    market=market,
                )
            )
            if evidence.outcome == "found":
                status = (
                    "resting" if evidence.broker_state in {"wait", "watch"} else "acked"
                )
                record_fn = (
                    service.record_resting
                    if status == "resting"
                    else service.record_ack
                )
                await record_fn(
                    proposal_id,
                    rung_index,
                    broker_order_id=evidence.broker_order_id,
                    correlation_id=corr,
                    idempotency_key=identifier,
                    approval_hash_digest=preview.get("approval_hash"),
                    now=now,
                )
                result: RungOutcomeResult = (
                    "submitted_resting" if status == "resting" else "submitted_acked"
                )
                return RungOutcome(
                    rung_index,
                    result,
                    {"submit": submit, "submit_evidence": evidence},
                )
            if evidence.outcome == "unknown":
                await service.record_unverified(
                    proposal_id,
                    rung_index,
                    reason=(
                        f"submit_evidence_unknown:{evidence.reason or original_error}"
                    ),
                    now=now,
                    correlation_id=corr,
                    idempotency_key=identifier,
                )
                return RungOutcome(
                    rung_index,
                    "unverified",
                    {"error": original_error, "submit_evidence": evidence},
                )
        # Explicit broker/guard rejection — not ambiguous, safe to terminalize.
        await service.record_rejected(
            proposal_id,
            rung_index,
            reason=original_error,
            now=now,
        )
        return RungOutcome(rung_index, "error", {"error": submit.get("error")})

    if success is True:
        status = submit.get("status")
        broker_order_id = submit.get("broker_order_id")
        if broker_order_id is not None and status in ("acked", "resting"):
            correlation_id = submit.get("correlation_id") or corr
            idempotency_key = submit.get("idempotency_key") or preview.get(
                "idempotency_key"
            )
            approval_hash_digest = submit.get("approval_hash_digest") or preview.get(
                "approval_hash"
            )
            record_fn = (
                service.record_ack if status == "acked" else service.record_resting
            )
            await record_fn(
                proposal_id,
                rung_index,
                broker_order_id=broker_order_id,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                approval_hash_digest=approval_hash_digest,
                now=now,
            )
            result: RungOutcomeResult = (
                "submitted_acked" if status == "acked" else "submitted_resting"
            )
            return RungOutcome(rung_index, result, {"submit": submit})

    # success is True but unrecognized status/missing broker_order_id, or
    # success is missing entirely (neither True nor False) — ambiguous.
    # Never auto-void on ambiguity (Principle #4).
    ambiguous_diagnostic = _truncate_submit_diagnostic(
        submit.get("error") or f"status={submit.get('status')!r}"
    )
    await service.record_unverified(
        proposal_id,
        rung_index,
        reason=f"ambiguous_submit_response:{ambiguous_diagnostic}",
        now=now,
        correlation_id=corr,
        idempotency_key=(
            identifier
            or submit.get("idempotency_key")
            or preview.get("idempotency_key")
        ),
    )
    return RungOutcome(rung_index, "unverified", {"submit": submit})
