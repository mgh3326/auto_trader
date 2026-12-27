"""OrderProposalsService — the ONLY writer surface for order_proposals (ROB-816).

Sessions are constructor-injected; this service flush()es (via the repository)
and never commits — callers own the transaction (see global-constraints.md).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import literal, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timezone import KST
from app.models.order_proposals import (
    OrderProposal,
    OrderProposalApprovalBatch,
    OrderProposalApprovalBatchMember,
    OrderProposalApprovalDispatchAttempt,
    OrderProposalApprovalEvent,
    OrderProposalLossCutScope,
    OrderProposalRung,
)
from app.models.review import TossLiveOrderLedger
from app.services.mandate import loss_guard as mandate_loss_guard
from app.services.mandate import proposal_gate
from app.services.mandate import store as mandate_store
from app.services.mandate import vocabulary as vocab
from app.services.order_proposals import mandate_quote
from app.services.order_proposals import state_machine as sm
from app.services.order_proposals.approval_window_contract import valid_until_block
from app.services.order_proposals.auto_approve_audit import (
    AUTO_APPROVE_NOT_EVALUATED_KEY,
    AutoApproveNotEvaluatedReason,
    append_auto_approve_rejection_attempt,
    build_auto_approve_cap_observations,
)
from app.services.order_proposals.batch_health import (
    batch_member_skip_category,
    batch_member_skip_intentional,
)
from app.services.order_proposals.broker_gateway import SUPPORTED_TARGET_ACTIONS
from app.services.order_proposals.buying_power import build_create_advisory
from app.services.order_proposals.cash_funding_exemption import (
    CASH_FUNDING_EXIT_INTENT,
    FundingTarget,
    parse_funding_target,
    resolve_cash_funding_exemption,
)
from app.services.order_proposals.decision_evidence import record_proposal_decision
from app.services.order_proposals.defensive_ttl import (
    DEFENSIVE_EXIT_INTENTS,
    resolve_defensive_valid_until,
)
from app.services.order_proposals.dispatch_contract import (
    ApprovalCardKind,
    ApprovalDispatchState,
    ApprovalPublication,
    CallbackEnvelope,
    CallbackGateSnapshot,
    DispatchBinding,
    TelegramDispatchResult,
    assert_callback_gate,
    build_membership_digest,
)
from app.services.order_proposals.errors import (
    OrderProposalDispatchNoLongerAuthorized,
    OrderProposalError,
    OrderProposalNotFound,
    OrderProposalUnsupportedTargetAction,
    OrderProposalVoidNotAuthorized,
)
from app.services.order_proposals.kis_leftover_inference import (
    EXPIRED_INFERENCE_VOID_REASON,
)
from app.services.order_proposals.parking_allowlist import (
    is_parking_daily_cap_exempt,
    is_parking_exposure_symbol,
    parking_scope,
)
from app.services.order_proposals.payload import (
    ProposalRungSpec,
    compute_proposal_payload_hash,
)
from app.services.order_proposals.repository import (
    OrderProposalRepository,
    order_owner_clause,
)
from app.services.order_proposals.rung_reason import classify_rung_void_reason
from app.services.order_proposals.target_order import (
    TargetOrderSnapshot,
    canonical_decimal,
)
from app.services.order_proposals.void_authorization import (
    CREATOR_AGENT_ID_KEY,
    LOSS_GUARD_VERDICT_KEY,
    SERVER_LOSS_GUARD_SOURCE,
    authorize_void,
    extract_creator_agent_id,
    extract_loss_guard_violation,
)
from app.services.trade_journal.trade_retrospective_service import (
    get_retrospective_by_id,
)

if TYPE_CHECKING:
    from app.services.order_proposals.approval_window import DayExpiryExpectation

logger = logging.getLogger(__name__)

_TOSS_AUTO_SUBMISSION_FREEZE_KEY = "toss_auto_submission_freeze"


def _clear_auto_approve_not_evaluated_stamp(source_asof: dict[str, Any]) -> None:
    """Remove a superseded non-evaluation claim after actual evaluation."""
    source_asof.pop(AUTO_APPROVE_NOT_EVALUATED_KEY, None)


def _is_durable_parking_daily_cap_exempt(
    source_asof: Any,
    rung_index: int,
    symbol: Any,
    *,
    account_mode: str,
    market: str,
) -> bool:
    """Trust only the writer's exact per-rung exclusion evidence.

    Legacy rows, ordinary/off-mode parking-symbol rows, and malformed
    projections remain charged. The current scope predicate is reapplied so a
    stale durable marker cannot exempt a symbol after an operator narrows its
    closed tuple.
    """
    if not isinstance(source_asof, Mapping):
        return False
    auto_approved = source_asof.get("auto_approved")
    if not isinstance(auto_approved, Mapping):
        return False
    eligibility = auto_approved.get("eligibility")
    if not isinstance(eligibility, Sequence) or isinstance(eligibility, (str, bytes)):
        return False
    for decision in eligibility:
        if not isinstance(decision, Mapping):
            continue
        if (
            type(decision.get("rung_index")) is not int
            or decision["rung_index"] != rung_index
            or decision.get("daily_cap_exempt") is not True
        ):
            continue
        return is_parking_daily_cap_exempt(
            symbol=symbol,
            account_mode=account_mode,
            market=market,
            mode=decision.get("mode"),
        )
    return False


_TOSS_RESOLVED_MUTATION_SIBLING_STATUSES = frozenset(
    {
        "filled",
        "cancelled",
        "replaced",
        "rejected",
        "cancel_rejected",
        "replace_rejected",
    }
)


def _log_dispatch_outcome(result: TelegramDispatchResult, *, surface: str) -> None:
    logger.log(
        logging.INFO if result.ok else logging.ERROR,
        "order_proposals.approval_dispatch.finalized",
        extra={
            "approval_surface": surface,
            "approval_dispatch_state": result.state.value,
            "approval_dispatch_ok": result.ok,
            "http_status": result.status_code,
            "telegram_error_code": result.error_code,
            "telegram_error_classification": (
                result.error_classification.value
                if result.error_classification is not None
                else None
            ),
            "payload_chars": result.payload_chars,
            "failure_code": result.failure_code,
        },
    )


@dataclass
class RungInput:
    rung_index: int
    side: str
    quantity: Decimal
    limit_price: Decimal | None
    notional: Decimal | None


_WATCH_TO_ORDER_SCOPE_ORIGIN: Literal["order_proposals"] = "order_proposals"
_WATCH_TO_ORDER_SCOPE_LOCK_UNAVAILABLE = "watch_to_order_scope_lock_unavailable"


@dataclass(frozen=True, slots=True)
class WatchToOrderScope:
    """The four-axis identity protected for one watcher proposal attempt.

    ``action`` is the caller's requested proposal action, not a fifth lookup
    axis: the inspection always reports every active proposal action in the
    protected account/symbol scope so an existing replace/cancel lineage cannot
    be mistaken for absence.
    """

    symbol: str
    market: str
    account_mode: str
    broker_account_id: str | None
    action: str


@dataclass(frozen=True, slots=True)
class WatchToOrderScopeRung:
    """One immutable rung snapshot returned by the watcher scope seam."""

    rung_index: int
    side: str
    state: str
    broker_order_id: str | None
    correlation_id: str | None


@dataclass(frozen=True, slots=True)
class WatchToOrderScopeGroup:
    """One active group and every one of its rung states.

    ``origin_marker`` identifies this as proposal-ledger evidence when callers
    combine it with their own broker observations.  ``proposer`` and
    ``strategy`` retain the group-level provenance without leaking repository
    models outside this service boundary.
    """

    proposal_id: uuid.UUID
    root_proposal_id: uuid.UUID
    lifecycle_state: str
    action: str
    proposer: str
    strategy: str | None
    rungs: tuple[WatchToOrderScopeRung, ...]
    origin_marker: Literal["order_proposals"] = _WATCH_TO_ORDER_SCOPE_ORIGIN

    @property
    def all_rung_states(self) -> tuple[str, ...]:
        """Ordered state projection for consumers that only need states."""
        return tuple(rung.state for rung in self.rungs)


@dataclass(frozen=True, slots=True)
class WatchToOrderScopeInspection:
    """The lock-backed result for a watcher read-then-create transaction.

    A caller may proceed only when ``lock_acquired`` is true, and must keep the
    same ``OrderProposalsService`` and uncommitted transaction through
    ``create_proposal_in_watch_to_order_scope``.  A lock failure deliberately
    returns no snapshot: a stale or best-effort read is not clearance to create.
    """

    scope: WatchToOrderScope
    lock_acquired: bool
    active_groups: tuple[WatchToOrderScopeGroup, ...]
    lock_failure_code: str | None = None
    origin_marker: Literal["order_proposals"] = _WATCH_TO_ORDER_SCOPE_ORIGIN
    _reservation_token: str | None = None

    @property
    def groups(self) -> tuple[WatchToOrderScopeGroup, ...]:
        """Alias kept for consumers that name the collection generically."""
        return self.active_groups

    @property
    def origin(self) -> Literal["order_proposals"]:
        """Short provenance alias for evidence envelopes."""
        return self.origin_marker


@dataclass(frozen=True, slots=True)
class _WatchToOrderScopeReservation:
    token: str
    transaction: Any
    active_group_proposal_ids: frozenset[uuid.UUID]


@dataclass(frozen=True)
class BatchMemberSnapshot:
    member_id: int
    proposal_id: uuid.UUID
    approval_nonce: str
    approval_message_id: int
    dispatch_binding: DispatchBinding


@dataclass(frozen=True)
class BatchRegistration:
    batch: OrderProposalApprovalBatch
    member_count: int
    summary_action: Literal["none", "send"]
    binding: DispatchBinding | None = None


@dataclass(frozen=True)
class ExpirySweepResult:
    """One group ``sweep_expired`` transitioned to ``expired`` (ROB-897).

    ``chat_id``/``message_id`` mirror what ``order_proposal_void`` reads from
    ``source_asof`` -- they are ``None`` when the proposal was never dispatched
    to Telegram (e.g. auto-approved or created before ``ORDER_PROPOSALS_TELEGRAM_ENABLED``).
    """

    proposal_id: uuid.UUID
    symbol: str
    chat_id: str | None
    message_id: int | None


@dataclass(frozen=True)
class ExpiredDefensiveProposal:
    """One expired/voided loss_cut/defensive_trim proposal for handoff (ROB-929).

    ``needs_reassessment`` is always ``True`` -- every entry in this list is,
    by construction, a defensive proposal that died without a human decision
    and needs a fresh current-price judgment next session.
    """

    proposal_id: uuid.UUID
    symbol: str
    side: str
    market: str
    exit_intent: str
    lifecycle_state: str
    limit_price: Decimal | None
    valid_until: datetime | None
    expired_or_voided_at: datetime
    needs_reassessment: bool = True


# (account_mode, market) combinations the submit path
# (revalidation.py's `_default_place_order_fn`) actually routes correctly.
# Toss has a dedicated adapter; `_place_order_impl` remains the KIS/Upbit-only
# fallback and has no `account_mode` parameter. Reject any other combination at
# create time rather than let a mock/paper/wrong-broker proposal reach submit.
# hk 4732: `kiwoom_mock`/`equity_kr` is a place-only capability — the KR mock
# lane has no broker order id to target for replace/cancel through
# `SUPPORTED_TARGET_ACTIONS`, so those two actions stay unchanged.
# hk 4754: `kiwoom_mock_us`/`equity_us` joins on the same terms (place only).
_SUBMITTABLE_ACCOUNT_MODE_MARKETS: frozenset[tuple[str, str]] = frozenset(
    {
        ("kis_live", "equity_kr"),
        ("kis_live", "equity_us"),
        ("kiwoom_mock", "equity_kr"),
        ("kiwoom_mock_us", "equity_us"),
        ("toss_live", "equity_kr"),
        ("toss_live", "equity_us"),
        ("upbit", "crypto"),
    }
)

_ACTION_CAPABILITIES = {
    "place": _SUBMITTABLE_ACCOUNT_MODE_MARKETS,
    "replace": SUPPORTED_TARGET_ACTIONS,
    "cancel": SUPPORTED_TARGET_ACTIONS,
}

# Display order only -- purely cosmetic grouping for the human-facing
# "allowed: ..." message and the supported_matrix response field. Any
# account_mode/market absent from these tuples still sorts, just after the
# named ones.
_ACCOUNT_MODE_DISPLAY_ORDER = (
    "kis_live",
    "kiwoom_mock",
    "kiwoom_mock_us",
    "toss_live",
    "upbit",
)
_MARKET_DISPLAY_ORDER = ("equity_kr", "equity_us", "crypto")


def _capability_sort_key(order: tuple[str, ...]) -> Callable[[str], tuple[int, str]]:
    def key(value: str) -> tuple[int, str]:
        try:
            return (order.index(value), value)
        except ValueError:
            return (len(order), value)

    return key


def _format_action_capabilities(pairs: frozenset[tuple[str, str]]) -> str:
    by_mode: dict[str, list[str]] = {}
    for mode, market in pairs:
        by_mode.setdefault(mode, []).append(market)
    mode_key = _capability_sort_key(_ACCOUNT_MODE_DISPLAY_ORDER)
    market_key = _capability_sort_key(_MARKET_DISPLAY_ORDER)
    parts = [
        f"{mode}×{'|'.join(sorted(by_mode[mode], key=market_key))}"
        for mode in sorted(by_mode, key=mode_key)
    ]
    return ", ".join(parts) + "; market aliases kr→equity_kr, us→equity_us"


def _action_contract_message(action: str) -> str:
    """Allowed-combinations text for one action, derived from its own
    capability set -- never a different action's set (ROB-972: cancel/replace
    rejections previously reused place's message and falsely advertised
    support they didn't have).
    """
    return f"allowed: {_format_action_capabilities(_ACTION_CAPABILITIES[action])}"


def _supported_matrix() -> dict[str, list[dict[str, str]]]:
    """Structured per-action allowed account_mode/market pairs.

    Derived from the same ``_ACTION_CAPABILITIES`` sets ``_action_contract_message``
    reads, so the matrix and the human-facing text can never drift apart.
    """
    mode_key = _capability_sort_key(_ACCOUNT_MODE_DISPLAY_ORDER)
    market_key = _capability_sort_key(_MARKET_DISPLAY_ORDER)
    return {
        action: [
            {"account_mode": mode, "market": market}
            for mode, market in sorted(
                pairs, key=lambda pair: (mode_key(pair[0]), market_key(pair[1]))
            )
        ]
        for action, pairs in _ACTION_CAPABILITIES.items()
    }


_LOSS_CUT_EXIT_REASONS = frozenset({"stop_loss", "thesis_change"})
_LOSS_CUT_TRIGGER_TYPES = frozenset({"stop_loss", "thesis_change"})
_LOSS_CUT_MAX_AGE = timedelta(hours=72)
_UNVERIFIED_VOID_SETTLEMENT_GRACE = timedelta(minutes=5)
_VOIDABLE_RUNG_STATES = frozenset(
    {"draft", "pending_approval", "revalidating", "needs_reconfirm", "approved"}
)
# Canonical set now lives in state_machine (ROB-1284: the repository's
# rung-driven candidate scan needs it too). Aliased here to keep call sites.
_EVIDENCE_ACCEPTING_RUNG_STATES = sm.EVIDENCE_ACCEPTING_RUNG_STATES
_LOSS_CUT_CONFIRMATION_KEY = "loss_cut_confirmation"
_LOSS_CUT_CONFIRMABLE_RUNG_STATES = frozenset({"pending_approval", "needs_reconfirm"})
_SUPERSEDE_INVALIDATABLE_RUNG_STATES = frozenset(
    {"pending_approval", "needs_reconfirm"}
)
_APPROVAL_TERMINAL_GROUP_STATES = frozenset(
    {"terminal", "rejected", "expired", "voided", "superseded"}
)


def _approval_secret_digest(value: str) -> str:
    """Hash opaque browser ceremony material before it reaches durable state."""
    return hashlib.sha256(value.encode()).hexdigest()


def proposal_approval_block_reason(group: OrderProposal) -> str | None:
    """Return the stable operator-facing reason a group cannot be approved."""
    if group.superseded_by_proposal_id is not None:
        return f"proposal_superseded_by:{group.superseded_by_proposal_id}"
    if group.lifecycle_state == "superseded":
        return "proposal_superseded_by:unknown"
    if group.lifecycle_state in _APPROVAL_TERMINAL_GROUP_STATES:
        return f"proposal_terminal:{group.lifecycle_state}"
    return None


#: hk 8469 — where a proposal's human approval card is published.
APPROVAL_CHANNELS: frozenset[str] = frozenset({"telegram", "board"})


def _proposal_callback_block_reason(group: OrderProposal, *, nonce: str) -> str | None:
    """Apply snapshot-independent callback blocks in stable precedence order."""
    block_reason = proposal_approval_block_reason(group)
    if block_reason is not None and block_reason.startswith("proposal_superseded_by:"):
        return block_reason
    if group.approval_nonce == nonce and group.approval_nonce_used_at is not None:
        return "nonce_replay"
    return block_reason


def batch_member_block_reason(
    group: OrderProposal,
    rungs: list[OrderProposalRung],
    *,
    now: datetime,
) -> str | None:
    """Return why a proposal cannot be represented by a batch trigger."""
    block_reason = proposal_approval_block_reason(group)
    if block_reason is not None:
        return block_reason
    if group.exit_intent == "loss_cut":
        return "loss_cut_excluded"
    if group.exit_intent == CASH_FUNDING_EXIT_INTENT:
        return "cash_funding_excluded"
    if isinstance((group.source_asof or {}).get("auto_approved"), dict):
        return "auto_approved_excluded"
    if group.approval_dispatch_state != ApprovalDispatchState.SENT_CURRENT.value:
        return "approval_dispatch_not_current"
    if group.approval_dispatch_card_kind not in {
        ApprovalCardKind.MANUAL.value,
        ApprovalCardKind.RECONFIRM.value,
    }:
        return "approval_card_kind_not_batchable"
    validity_block = valid_until_block(group.valid_until, now=now)
    if validity_block is not None:
        code, detail = validity_block
        return f"approval_window:{code.value}:{detail}"
    if not group.approval_nonce:
        return "approval_nonce_missing"
    if group.approval_nonce_used_at is not None:
        return "approval_nonce_used"
    if not any(rung.state == "pending_approval" for rung in rungs):
        return "no_pending_approval_rungs"
    return None


def _log_batch_member_skip(*, proposal_id: uuid.UUID, reason: str) -> None:
    """Record why a published approval card did not enter a batch.

    Registration runs after the individual card was already delivered. A bare
    ``return None`` leaves a published card with no trace of why it is absent
    from the batch surface; the durable member row is the positive evidence and
    this log is the negative evidence.
    """
    intentional = batch_member_skip_intentional(reason)
    logger.log(
        logging.INFO if intentional else logging.WARNING,
        "order_proposals.batch_member_skipped",
        extra={
            "proposal_id": str(proposal_id),
            "reason": batch_member_skip_category(reason),
            "intentional": intentional,
        },
    )


def check_action_capability(
    *, action: str | None, account_mode: str, market: str
) -> str:
    """Validate (account_mode, market) is supported for ``action``.

    Raises ``OrderProposalUnsupportedTargetAction`` (a structured, per-action
    ``supported_matrix``) when unsupported. Returns the normalized action
    ("place" default) on success.

    Callers creating a replace/cancel proposal must run this check *before*
    ``fetch_target_order`` -- that function has its own, narrower
    ``SUPPORTED_TARGET_ACTIONS`` gate with an unstructured message, and would
    otherwise be the first thing to reject an unsupported combination,
    silently bypassing this structured error (ROB-972).
    """
    normalized = action or "place"
    if normalized not in _ACTION_CAPABILITIES:
        raise OrderProposalError("action must be one of: place, replace, cancel")
    if (account_mode, market) not in _ACTION_CAPABILITIES[normalized]:
        raise OrderProposalUnsupportedTargetAction(
            "unsupported account_mode/market/action: "
            f"{account_mode}/{market}/{normalized} "
            f"({_action_contract_message(normalized)})",
            supported_matrix=_supported_matrix(),
            requested={
                "account_mode": account_mode,
                "market": market,
                "action": normalized,
            },
        )
    return normalized


def _validate_action_contract(
    *,
    action: str | None,
    account_mode: str,
    market: str,
    symbol: str,
    side: str,
    order_type: str,
    rungs: list[RungInput],
    target_broker_order_id: str | None,
    target_order_snapshot: dict[str, str | None] | None,
) -> tuple[str, TargetOrderSnapshot | None]:
    normalized = check_action_capability(
        action=action, account_mode=account_mode, market=market
    )
    if normalized == "place":
        if target_broker_order_id is not None or target_order_snapshot is not None:
            raise OrderProposalError("place proposal cannot target a broker order")
        return normalized, None
    if len(rungs) != 1:
        raise OrderProposalError(f"{normalized} proposal requires exactly one rung")
    if not target_broker_order_id or target_order_snapshot is None:
        raise OrderProposalError(f"{normalized} requires target broker evidence")

    snapshot = TargetOrderSnapshot.from_payload(target_order_snapshot)
    if snapshot.broker_order_id != target_broker_order_id:
        raise OrderProposalError("target broker order id does not match snapshot")
    if snapshot.status != "open" or Decimal(snapshot.remaining_quantity) <= 0:
        raise OrderProposalError(
            "target broker order must be open with remaining quantity"
        )
    if (
        snapshot.symbol != symbol
        or snapshot.side != side
        or snapshot.order_type != order_type
    ):
        raise OrderProposalError("target broker evidence conflicts with proposal")
    if normalized == "cancel":
        rung = rungs[0]
        if (
            canonical_decimal(rung.quantity) != snapshot.remaining_quantity
            or canonical_decimal(rung.limit_price) != snapshot.limit_price
            or rung.side != snapshot.side
        ):
            raise OrderProposalError("cancel rung must equal target broker snapshot")
    return normalized, snapshot


class OrderProposalsService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = OrderProposalRepository(session)
        # A reservation is intentionally service-instance local.  The public
        # watcher create companion below requires the same service + open DB
        # transaction that acquired the PostgreSQL xact lock.
        self._watch_to_order_scope_reservations: dict[
            str, _WatchToOrderScopeReservation
        ] = {}

    async def acquire_target_mutation_lock(self, group: OrderProposal) -> bool:
        """Serialize replace/cancel transactions for one broker order target.

        The transaction-scoped advisory lock must be acquired before any
        proposal row lock.  This avoids two independently-created proposals
        both cancelling/replacing the same broker order while still allowing
        distinct ladder orders to proceed independently.
        """
        action = group.action or "place"
        if action not in {"replace", "cancel"}:
            return False
        if not group.target_broker_order_id:
            raise OrderProposalError("target action requires target_broker_order_id")

        await self.acquire_broker_order_mutation_lock(
            group, group.target_broker_order_id
        )
        return True

    async def acquire_broker_order_mutation_lock(
        self, group: OrderProposal, broker_order_id: str
    ) -> None:
        """Serialize any mutation targeting one concrete broker order."""
        if not broker_order_id.strip():
            raise OrderProposalError("broker_order_id is required for mutation lock")

        lock_key = "|".join(
            (
                "order_proposal_target",
                group.account_mode,
                group.market,
                group.broker_account_id or "",
                broker_order_id,
            )
        )
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )

    @staticmethod
    def _watch_to_order_scope_lock_key(scope: WatchToOrderScope) -> str:
        """Build an unambiguous lock key for the exact four-axis scope.

        JSON preserves the distinction between a missing broker account
        (``None``) and an empty identifier.  The requested action is excluded
        on purpose: a watcher must not create while any action is reserving the
        same account/symbol scope.
        """
        return json.dumps(
            {
                "namespace": "order_proposals.watch_to_order_scope.v1",
                "symbol": scope.symbol,
                "market": scope.market,
                "account_mode": scope.account_mode,
                "broker_account_id": scope.broker_account_id,
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )

    async def inspect_watch_to_order_scope(
        self,
        symbol: str,
        market: str,
        account_mode: str,
        broker_account_id: str | None,
        action: str = "place",
    ) -> WatchToOrderScopeInspection:
        """Atomically reserve and inspect one watcher create scope.

        The nonblocking transaction lock is obtained *before* the read and is
        retained until the caller commits or rolls back this session.  A second
        watcher for the same scope receives ``lock_acquired=False`` immediately
        and no groups; it must create zero proposals.  The successful caller
        must keep this same service/session transaction through
        :meth:`create_proposal_in_watch_to_order_scope`.

        ``active_groups`` means at least one non-terminal rung exists.  That is
        deliberately rung-based instead of lifecycle-based: a superseded group
        can still carry a broker-resting rung.
        """
        normalized_action = check_action_capability(
            action=action,
            account_mode=account_mode,
            market=market,
        )
        scope = WatchToOrderScope(
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            broker_account_id=broker_account_id,
            action=normalized_action,
        )
        lock_key = self._watch_to_order_scope_lock_key(scope)
        if not await self._repo.try_acquire_watch_to_order_scope_lock(lock_key):
            return WatchToOrderScopeInspection(
                scope=scope,
                lock_acquired=False,
                active_groups=(),
                lock_failure_code=_WATCH_TO_ORDER_SCOPE_LOCK_UNAVAILABLE,
            )

        groups = await self._repo.list_active_watch_to_order_scope_groups(
            symbol=scope.symbol,
            market=scope.market,
            account_mode=scope.account_mode,
            broker_account_id=scope.broker_account_id,
        )
        snapshots: list[WatchToOrderScopeGroup] = []
        for group in groups:
            rungs = await self._repo.list_rungs(group.id)
            snapshots.append(
                WatchToOrderScopeGroup(
                    proposal_id=group.proposal_id,
                    root_proposal_id=group.root_proposal_id,
                    lifecycle_state=group.lifecycle_state,
                    action=group.action or "place",
                    proposer=group.proposer,
                    strategy=group.strategy,
                    rungs=tuple(
                        WatchToOrderScopeRung(
                            rung_index=rung.rung_index,
                            side=rung.side,
                            state=rung.state,
                            broker_order_id=rung.broker_order_id,
                            correlation_id=rung.correlation_id,
                        )
                        for rung in rungs
                    ),
                )
            )

        transaction = self._session.sync_session.get_transaction()
        if transaction is None or not transaction.is_active:
            # A transaction-scoped lock without a live transaction cannot
            # protect a later create.  This should be unreachable after the
            # execute above, but returning a closed result keeps this boundary
            # fail-closed under unusual session configurations.
            return WatchToOrderScopeInspection(
                scope=scope,
                lock_acquired=False,
                active_groups=(),
                lock_failure_code=_WATCH_TO_ORDER_SCOPE_LOCK_UNAVAILABLE,
            )
        token = uuid.uuid4().hex
        self._watch_to_order_scope_reservations[lock_key] = (
            _WatchToOrderScopeReservation(
                token=token,
                transaction=transaction,
                active_group_proposal_ids=frozenset(
                    group.proposal_id for group in snapshots
                ),
            )
        )
        return WatchToOrderScopeInspection(
            scope=scope,
            lock_acquired=True,
            active_groups=tuple(snapshots),
            _reservation_token=token,
        )

    async def create_proposal_in_watch_to_order_scope(
        self,
        inspection: WatchToOrderScopeInspection,
        **kwargs: Any,
    ) -> OrderProposal:
        """Create only from a still-held, empty watcher scope reservation.

        This is additive: ordinary ``create_proposal`` remains unchanged for
        existing callers.  New watcher consumers use this companion so a lost
        try-lock, a transaction boundary, a scope mismatch, or any active rung
        is a fail-closed zero-create result.
        """
        scope = inspection.scope
        lock_key = self._watch_to_order_scope_lock_key(scope)
        reservation = self._watch_to_order_scope_reservations.get(lock_key)
        transaction = self._session.sync_session.get_transaction()
        if (
            not inspection.lock_acquired
            or inspection._reservation_token is None
            or reservation is None
            or reservation.token != inspection._reservation_token
            or transaction is None
            or reservation.transaction is not transaction
            or not transaction.is_active
        ):
            raise OrderProposalError("watch_to_order_scope_reservation_unavailable")

        requested_scope = {
            "symbol": kwargs.get("symbol"),
            "market": kwargs.get("market"),
            "account_mode": kwargs.get("account_mode"),
            "broker_account_id": kwargs.get("broker_account_id"),
            "action": kwargs.get("action") or "place",
        }
        expected_scope = {
            "symbol": scope.symbol,
            "market": scope.market,
            "account_mode": scope.account_mode,
            "broker_account_id": scope.broker_account_id,
            "action": scope.action,
        }
        if requested_scope != expected_scope:
            raise OrderProposalError("watch_to_order_scope_mismatch")
        if reservation.active_group_proposal_ids:
            raise OrderProposalError("watch_to_order_scope_active_rungs_present")
        # One reservation authorizes one proposal group only.  Consume it before
        # validation/insert so an exception cannot be retried into a second
        # create from the same stale empty snapshot.
        self._watch_to_order_scope_reservations.pop(lock_key, None)
        return await self.create_proposal(**kwargs)

    async def create_proposal(
        self,
        *,
        symbol: str,
        market: str,
        account_mode: str,
        side: str,
        order_type: str,
        proposer: str,
        rungs: list[RungInput],
        thesis: str | None = None,
        strategy: str | None = None,
        rationale: dict | None = None,
        broker_account_id: str | None = None,
        lot_context: dict | None = None,
        valid_until: datetime | None = None,
        exit_intent: str | None = None,
        exit_reason: str | None = None,
        retrospective_id: int | None = None,
        approval_issue_id: str | None = None,
        correlation_id: str | None = None,
        source_asof: dict | None = None,
        creator_agent_id: str | None = None,
        supersedes_proposal_id: uuid.UUID | None = None,
        action: str | None = None,
        target_broker_order_id: str | None = None,
        target_order_snapshot: dict[str, str | None] | None = None,
        now: datetime | None = None,
        sleeve_id: int | None = None,
        candidate_ref: dict[str, Any] | None = None,
        decision_price_text: str | None = None,
        exit_handoff_id: int | None = None,
        mandate_plan_id: int | None = None,
        tranche_index: int | None = None,
        approval_channel: str | None = None,
    ) -> OrderProposal:
        if not rungs:
            raise ValueError("at least one rung required")
        resolved_channel = (
            approval_channel or settings.ORDER_PROPOSALS_DEFAULT_APPROVAL_CHANNEL
        )
        if resolved_channel not in APPROVAL_CHANNELS:
            raise OrderProposalError("approval_channel_invalid")
        if exit_handoff_id is not None and (
            isinstance(exit_handoff_id, bool) or not isinstance(exit_handoff_id, int)
        ):
            raise OrderProposalError("exit_handoff_id must be an integer")
        if sleeve_id is not None and (
            isinstance(sleeve_id, bool) or not isinstance(sleeve_id, int)
        ):
            raise OrderProposalError("sleeve_id must be an integer")
        normalized_action, target_snapshot = _validate_action_contract(
            action=action,
            account_mode=account_mode,
            market=market,
            symbol=symbol,
            side=side,
            order_type=order_type,
            rungs=rungs,
            target_broker_order_id=target_broker_order_id,
            target_order_snapshot=target_order_snapshot,
        )
        normalized_target_snapshot = (
            target_snapshot.to_payload() if target_snapshot is not None else None
        )
        merged_source_asof = dict(source_asof or {})
        if normalized_target_snapshot is not None:
            merged_source_asof["target_order_snapshot"] = normalized_target_snapshot
        # ROB-1238: ownership for the void authorization gate. Written here from
        # the server-resolved MCP caller identity, never from a tool argument,
        # and unconditionally overwritten so a caller-supplied ``source_asof``
        # cannot pre-seed someone else's id. An unknown caller stores nothing,
        # which leaves the row voidable only by a server-confirmed authority.
        merged_source_asof.pop(CREATOR_AGENT_ID_KEY, None)
        normalized_creator = (creator_agent_id or "").strip()
        if normalized_creator:
            merged_source_asof[CREATOR_AGENT_ID_KEY] = normalized_creator
        now = now or datetime.now(UTC)
        self._require_timezone_aware(now)
        mandate = None
        if mandate_plan_id is not None or tranche_index is not None:
            if mandate_plan_id is None or tranche_index is None:
                raise OrderProposalError("mandate_binding_mismatch")
            if not proposal_gate.proposal_account_allowed(
                account_mode, settings.MANDATE_PLAN_PROPOSAL_ACCOUNT_MODES
            ):
                raise OrderProposalError("mandate_account_not_enabled")
            if (
                vocab.realm_of(account_mode) == "live"
                and settings.ORDER_PROPOSALS_AUTO_APPROVE
            ):
                # hk 3795 §4.6 "배포 순서" (1): until T5 gives every automatic send the
                # same fence-area protocol, the legacy automatic dispatch must be
                # stopped for the whole human pilot. A refusal only; nothing is sent.
                raise OrderProposalError("mandate_auto_dispatch_active")
            if broker_account_id is not None:
                raise OrderProposalError("mandate_account_mismatch")
            if (
                normalized_action != "place"
                or side != "buy"
                or order_type != "limit"
                or len(rungs) != 1
                or rungs[0].side != "buy"
                or exit_intent is not None
                or supersedes_proposal_id is not None
            ):
                raise OrderProposalError("mandate_binding_mismatch")
            mandate = await proposal_gate.lock_plan_proposal(
                self._session, mandate_plan_id, tranche_index
            )
            mandate.check_binding(
                symbol=symbol, market=market, account_mode=account_mode
            )
            if sleeve_id is not None and sleeve_id != mandate.sleeve.id:
                raise OrderProposalError("mandate_binding_mismatch")
            limit = rungs[0].limit_price
            quantity = rungs[0].quantity
            if (
                limit is None
                or not limit.is_finite()
                or limit <= 0
                or not quantity.is_finite()
                or quantity <= 0
            ):
                raise OrderProposalError("mandate_price_unavailable")
            quote = await proposal_gate.load_proposal_quote(
                mandate, mandate_quote.read_plan_quote
            )
            if quote is None:
                raise OrderProposalError("mandate_ask_unavailable")
            if not quote.current_price.is_finite() or quote.current_price <= 0:
                raise OrderProposalError("mandate_price_unavailable")
            ask_checked_at = proposal_gate.ask_check_time(now, quote.read_at)
            band_refusal = proposal_gate.check_near_ask(
                limit_price=limit,
                best_ask=quote.best_ask,
                observed_at=quote.ask_observed_at,
                tick_size=quote.tick_size,
                premium_bps=mandate.terms.entry_max_premium_bps,
                now=ask_checked_at,
            )
            mandate_quote.record_quote_use(
                quote,
                stage="create",
                checked_at=ask_checked_at,
                gate_result=band_refusal[0] if band_refusal else "accepted",
            )
            if band_refusal is not None:
                raise OrderProposalError(band_refusal[0])
            await proposal_gate.check_proposal_creation(
                self._session,
                mandate,
                notional=max(limit, quote.current_price) * quantity,
                now=now,
            )
            sleeve_id = mandate.sleeve.id
            broker_account_id = mandate.plan.account_ref
            thesis = mandate.plan.thesis
        defensive_floor = (
            resolve_defensive_valid_until(market, now)
            if exit_intent in DEFENSIVE_EXIT_INTENTS
            else None
        )
        if valid_until is None:
            valid_until = (now.astimezone(KST) + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        else:
            self._require_timezone_aware(valid_until)
            if valid_until <= now:
                raise OrderProposalError("valid_until must be in the future")
        # ROB-929: loss_cut proposals must stay approvable through the next
        # observed Telegram approval window -- this only raises a too-short
        # valid_until (default or caller-supplied) up to that window's end; a
        # caller-supplied longer window is left untouched. DEFENSIVE_EXIT_INTENTS
        # also names "defensive_trim" for forward-compat with the read-only
        # handoff surface below, but _validate_exit_binding still rejects
        # exit_intent="defensive_trim" at create time (no execution-path
        # support yet) -- so only loss_cut can reach here in practice today.
        if defensive_floor is not None and valid_until < defensive_floor:
            valid_until = defensive_floor
        if exit_intent == "loss_cut" and isinstance(approval_issue_id, str):
            approval_issue_id = approval_issue_id.strip()
        await self._validate_exit_binding(
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            broker_account_id=broker_account_id,
            side=side,
            order_type=order_type,
            rungs=rungs,
            exit_intent=exit_intent,
            exit_reason=exit_reason,
            retrospective_id=retrospective_id,
            approval_issue_id=approval_issue_id,
            source_asof=merged_source_asof,
            now=now,
        )
        if exit_intent == "loss_cut":
            # hk 3795 T4c, I14 (§5.2): a loss sale of an instrument with an unreleased
            # live plan needs that plan's thesis_broken evidence. Taken under the
            # symbol lock so a plan registration and this proposal each see the
            # other's committed row. Only ever adds a refusal.
            refusal = await self.mandate_loss_cut_refusal(
                market=market,
                symbol=symbol,
                retrospective_id=retrospective_id,
                approval_issue_id=approval_issue_id,
                lock_symbol=True,
            )
            if refusal is not None:
                raise OrderProposalError(refusal)
        proposal_id = uuid.uuid4()
        root_id = proposal_id
        superseded_group: OrderProposal | None = None
        if supersedes_proposal_id is not None:
            superseded_group = await self._repo.get_group_by_proposal_id(
                supersedes_proposal_id, for_update=True
            )
            if superseded_group is None:
                raise OrderProposalNotFound(str(supersedes_proposal_id))
            if getattr(superseded_group, "mandate_plan_id", None) is not None:
                raise OrderProposalError("mandate_binding_mismatch")
            root_id = superseded_group.root_proposal_id
            # ROB-1470: a revision stays in its sleeve. Omitting sleeve_id
            # inherits it; naming another sleeve (or dropping out of one by
            # superseding into an untagged book) is refused.
            if sleeve_id is None:
                sleeve_id = superseded_group.sleeve_id
            elif sleeve_id != superseded_group.sleeve_id:
                raise OrderProposalError(
                    "a revision must keep the superseded proposal's sleeve"
                )
        if sleeve_id is not None:
            await self._validate_sleeve_binding(
                sleeve_id=sleeve_id, account_mode=account_mode, market=market
            )
        # hk 5441 (design 5438 S5, S7): the only card that may tag a go-path
        # sleeve is the one that claims its exit handoff, here, in the
        # transaction that inserts it.
        await self._claim_exit_handoff_card(
            exit_handoff_id=exit_handoff_id,
            sleeve_id=sleeve_id,
            proposal_id=proposal_id,
            symbol=symbol,
            side=side,
            action=normalized_action,
            is_revision=supersedes_proposal_id is not None,
            rungs=rungs,
            now=now,
        )

        payload_hash = compute_proposal_payload_hash(
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            order_type=order_type,
            exit_intent=exit_intent,
            exit_reason=exit_reason,
            retrospective_id=retrospective_id,
            approval_issue_id=approval_issue_id,
            action=normalized_action,
            target_broker_order_id=target_broker_order_id,
            target_order_snapshot=normalized_target_snapshot,
            rungs=[
                ProposalRungSpec(
                    r.rung_index,
                    r.side,
                    str(r.quantity),
                    None if r.limit_price is None else str(r.limit_price),
                    None if r.notional is None else str(r.notional),
                )
                for r in rungs
            ],
        )

        decision_id = await record_proposal_decision(
            self._session,
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            side=side,
            action=normalized_action,
            proposer=proposer,
            strategy=strategy,
            sleeve_id=sleeve_id,
            rungs=rungs,
            source_asof=merged_source_asof,
            candidate_ref=candidate_ref,
            decision_price_text=decision_price_text,
            now=now,
        )
        group = await self._repo.insert_group(
            proposal_id=proposal_id,
            root_proposal_id=root_id,
            revision=1,
            supersedes_proposal_id=supersedes_proposal_id,
            no_resubmit=False,
            payload_hash=payload_hash,
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            side=side,
            order_type=order_type,
            proposer=proposer,
            thesis=thesis,
            strategy=strategy,
            rationale=rationale,
            broker_account_id=broker_account_id,
            lot_context=lot_context,
            action=normalized_action,
            target_broker_order_id=target_broker_order_id,
            exit_intent=exit_intent,
            exit_reason=exit_reason,
            retrospective_id=retrospective_id,
            approval_issue_id=approval_issue_id,
            sleeve_id=sleeve_id,
            exit_handoff_id=exit_handoff_id,
            decision_id=decision_id,
            mandate_plan_id=mandate_plan_id,
            mandate_tranche_index=tranche_index,
            # hk 8469: telegram stays NULL so its rows are unchanged.
            approval_channel="board" if resolved_channel == "board" else None,
            lifecycle_state="proposed",
            correlation_id=correlation_id,
            valid_until=valid_until,
            source_asof=merged_source_asof or None,
        )
        for r in rungs:
            await self._repo.insert_rung(
                proposal_pk=group.id,
                rung_index=r.rung_index,
                side=r.side,
                quantity=r.quantity,
                limit_price=r.limit_price,
                notional=r.notional,
                state="pending_approval",
            )
        if mandate is not None:
            assert mandate_plan_id is not None and tranche_index is not None
            if not mandate.state.tranche(tranche_index).armed:
                await mandate_store.append_plan_event(
                    self._session,
                    plan_id=mandate_plan_id,
                    event="tranche_armed",
                    actor=proposer,
                    tranche_index=tranche_index,
                )
            await mandate_store.append_plan_event(
                self._session,
                plan_id=mandate_plan_id,
                event="tranche_proposed",
                actor=proposer,
                tranche_index=tranche_index,
                proposal_id=proposal_id,
            )
        if superseded_group is not None:
            superseded_rungs = await self._repo.list_rungs(superseded_group.id)
            for superseded_rung in superseded_rungs:
                if superseded_rung.state not in _SUPERSEDE_INVALIDATABLE_RUNG_STATES:
                    continue
                sm.assert_rung_transition(superseded_rung.state, "superseded")
                await self._repo.update_rung(
                    superseded_rung,
                    state="superseded",
                    updated_at=now,
                )
            await self._repo.update_group(
                superseded_group,
                lifecycle_state="superseded",
                superseded_by_proposal_id=proposal_id,
                approval_nonce_used_at=now,
            )
        return group

    async def mandate_loss_cut_refusal(
        self,
        group: Any = None,
        *,
        market: str | None = None,
        symbol: str | None = None,
        retrospective_id: Any = None,
        approval_issue_id: Any = None,
        lock_symbol: bool = False,
    ) -> str | None:
        """I14 reader: ``None`` or a closed ``mandate_*`` refusal (hk 3795 T4c).

        Pass a stored proposal as ``group`` (approval callback, pre-send) or the
        fields of one being created. A group that is not a ``loss_cut`` is never
        looked at. A plan or event that cannot be read refuses (fail closed).
        """
        if group is not None:
            if getattr(group, "exit_intent", None) != "loss_cut":
                return None
            market = group.market
            symbol = group.symbol
            retrospective_id = group.retrospective_id
            approval_issue_id = group.approval_issue_id
        assert market is not None and symbol is not None
        try:
            return await mandate_loss_guard.loss_cut_refusal(
                self._session,
                market=market,
                symbol=symbol,
                retrospective_id=retrospective_id,
                approval_issue_id=approval_issue_id,
                lock_symbol=lock_symbol,
            )
        except Exception:  # noqa: BLE001 - an unreadable plan refuses the loss sale
            logger.warning("mandate loss_cut guard could not read plans", exc_info=True)
            return "mandate_unreadable"

    async def _validate_sleeve_binding(
        self, *, sleeve_id: int, account_mode: str, market: str
    ) -> None:
        """ROB-1470: a tagged proposal must name a sleeve of its account/market.

        The DB trigger enforces the same binding; this check answers the
        caller with a readable error before any row is written. The sleeve's
        state is not checked here: a proposal in a non-live sleeve is still
        created and goes to the human card at dispatch.
        """
        from app.services.strategy_sleeves.store import get_sleeve

        sleeve = await get_sleeve(self._session, sleeve_id)
        if sleeve is None:
            raise OrderProposalError(f"sleeve {sleeve_id} does not exist")
        if sleeve.account_mode != account_mode or sleeve.market != market:
            raise OrderProposalError(
                f"sleeve {sleeve_id} is {sleeve.account_mode}/{sleeve.market}, "
                f"not {account_mode}/{market}"
            )

    async def _claim_exit_handoff_card(
        self,
        *,
        exit_handoff_id: int | None,
        sleeve_id: int | None,
        proposal_id: uuid.UUID,
        symbol: str,
        side: str,
        action: str | None,
        is_revision: bool,
        rungs: list[RungInput],
        now: datetime | None,
    ) -> None:
        """hk 5441: bind a card to a go-path sleeve through its exit handoff.

        A proposal that names no go-path sleeve and no handoff is untouched:
        this returns before any read beyond the sleeve row it already has.
        Otherwise the handoff is claimed (``ready_for_card`` to
        ``card_claimed``) under the sleeve lock, with the configured account
        checked against the mandate's. Any refusal raises before a row is
        written. The DB triggers enforce the same rules for any writer.
        """
        if sleeve_id is None:
            if exit_handoff_id is not None:
                raise OrderProposalError("exit_handoff_id needs a sleeve_id")
            return
        from app.services.strategy_sleeves.store import get_sleeve

        sleeve = await get_sleeve(self._session, sleeve_id)
        on_go_path = getattr(sleeve, "execution_path", "card") == "go"
        if not on_go_path:
            if exit_handoff_id is not None:
                raise OrderProposalError("exit_handoff_id needs a go-path sleeve")
            return
        if exit_handoff_id is None:
            raise OrderProposalError(
                "a go-path sleeve takes only the card of its exit handoff"
            )
        if is_revision or (action or "place") != "place":
            raise OrderProposalError(
                "an exit handoff card is a new place proposal, never a revision"
            )
        from app.services.strategy_sleeves.account_binding import (
            configured_upbit_account_ref,
        )
        from app.services.strategy_sleeves.exit_handoffs import (
            ExitHandoffError,
            claim_exit_handoff,
        )

        try:
            await claim_exit_handoff(
                self._session,
                handoff_id=exit_handoff_id,
                proposal_id=proposal_id,
                sleeve_id=sleeve_id,
                symbol=symbol,
                side=side,
                rung_quantities=[Decimal(str(r.quantity)) for r in rungs],
                configured_account_ref=configured_upbit_account_ref(),
                now=now or datetime.now(UTC),
            )
        except ExitHandoffError as exc:
            raise OrderProposalError(exc.code) from exc

    async def _validate_exit_binding(
        self,
        *,
        symbol: str,
        market: str,
        account_mode: str,
        broker_account_id: str | None,
        side: str,
        order_type: str,
        rungs: list[RungInput],
        exit_intent: str | None,
        exit_reason: str | None,
        retrospective_id: int | None,
        approval_issue_id: str | None,
        source_asof: dict[str, Any],
        now: datetime,
    ) -> None:
        supporting = (exit_reason, retrospective_id, approval_issue_id)
        if exit_intent is None:
            if any(value is not None for value in supporting):
                raise OrderProposalError("exit binding fields require exit_intent")
            return
        if exit_intent == CASH_FUNDING_EXIT_INTENT:
            # §S177 deliberately does not make loss-cut's retrospective,
            # reason, or approval-issue evidence mandatory.  Its own
            # load-bearing evidence lives in source_asof.cash_funding and is
            # validated below before a proposal row exists.
            await self._validate_cash_funding_binding(
                symbol=symbol,
                market=market,
                account_mode=account_mode,
                broker_account_id=broker_account_id,
                side=side,
                order_type=order_type,
                rungs=rungs,
                source_asof=source_asof,
                now=now,
            )
            return
        if exit_intent != "loss_cut":
            # ROB-929 code review: every submit path (order_execution.py,
            # orders_kis_variants.py, orders_toss_variants.py) still rejects
            # anything but exit_intent="loss_cut" -- accepting "defensive_trim"
            # here would create a proposal that TTL-floors and lists correctly
            # but dies in revalidation the moment it's approved (a zombie
            # lane). Execution-side support for defensive_trim is a separate,
            # not-yet-scoped issue; fail closed here until that lands.
            raise OrderProposalError(
                "unknown exit_intent (only 'loss_cut' is currently supported "
                "end-to-end; defensive_trim execution support is a separate "
                "issue)"
            )

        errors: list[str] = []
        if exit_reason not in _LOSS_CUT_EXIT_REASONS:
            errors.append(
                "loss_cut requires exit_reason in ['stop_loss', 'thesis_change']"
            )
        if retrospective_id is None:
            errors.append("loss_cut requires retrospective_id")
        if not isinstance(approval_issue_id, str) or not approval_issue_id.strip():
            errors.append("loss_cut requires approval_issue_id")
        if (account_mode, market) not in {
            ("kis_live", "equity_kr"),
            ("kis_live", "equity_us"),
            ("toss_live", "equity_kr"),
            ("toss_live", "equity_us"),
            ("upbit", "crypto"),
        }:
            errors.append("loss_cut requires a supported live account and market")
        if side != "sell":
            errors.append("loss_cut requires side='sell'")
        if order_type != "limit":
            errors.append("loss_cut requires order_type='limit'")

        retro = None
        if retrospective_id is not None:
            retro = await get_retrospective_by_id(self._session, retrospective_id)
            if retro is None:
                errors.append(f"retrospective_id {retrospective_id} not found")
            else:
                if (retro.symbol or "").strip().upper() != symbol.strip().upper():
                    errors.append(
                        f"retrospective_id {retrospective_id} symbol mismatch"
                    )
                if retro.trigger_type not in _LOSS_CUT_TRIGGER_TYPES:
                    errors.append("retrospective trigger_type is not loss-cut eligible")
                created = retro.created_at
                if created is not None:
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=UTC)
                    if (
                        now.astimezone(UTC) - created.astimezone(UTC)
                        > _LOSS_CUT_MAX_AGE
                    ):
                        errors.append(
                            f"retrospective_id {retrospective_id} is stale (> 72h old)"
                        )
        if errors:
            raise OrderProposalError("loss_cut proposal invalid: " + "; ".join(errors))

    async def _validate_cash_funding_binding(
        self,
        *,
        symbol: str,
        market: str,
        account_mode: str,
        broker_account_id: str | None,
        side: str,
        order_type: str,
        rungs: list[RungInput],
        source_asof: dict[str, Any],
        now: datetime,
    ) -> None:
        """Validate §S177 evidence before persisting a cash-funding proposal.

        This is intentionally separate from the existing funding-candidate
        advisory: the latter is fail-open prose, while this branch has to prove
        an actual, same-account shortage before it can create an exemption
        candidate.  The current-price input available at proposal creation is
        the requested limit price; execution and auto-approval repeat the
        classifier against their fresh quote before any broker mutation.
        """
        if side != "sell":
            raise OrderProposalError("cash_funding_side_not_sell")
        if order_type != "limit":
            raise OrderProposalError("cash_funding_order_type_not_limit")
        if (account_mode, market) not in {
            ("kis_live", "equity_kr"),
            ("kis_live", "equity_us"),
            ("toss_live", "equity_kr"),
            ("toss_live", "equity_us"),
        }:
            raise OrderProposalError(
                "cash_funding requires a supported live account and market"
            )

        scope = parking_scope(
            symbol=symbol,
            account_mode=account_mode,
            market=market,
        )
        raw_cash_funding = source_asof.get("cash_funding")
        raw_target = (
            raw_cash_funding.get("funding_target")
            if isinstance(raw_cash_funding, Mapping)
            else None
        )
        funding_target: FundingTarget | None = parse_funding_target(raw_target)
        measured_shortfall: Decimal | None = None

        # A target and scope are the only prerequisites to know which native
        # currency must be measured.  Any reader or shape failure deliberately
        # becomes None, which the one pure classifier names
        # ``shortfall_unmeasured`` below instead of becoming an advisory escape.
        if scope is not None and funding_target is not None:
            try:
                advisory = await build_create_advisory(
                    self._session,
                    account_mode=account_mode,
                    broker_account_id=broker_account_id,
                    currency=scope.currency,
                    now=now,
                )
            except Exception:  # noqa: BLE001 - cash-funding is fail-closed
                advisory = None
            if (
                isinstance(advisory, Mapping)
                and advisory.get("status") == "insufficient"
                and type(advisory.get("shortfall")) is str
            ):
                try:
                    measured_shortfall = Decimal(advisory["shortfall"])
                except (InvalidOperation, ValueError):
                    measured_shortfall = None

        for rung in rungs:
            verdict = resolve_cash_funding_exemption(
                exit_intent=CASH_FUNDING_EXIT_INTENT,
                symbol=symbol,
                account_mode=account_mode,
                market=market,
                side=rung.side if rung.side != side else side,
                order_type=order_type,
                funding_target=funding_target,
                quantity=rung.quantity,
                current_price=rung.limit_price,
                measured_shortfall=measured_shortfall,
            )
            if not verdict.exempt:
                raise OrderProposalError(f"cash_funding_{verdict.reason}")

        # Persist only JSON-safe evidence that has already cleared the strict
        # classifier.  Revalidation reads this durable target plus this
        # create-time measured shortfall; auto-approval injects a fresh
        # dispatch-time shortfall instead.
        assert scope is not None
        assert funding_target is not None
        assert measured_shortfall is not None
        envelope = (
            dict(raw_cash_funding) if isinstance(raw_cash_funding, Mapping) else {}
        )
        envelope["funding_target"] = {
            "market": funding_target.market,
            "required": str(funding_target.required),
            "plan_ref": funding_target.plan_ref,
        }
        envelope["measured_shortfall"] = str(measured_shortfall)
        envelope["currency"] = scope.currency
        source_asof["cash_funding"] = envelope

    async def get_proposal(
        self, proposal_id: uuid.UUID
    ) -> tuple[OrderProposal, list[OrderProposalRung]]:
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        rungs = await self._repo.list_rungs(group.id)
        return group, rungs

    async def list_web_approval_card_rows(
        self, *, proposal_id: uuid.UUID | None = None, limit: int = 100
    ) -> list[tuple[OrderProposal, OrderProposalRung | None]]:
        """Return the hub projection source in one repository query."""
        return await self._repo.list_web_approval_card_rows(
            proposal_id=proposal_id, limit=limit
        )

    async def link_funding_advisory_provenance(
        self,
        *,
        proposal_id: uuid.UUID,
        source_funding_advisory_id: uuid.UUID,
        now: datetime,
    ) -> None:
        """Persist provenance without changing classification or order inputs.

        This link is deliberately absent from group ``source_asof`` and the
        proposal payload hash. Dispatch classification, sizing, eligibility,
        loss guards, and revalidation therefore receive the same proposal as
        they would without funding advisory provenance.
        """

        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        if not await self._repo.funding_advisory_exists(source_funding_advisory_id):
            raise OrderProposalError("source funding advisory not found")
        existing = await self._repo.get_funding_advisory_link(proposal_id)
        if existing is not None:
            if existing.advisory_id != source_funding_advisory_id:
                raise OrderProposalError(
                    "proposal already has different funding advisory provenance"
                )
            return
        await self._repo.insert_funding_advisory_link(
            advisory_id=source_funding_advisory_id,
            proposal_id=proposal_id,
            linked_at=now,
        )

    async def resolve_proposal_id_prefix(
        self, proposal_prefix: str
    ) -> uuid.UUID | None:
        if len(proposal_prefix) != 8 or any(
            char not in "0123456789abcdefABCDEF" for char in proposal_prefix
        ):
            return None
        matches = await self._repo.list_groups_by_proposal_prefix(proposal_prefix)
        if len(matches) != 1:
            return None
        return matches[0].proposal_id

    async def list_recent(
        self,
        *,
        limit: int = 50,
        symbol: str | None = None,
        lifecycle_state: str | None = None,
    ) -> list[tuple[OrderProposal, list[OrderProposalRung]]]:
        groups = await self._repo.list_recent_groups(
            limit=limit, symbol=symbol, lifecycle_state=lifecycle_state
        )
        return [(g, await self._repo.list_rungs(g.id)) for g in groups]

    async def list_evidence_accepting_rungs(
        self,
    ) -> list[tuple[OrderProposal, OrderProposalRung]]:
        """Every rung still believed to be live at a broker (ROB-1284).

        Read-only and deliberately unbounded -- see the repository method for
        why a limit or window here would reintroduce the undercount this exists
        to remove.
        """
        return await self._repo.list_evidence_accepting_rungs()

    async def list_active_side_groups(
        self, *, market: str, side: str, symbol: str | None = None
    ) -> list[tuple[OrderProposal, list[OrderProposalRung]]]:
        """#1112 — every non-terminal group of one market/side, with rungs.

        Read-only and unbounded: the 7-D blocking count must see every row.
        """
        groups = await self._repo.list_active_side_groups(
            market=market, side=side, symbol=symbol
        )
        return [(g, await self._repo.list_rungs(g.id)) for g in groups]

    async def find_fill_intent_rows(
        self,
        *,
        broker_order_id: str,
        account_mode: str | None,
    ) -> tuple[OrderProposal, OrderProposalRung, list[OrderProposalRung]] | None:
        """Read-only: the rung that carries this broker order id, with its proposal and ladder.

        Used by the fill-alert intent lookup. Returns ``None`` when no rung
        carries the id; raises ``OrderProposalNotFound`` when the rung's
        proposal row is missing.
        """
        found = await self._repo.find_rung_by_evidence(
            correlation_id=None,
            broker_order_id=broker_order_id,
            account_mode=account_mode,
        )
        if found is None:
            return None
        proposal_id, rung = found
        proposal = await self._repo.get_group_by_proposal_id(proposal_id)
        if proposal is None:
            raise OrderProposalNotFound(str(proposal_id))
        rungs = await self._repo.list_rungs(proposal.id)
        return proposal, rung, rungs

    async def list_rungs_by_void_reasons(
        self,
        *,
        market: str,
        side: str,
        void_reasons: frozenset[str],
        since: datetime,
        symbol: str | None = None,
    ) -> list[tuple[OrderProposal, OrderProposalRung]]:
        """#1112 — rungs recently closed by the night sweep or by inference."""
        self._require_timezone_aware(since)
        return await self._repo.list_rungs_by_void_reasons(
            market=market,
            side=side,
            void_reasons=void_reasons,
            since=since,
            symbol=symbol,
        )

    async def expire_resting_rung_by_inference(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        now: datetime,
        still_eligible: Callable[[OrderProposal, OrderProposalRung], Awaitable[bool]],
    ) -> OrderProposalRung | None:
        """#1112 — close one ``resting`` rung as ``expired[inference]``.

        The group row is locked FIRST and ``still_eligible`` re-derives the
        verdict from fresh facts under that lock, so a fill booked between the
        caller's plan and this write cannot be overwritten. Returns ``None``
        (and writes nothing) unless the rung is still ``resting`` and the
        re-check passes. The marker is fixed here, not caller-supplied, so a
        broker-confirmed expiry can never be stamped as an inference and vice
        versa. No broker is contacted.
        """
        self._require_timezone_aware(now)
        group, rung = await self._get_locked_rung(proposal_id, rung_index)
        if rung.state != "resting":
            return None
        if not await still_eligible(group, rung):
            return None
        return await self._transition_locked_rung(
            group,
            rung,
            new_state="expired",
            void_reason=EXPIRED_INFERENCE_VOID_REASON,
            updated_at=now,
        )

    async def transition_rung(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        new_state: str,
        **audit_fields: Any,
    ) -> OrderProposalRung:
        group, rung = await self._get_locked_rung(proposal_id, rung_index)
        return await self._transition_locked_rung(
            group, rung, new_state=new_state, **audit_fields
        )

    async def _get_locked_rung(
        self, proposal_id: uuid.UUID, rung_index: int
    ) -> tuple[OrderProposal, OrderProposalRung]:
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        rungs = await self._repo.list_rungs(group.id)
        rung = next((r for r in rungs if r.rung_index == rung_index), None)
        if rung is None:
            raise OrderProposalNotFound(f"{proposal_id}#{rung_index}")
        return group, rung

    async def _transition_locked_rung(
        self,
        group: OrderProposal,
        rung: OrderProposalRung,
        *,
        new_state: str,
        **audit_fields: Any,
    ) -> OrderProposalRung:
        sm.assert_rung_transition(rung.state, new_state)
        if "void_reason" in audit_fields:
            reason = audit_fields["void_reason"]
            audit_fields["void_reason_group"] = (
                classify_rung_void_reason(reason) if reason is not None else None
            )
        rung = await self._repo.update_rung(rung, state=new_state, **audit_fields)
        rungs = await self._repo.list_rungs(group.id)
        await self._repo.update_group(
            group, lifecycle_state=self._recompute_group_state(rungs)
        )
        return rung

    @staticmethod
    def _recompute_group_state(rungs: list[OrderProposalRung]) -> str:
        states = {r.state for r in rungs}
        if states <= {
            "filled",
            "cancelled",
            "expired",
            "rejected",
            "voided",
            "voided_local_stale",
            "superseded",
        }:
            if states == {"expired"}:
                return "expired"
            if states == {"rejected"}:
                return "rejected"
            if states <= {"voided", "voided_local_stale"}:
                return "voided"
            return "terminal"
        if states & {"acked", "resting", "partially_filled", "filled", "submitting"}:
            if states & {
                "pending_approval",
                "revalidating",
                "approved",
                "needs_reconfirm",
            }:
                return "partially_submitted"
            return "submitted"
        if states & {"approved"}:
            return "approved"
        return "proposed"

    async def expire_if_needed(self, proposal_id: uuid.UUID, *, now: datetime) -> bool:
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        if group.valid_until is not None and group.valid_until > now:
            return False

        rungs = await self._repo.list_rungs(group.id)
        invalid_rung = next(
            (rung for rung in rungs if rung.state not in _VOIDABLE_RUNG_STATES), None
        )
        if invalid_rung is not None:
            raise OrderProposalError(
                f"cannot expire proposal with rung {invalid_rung.rung_index} "
                f"in state {invalid_rung.state!r}"
            )

        expired_rungs = []
        for rung in rungs:
            sm.assert_rung_transition(rung.state, "expired")
            expired_rungs.append(
                await self._repo.update_rung(rung, state="expired", updated_at=now)
            )
        await self._repo.update_group(
            group,
            lifecycle_state=self._recompute_group_state(expired_rungs),
            approval_nonce=None,
        )
        return True

    async def expire_rung_if_needed(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        now: datetime,
    ) -> bool:
        """Expire one still-local rung without erasing submitted siblings.

        A ladder can cross ``valid_until`` after an earlier rung already
        reached the broker. Whole-group expiry correctly refuses that mixed
        state; this narrower transition preserves the authoritative broker
        evidence while closing only the remaining mutable rung.
        """
        self._require_timezone_aware(now)
        group, rung = await self._get_locked_rung(proposal_id, rung_index)
        validity_block = valid_until_block(group.valid_until, now=now)
        if validity_block is None or validity_block[0].value != "EXPIRED":
            return False
        if rung.state == "expired":
            return True
        if rung.state not in _VOIDABLE_RUNG_STATES:
            raise OrderProposalError(
                f"cannot expire proposal rung {rung_index} in state {rung.state!r}"
            )
        sm.assert_rung_transition(rung.state, "expired")
        expired = await self._repo.update_rung(
            rung,
            state="expired",
            updated_at=now,
        )
        rungs = await self._repo.list_rungs(group.id)
        materialized = [
            expired if item.rung_index == rung_index else item for item in rungs
        ]
        all_local_terminal = all(
            item.state
            in {
                "expired",
                "rejected",
                "voided",
                "voided_local_stale",
                "superseded",
            }
            for item in materialized
        )
        await self._repo.update_group(
            group,
            lifecycle_state=self._recompute_group_state(materialized),
            **({"approval_nonce": None} if all_local_terminal else {}),
        )
        return True

    async def expire_mutable_rungs_if_needed(
        self,
        proposal_id: uuid.UUID,
        *,
        now: datetime,
    ) -> int:
        """Expire every local rung while preserving any broker-backed rung."""
        self._require_timezone_aware(now)
        group, rungs = await self.get_proposal(proposal_id)
        if valid_until_block(group.valid_until, now=now) is None:
            return 0
        expired = 0
        for rung in rungs:
            if rung.state not in _VOIDABLE_RUNG_STATES:
                continue
            if await self.expire_rung_if_needed(
                proposal_id,
                rung.rung_index,
                now=now,
            ):
                expired += 1
        return expired

    async def void_proposal(
        self,
        proposal_id: uuid.UUID,
        *,
        reason: str,
        now: datetime,
        requester_agent_id: str | None,
        broker_evidence: Callable[..., Any] | None = None,
    ) -> list[OrderProposalRung]:
        """Retire a proposal the requester is authorized to retire (ROB-1238).

        ``requester_agent_id`` is keyword-required (pass ``None`` explicitly for
        an unidentified caller) so no existing call site silently inherits
        owner-level authority. See ``void_authorization`` for the rule; the
        authority chosen there also decides whether rungs converge to
        ``voided`` or to ``expired``.
        """
        self._require_timezone_aware(now)
        reason = reason.strip()
        if not reason:
            raise OrderProposalError("void reason is required")

        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        # Authorize under the same row lock that the mutation below runs in, so
        # the valid_until / loss-guard / ownership evidence cannot change between
        # the decision and the writes it authorizes.
        decision = authorize_void(
            requester_agent_id=requester_agent_id,
            creator_agent_id=extract_creator_agent_id(group.source_asof),
            valid_until=group.valid_until,
            now=now,
            loss_guard_violation=extract_loss_guard_violation(group.source_asof),
        )
        if not decision.allowed:
            raise OrderProposalVoidNotAuthorized(decision)
        rungs = await self._repo.list_rungs(group.id)
        allowed_states = _VOIDABLE_RUNG_STATES | {"unverified"}
        invalid_rung = next(
            (rung for rung in rungs if rung.state not in allowed_states), None
        )
        if invalid_rung is not None:
            raise OrderProposalError(
                f"cannot void proposal with rung {invalid_rung.rung_index} "
                f"in state {invalid_rung.state!r}"
            )

        unverified_rungs = [rung for rung in rungs if rung.state == "unverified"]
        evidence_summary = ""
        if unverified_rungs:
            if broker_evidence is None:
                invalid_rung = unverified_rungs[0]
                raise OrderProposalError(
                    f"cannot void proposal with rung {invalid_rung.rung_index} "
                    "in state 'unverified' without broker absence evidence"
                )
            # The submit path records ``unverified`` only after its broker call
            # has returned or raised. A successful Toss response commits its
            # accepted-only ledger row before that path can transition the
            # proposal. The grace interval covers broker-side visibility after
            # an ambiguous timeout; the proposal row lock then prevents submit
            # state changes while the remote scan and final ledger read run.
            recent_rung = next(
                (
                    rung
                    for rung in unverified_rungs
                    if now - rung.updated_at < _UNVERIFIED_VOID_SETTLEMENT_GRACE
                ),
                None,
            )
            if recent_rung is not None:
                raise OrderProposalError(
                    "cannot void proposal: broker settlement grace has not elapsed "
                    f"for unverified rung {recent_rung.rung_index} "
                    f"(required={int(_UNVERIFIED_VOID_SETTLEMENT_GRACE.total_seconds())}s)"
                )
            try:
                evidence_by_rung = broker_evidence(
                    group=group,
                    rungs=unverified_rungs,
                    now=now,
                )
                if inspect.isawaitable(evidence_by_rung):
                    evidence_by_rung = await evidence_by_rung
            except Exception as exc:
                raise OrderProposalError(
                    f"broker evidence lookup failed; refusing void: {exc}"
                ) from exc

            toss_ledger_rows: list[TossLiveOrderLedger] = []
            if group.account_mode == "toss_live":
                client_order_ids = [
                    str(rung.idempotency_key).strip()
                    for rung in unverified_rungs
                    if rung.idempotency_key
                ]
                broker_order_ids = [
                    str(rung.broker_order_id).strip()
                    for rung in unverified_rungs
                    if rung.broker_order_id
                ]
                predicates = []
                if client_order_ids:
                    predicates.append(
                        TossLiveOrderLedger.client_order_id.in_(client_order_ids)
                    )
                if broker_order_ids:
                    predicates.append(
                        TossLiveOrderLedger.broker_order_id.in_(broker_order_ids)
                    )
                if predicates:
                    toss_ledger_rows = list(
                        (
                            await self._session.execute(
                                select(TossLiveOrderLedger).where(or_(*predicates))
                            )
                        )
                        .scalars()
                        .all()
                    )

            summaries = []
            for rung in unverified_rungs:
                evidence = evidence_by_rung.get(rung.rung_index)
                if evidence is None:
                    raise OrderProposalError(
                        "broker evidence lookup incomplete; refusing void for "
                        f"unverified rung {rung.rung_index}"
                    )
                outcome = str(getattr(evidence, "outcome", "unknown"))
                scope = " ".join(str(getattr(evidence, "lookup_scope", "")).split())
                if outcome == "found":
                    broker_state = getattr(evidence, "broker_state", None)
                    broker_order_id = getattr(evidence, "broker_order_id", None)
                    raise OrderProposalError(
                        f"cannot void proposal: broker order exists for rung "
                        f"{rung.rung_index} (state={broker_state!r}, "
                        f"broker_order_id={broker_order_id!r}, scope={scope!r}); "
                        "run reconcile"
                    )
                if outcome != "absent":
                    evidence_reason = getattr(evidence, "reason", None)
                    raise OrderProposalError(
                        f"cannot void proposal: broker absence is unverified for rung "
                        f"{rung.rung_index} (outcome={outcome!r}, "
                        f"reason={evidence_reason!r}, scope={scope!r})"
                    )
                matching_ledger_rows = [
                    row
                    for row in toss_ledger_rows
                    if (row.broker_order_id is not None or row.status != "rejected")
                    and (
                        (
                            rung.idempotency_key
                            and row.client_order_id == rung.idempotency_key
                        )
                        or (
                            rung.broker_order_id
                            and row.broker_order_id == rung.broker_order_id
                        )
                    )
                ]
                if matching_ledger_rows:
                    ledger_row = matching_ledger_rows[0]
                    raise OrderProposalError(
                        "cannot void proposal: toss_live_order_ledger contains "
                        f"broker evidence for rung {rung.rung_index} "
                        f"(status={ledger_row.status!r}, "
                        f"broker_order_id={ledger_row.broker_order_id!r})"
                    )
                ledger_summary = (
                    " toss_live_order_ledger rows=0"
                    if group.account_mode == "toss_live"
                    else ""
                )
                summaries.append(
                    f"rung={rung.rung_index} outcome=absent "
                    f"scope={scope!r}{ledger_summary}"
                )
            evidence_summary = " | broker_evidence: " + "; ".join(summaries)

        audit_reason = f"{reason} [authority={decision.authority}]{evidence_summary}"

        voided_rungs = []
        for rung in rungs:
            # ``unverified`` keeps ``voided_local_stale`` under every authority:
            # that state records "the server proved the broker holds no order",
            # which the authority does not change.
            target_state = (
                "voided_local_stale"
                if rung.state == "unverified"
                else str(decision.terminal_state)
            )
            sm.assert_rung_transition(rung.state, target_state)
            audit_fields: dict[str, Any] = {
                "state": target_state,
                "updated_at": now,
            }
            if target_state == "voided_local_stale":
                audit_fields["void_reason"] = audit_reason
                audit_fields["void_reason_group"] = classify_rung_void_reason(
                    audit_reason
                )
            voided_rungs.append(await self._repo.update_rung(rung, **audit_fields))
        await self._repo.update_group(
            group,
            lifecycle_state=self._recompute_group_state(voided_rungs),
            void_reason=audit_reason,
            no_resubmit=True,
            approval_nonce=None,
            approval_nonce_used_at=now,
        )
        return voided_rungs

    # -- ROB-1238 lifecycle safety ------------------------------------------
    async def record_loss_guard_verdict(
        self,
        proposal_id: uuid.UUID,
        *,
        rung_index: int,
        error: str | None,
        now: datetime,
    ) -> OrderProposal:
        """Durably record that the server's own revalidation hit the loss guard.

        This is the only writer of the ``loss_guard_verdict`` envelope that
        ``authorize_void`` will accept, which is what makes
        ``server_loss_guard_invalid`` a server-confirmed authority rather than a
        caller assertion. Called from the revalidation guard-blocked branch: a
        proposal like BSX dd7a68d7 (limit below avg x 1.01) becomes retirable
        the moment the server observes the violation, instead of sitting
        ``proposed`` behind a live approval button.
        """
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        source_asof[LOSS_GUARD_VERDICT_KEY] = {
            "violated": True,
            "source": SERVER_LOSS_GUARD_SOURCE,
            "observed_at": now.isoformat(),
            "rung_index": rung_index,
            "error": (str(error) if error is not None else "")[:500],
        }
        return await self._repo.update_group(group, source_asof=source_asof)

    async def assert_dispatch_still_authorized(
        self,
        proposal_id: uuid.UUID,
        *,
        now: datetime,
        expected_nonce: str | None = None,
    ) -> OrderProposal:
        """Re-read under the row lock and refuse a no-longer-dispatchable send.

        ``revalidate_and_submit`` loads the group once and then walks its rungs
        through preview, eligibility, buying-power and window gates -- each of
        which awaits I/O. A concurrent ``order_proposal_void`` (its own session,
        its own transaction) can land in that gap, so the in-memory group the
        submit path is about to act on may already be retired. This re-reads the
        row ``FOR UPDATE`` immediately before the broker mutation and holds that
        lock through the submit, which is what makes the recheck atomic with
        respect to the send rather than merely recent.

        Failing here also clears the approval nonce, so the stale Telegram card
        cannot be tapped into a second attempt.
        """
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        reason = proposal_approval_block_reason(group)
        if reason is None and group.no_resubmit:
            reason = "proposal_no_resubmit"
        if reason is None:
            # Reuse the shared validity contract rather than a second expiry
            # rule, so this gate can never disagree with the approval window
            # about what "expired" means. The value it reads is the freshly
            # locked row, which is the part the window gate could not see.
            validity_block = valid_until_block(group.valid_until, now=now)
            if validity_block is not None:
                reason = f"proposal_{validity_block[1]}"
        if reason is None and extract_loss_guard_violation(group.source_asof):
            reason = "proposal_loss_guard_invalid"
        if reason is None and expected_nonce is not None:
            if group.approval_nonce != expected_nonce:
                reason = "approval_nonce_superseded"
        if reason is not None:
            # Burn the approval surface before surfacing the refusal so the
            # same token cannot be replayed into another dispatch attempt.
            await self._repo.update_group(
                group,
                approval_nonce=None,
                approval_nonce_used_at=now,
            )
            raise OrderProposalDispatchNoLongerAuthorized(reason)
        return group

    # -- PR-2 helpers -------------------------------------------------------
    async def set_approval_nonce(
        self,
        proposal_id: uuid.UUID,
        nonce: str,
        *,
        require_redispatchable: bool = False,
    ) -> None:
        """Stage a nonce while fail-closing any previously published card.

        Production dispatch calls this immediately before
        ``start_approval_dispatch`` in the same transaction. Keeping the
        intermediate state non-approvable also makes direct/legacy callers
        unable to pair a fresh nonce with an older published binding.
        """
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        block_reason = proposal_approval_block_reason(group)
        if block_reason is not None:
            raise OrderProposalError(block_reason)
        if require_redispatchable:
            if group.approval_dispatch_state == ApprovalDispatchState.PENDING.value:
                raise OrderProposalError("approval_dispatch_already_pending")
            if (
                group.approval_dispatch_state
                == ApprovalDispatchState.SENT_CURRENT.value
                and group.approval_nonce_used_at is None
            ):
                raise OrderProposalError("approval_dispatch_already_current")
        await self._repo.update_group(
            group,
            approval_nonce=nonce,
            approval_nonce_used_at=None,
            approval_dispatch_state=ApprovalDispatchState.FAILED.value,
            approval_dispatch_published_at=None,
            approval_dispatch_failure_code="approval_dispatch_snapshot_missing",
        )

    async def record_approval_dispatch_alert(
        self,
        proposal_id: uuid.UUID,
        *,
        state: str,
        alert_failure_code: str | None,
        dispatch_failure_code: str,
        now: datetime,
    ) -> OrderProposal:
        """Persist the latest Discord ops-alert result without hiding root failure."""
        self._require_timezone_aware(now)
        if state not in {"sent", "failed"}:
            raise ValueError("approval dispatch alert state must be sent or failed")
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        source_asof["approval_dispatch_alert"] = {
            "state": state,
            "channel": "discord",
            "attempted_at": now.isoformat(),
            "failure_code": alert_failure_code,
            "dispatch_failure_code": dispatch_failure_code,
            "dispatch_attempt_id": (
                str(group.approval_dispatch_attempt_id)
                if group.approval_dispatch_attempt_id is not None
                else None
            ),
        }
        return await self._repo.update_group(group, source_asof=source_asof)

    async def clear_approval_nonce(
        self,
        proposal_id: uuid.UUID,
        *,
        expected_nonce: str | None = None,
    ) -> OrderProposal:
        """Remove an unpublished approval surface under the proposal lock."""
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        if expected_nonce is not None and group.approval_nonce != expected_nonce:
            raise OrderProposalError("nonce_mismatch")
        return await self._repo.update_group(
            group,
            approval_nonce=None,
            approval_nonce_used_at=None,
        )

    async def restore_approval_after_window_block(
        self,
        proposal_id: uuid.UUID,
        *,
        nonce: str,
        expired: bool,
    ) -> OrderProposal:
        """Undo click bookkeeping when a proven pre-send gate blocks.

        This is legal only when the transport hook established that no broker
        mutation crossed the wire. Rung state restoration is handled
        separately at the exact blocked rung.
        """
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        if group.approval_nonce not in {None, nonce}:
            raise OrderProposalError("nonce_mismatch")
        source_asof = dict(group.source_asof or {})
        envelope = source_asof.get(_LOSS_CUT_CONFIRMATION_KEY)
        if isinstance(envelope, dict) and envelope.get("nonce") == nonce:
            source_asof[_LOSS_CUT_CONFIRMATION_KEY] = {
                **envelope,
                "second_click": None,
            }
        return await self._repo.update_group(
            group,
            source_asof=source_asof or None,
            approval_nonce=None if expired else nonce,
            approval_nonce_used_at=None,
            approved_by_telegram_user_id=None,
            approved_at=None,
            commit_lease_until=None,
        )

    async def restore_rung_after_pre_send_block(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        now: datetime,
        expired: bool,
    ) -> OrderProposalRung:
        """Restore a rung after a hook aborted before any HTTP mutation."""
        self._require_timezone_aware(now)
        group, rung = await self._get_locked_rung(proposal_id, rung_index)
        if rung.state in {"revalidating", "approved", "submitting"}:
            rung = await self._transition_locked_rung(
                group,
                rung,
                new_state="pending_approval",
                updated_at=now,
            )
        if expired:
            await self.expire_rung_if_needed(proposal_id, rung_index, now=now)
            _group, rung = await self._get_locked_rung(proposal_id, rung_index)
        return rung

    async def consume_approval_nonce(
        self, proposal_id: uuid.UUID, nonce: str, *, now: datetime
    ) -> OrderProposal:
        """Compatibility wrapper; every consume still crosses the common gate."""
        group = await self._repo.get_group_by_proposal_id(
            proposal_id,
            for_update=True,
        )
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        block_reason = _proposal_callback_block_reason(group, nonce=nonce)
        if block_reason is not None:
            raise OrderProposalError(block_reason)
        validity_block = valid_until_block(group.valid_until, now=now)
        if validity_block is not None:
            code, detail = validity_block
            raise OrderProposalError(f"approval_window:{code.value}:{detail}")
        callback = self._current_callback_envelope(group, action="op", nonce=nonce)
        return await self.consume_published_proposal_callback(
            proposal_id, callback=callback, now=now
        )

    async def consume_auto_veto_nonce(
        self, proposal_id: uuid.UUID, nonce: str, *, now: datetime
    ) -> OrderProposal:
        """Compatibility wrapper for the same authoritative callback gate."""
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        block_reason = _proposal_callback_block_reason(group, nonce=nonce)
        if block_reason is not None:
            raise OrderProposalError(block_reason)
        callback = self._current_callback_envelope(group, action="vc", nonce=nonce)
        return await self.consume_published_proposal_callback(
            proposal_id, callback=callback, now=now
        )

    @staticmethod
    def _current_callback_envelope(
        group: OrderProposal, *, action: str, nonce: str
    ) -> CallbackEnvelope:
        attempt_id = group.approval_dispatch_attempt_id
        revision = group.approval_dispatch_membership_revision
        digest = group.approval_dispatch_membership_digest
        if attempt_id is None or revision is None or digest is None:
            raise OrderProposalError("approval_dispatch_snapshot_missing")
        return CallbackEnvelope(
            action=action,
            subject_short=str(group.proposal_id)[:8],
            attempt_id=attempt_id,
            membership_revision=revision,
            membership_digest=digest,
            nonce=nonce,
        )

    @staticmethod
    def _assert_published_proposal_binding(
        group: OrderProposal, *, callback: CallbackEnvelope
    ) -> ApprovalCardKind:
        """Validate one proposal callback without consuming its nonce.

        Both the read-only preflight and the row-locked consuming gate call this
        exact function.  The second call is intentional: any owner/nonce/
        membership change while external preview work is in flight fails
        closed before a nonce or proposal mutation is written.
        """
        block_reason = _proposal_callback_block_reason(group, nonce=callback.nonce)
        if block_reason is not None:
            raise OrderProposalError(block_reason)
        try:
            state = ApprovalDispatchState(str(group.approval_dispatch_state))
        except ValueError as exc:
            raise OrderProposalError("approval_dispatch_state_invalid") from exc
        try:
            card_kind = (
                ApprovalCardKind(str(group.approval_dispatch_card_kind))
                if group.approval_dispatch_card_kind is not None
                else None
            )
        except ValueError as exc:
            raise OrderProposalError("approval_dispatch_card_kind_invalid") from exc
        try:
            assert_callback_gate(
                snapshot=CallbackGateSnapshot(
                    subject_short=str(group.proposal_id)[:8],
                    state=state,
                    attempt_id=group.approval_dispatch_attempt_id,
                    card_kind=card_kind,
                    membership_revision=(group.approval_dispatch_membership_revision),
                    membership_digest=group.approval_dispatch_membership_digest,
                    nonce=group.approval_nonce,
                    nonce_used=group.approval_nonce_used_at is not None,
                ),
                callback=callback,
            )
        except ValueError as exc:
            raise OrderProposalError(str(exc)) from exc
        if card_kind is None:  # Kept explicit for the narrowed return type.
            raise OrderProposalError("approval_dispatch_card_kind_invalid")

        auto_approved = isinstance(
            ((group.source_asof or {}).get("auto_approved")), dict
        )
        if card_kind is ApprovalCardKind.AUTO_VETO:
            if not auto_approved:
                raise OrderProposalError("auto_veto_not_available")
        elif auto_approved:
            raise OrderProposalError("auto_veto_nonce_requires_vc")
        return card_kind

    async def preflight_published_proposal_callback(
        self,
        proposal_id: uuid.UUID,
        *,
        callback: CallbackEnvelope,
    ) -> OrderProposal:
        """Read-only binding gate that must precede callback-side external I/O."""
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        self._assert_published_proposal_binding(group, callback=callback)
        return group

    async def consume_published_proposal_callback(
        self,
        proposal_id: uuid.UUID,
        *,
        callback: CallbackEnvelope,
        now: datetime,
        telegram_user_id: str | None = None,
        actor_channel: str | None = None,
        actor_subject: str | None = None,
        web_confirmation_token: str | None = None,
    ) -> OrderProposal:
        """The single nonce-consumption gate for every proposal card kind."""
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        self._assert_published_proposal_binding(group, callback=callback)
        validity_block = valid_until_block(group.valid_until, now=now)
        if validity_block is not None:
            code, detail = validity_block
            raise OrderProposalError(f"approval_window:{code.value}:{detail}")

        fields: dict[str, Any] = {"approval_nonce_used_at": now}
        if callback.action == "lc":
            resolved_channel = actor_channel or "telegram"
            resolved_subject = actor_subject or telegram_user_id or ""
            fields["source_asof"] = await self._validated_loss_cut_confirmation_source(
                group,
                nonce=callback.nonce,
                actor_channel=resolved_channel,
                actor_subject=resolved_subject,
                web_confirmation_token=web_confirmation_token,
                now=now,
            )
        return await self._repo.update_group(group, **fields)

    async def issue_loss_cut_confirmation(
        self,
        proposal_id: uuid.UUID,
        *,
        first_nonce: str,
        confirmation_nonce: str,
        telegram_user_id: str | None = None,
        actor_channel: str = "telegram",
        actor_subject: str | None = None,
        web_confirmation_token: str | None = None,
        now: datetime,
        ttl_seconds: int = 90,
    ) -> OrderProposal:
        """Replace a consumed first-step nonce with a bound second-step nonce."""
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        if group.exit_intent != "loss_cut":
            raise OrderProposalError("loss_cut_confirmation_requires_loss_cut")
        if group.approval_nonce != first_nonce or group.approval_nonce_used_at is None:
            raise OrderProposalError("loss_cut_first_nonce_not_consumed")
        resolved_subject = actor_subject or telegram_user_id or ""
        if actor_channel not in {"telegram", "web"} or not resolved_subject:
            raise OrderProposalError("loss_cut_confirmation_actor_invalid")
        rungs = await self._repo.list_rungs(group.id)
        binding = [
            {
                "rung_index": rung.rung_index,
                "approval_revision": rung.approval_revision or 0,
            }
            for rung in sorted(rungs, key=lambda item: item.rung_index)
            if rung.state in _LOSS_CUT_CONFIRMABLE_RUNG_STATES
        ]
        if not binding:
            raise OrderProposalError("loss_cut_confirmation_has_no_eligible_rungs")
        envelope = {
            "proposal_id": str(proposal_id),
            "rungs": binding,
            "nonce": confirmation_nonce,
            "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
            "first_click": {
                "actor_channel": actor_channel,
                "actor_subject": resolved_subject,
                "telegram_user_id": (
                    resolved_subject if actor_channel == "telegram" else None
                ),
                "clicked_at": now.isoformat(),
                "nonce": first_nonce,
            },
            "second_click": None,
            **(
                {
                    "web_confirmation_token_digest": _approval_secret_digest(
                        web_confirmation_token
                    )
                }
                if actor_channel == "web" and web_confirmation_token
                else {}
            ),
        }
        source_asof = {
            **(group.source_asof or {}),
            _LOSS_CUT_CONFIRMATION_KEY: envelope,
        }
        return await self._repo.update_group(
            group,
            source_asof=source_asof,
            approval_nonce=confirmation_nonce,
            approval_nonce_used_at=None,
        )

    async def consume_loss_cut_confirmation(
        self,
        proposal_id: uuid.UUID,
        nonce: str,
        *,
        telegram_user_id: str | None = None,
        actor_channel: str = "telegram",
        actor_subject: str | None = None,
        web_confirmation_token: str | None = None,
        now: datetime,
    ) -> OrderProposal:
        """Compatibility wrapper for the common published-callback gate."""
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        block_reason = _proposal_callback_block_reason(group, nonce=nonce)
        if block_reason is not None:
            raise OrderProposalError(block_reason)
        callback = self._current_callback_envelope(group, action="lc", nonce=nonce)
        return await self.consume_published_proposal_callback(
            proposal_id,
            callback=callback,
            telegram_user_id=telegram_user_id,
            actor_channel=actor_channel,
            actor_subject=actor_subject,
            web_confirmation_token=web_confirmation_token,
            now=now,
        )

    async def _validated_loss_cut_confirmation_source(
        self,
        group: OrderProposal,
        *,
        nonce: str,
        actor_channel: str,
        actor_subject: str,
        web_confirmation_token: str | None,
        now: datetime,
    ) -> dict[str, Any]:
        envelope = (group.source_asof or {}).get(_LOSS_CUT_CONFIRMATION_KEY)
        if not isinstance(envelope, dict):
            raise OrderProposalError("loss_cut_confirmation_missing")
        try:
            expires_at = datetime.fromisoformat(str(envelope["expires_at"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise OrderProposalError("loss_cut_confirmation_invalid") from exc
        self._require_timezone_aware(expires_at)
        if now >= expires_at:
            raise OrderProposalError("loss_cut_confirmation_expired")
        first_click = envelope.get("first_click")
        if not isinstance(first_click, dict):
            raise OrderProposalError("loss_cut_confirmation_invalid")
        first_channel = str(first_click.get("actor_channel") or "telegram")
        first_subject = str(
            first_click.get("actor_subject")
            or first_click.get("telegram_user_id")
            or ""
        )
        if first_channel != actor_channel or first_subject != actor_subject:
            raise OrderProposalError("loss_cut_confirmation_principal_mismatch")
        if actor_channel == "web":
            expected_token_digest = envelope.get("web_confirmation_token_digest")
            # The browser confirmation capability is mandatory for a web
            # ceremony.  A partially persisted envelope is not evidence that
            # the token check may be skipped: reject absent and malformed
            # digests before comparing, then reject a missing/wrong token.
            if (
                not isinstance(expected_token_digest, str)
                or len(expected_token_digest) != 64
                or any(char not in "0123456789abcdef" for char in expected_token_digest)
                or not web_confirmation_token
                or not secrets.compare_digest(
                    expected_token_digest,
                    _approval_secret_digest(web_confirmation_token),
                )
            ):
                raise OrderProposalError("loss_cut_confirmation_token_invalid")
        rungs = await self._repo.list_rungs(group.id)
        current_binding = [
            {
                "rung_index": rung.rung_index,
                "approval_revision": rung.approval_revision or 0,
            }
            for rung in sorted(rungs, key=lambda item: item.rung_index)
            if rung.state in _LOSS_CUT_CONFIRMABLE_RUNG_STATES
        ]
        if (
            envelope.get("proposal_id") != str(group.proposal_id)
            or envelope.get("nonce") != nonce
            or envelope.get("rungs") != current_binding
        ):
            raise OrderProposalError("loss_cut_confirmation_binding_mismatch")
        updated_envelope = {
            **envelope,
            "second_click": {
                "actor_channel": actor_channel,
                "actor_subject": actor_subject,
                "telegram_user_id": (
                    actor_subject if actor_channel == "telegram" else None
                ),
                "clicked_at": now.isoformat(),
                "nonce": nonce,
            },
        }
        source_asof = {
            **(group.source_asof or {}),
            _LOSS_CUT_CONFIRMATION_KEY: updated_envelope,
        }
        return source_asof

    async def record_approval(
        self,
        proposal_id: uuid.UUID,
        *,
        telegram_user_id: str,
        now: datetime,
    ) -> OrderProposal:
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        return await self._repo.update_group(
            group,
            approved_by_telegram_user_id=telegram_user_id,
            approved_by_channel="telegram",
            approved_by_subject=telegram_user_id,
            approved_at=now,
        )

    async def record_channel_approval(
        self,
        proposal_id: uuid.UUID,
        *,
        channel: str,
        actor_subject: str,
        now: datetime,
    ) -> OrderProposal:
        """Record approval validation without transitioning or submitting rungs."""
        self._require_timezone_aware(now)
        if channel not in {"telegram", "web"} or not actor_subject:
            raise OrderProposalError("approval_actor_invalid")
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        fields: dict[str, Any] = {
            "approved_by_channel": channel,
            "approved_by_subject": actor_subject,
            "approved_at": now,
        }
        if channel == "telegram":
            fields["approved_by_telegram_user_id"] = actor_subject
        else:
            fields["approved_by_telegram_user_id"] = None
        return await self._repo.update_group(group, **fields)

    async def record_approval_dispatch(
        self,
        proposal_id: uuid.UUID,
        *,
        message_id: int,
        chat_id: str,
        now: datetime,
        approval_window_policy_stamp: str | None = None,
    ) -> OrderProposal:
        """Record legacy message location without creating an approvable card.

        ``message_id``/``chat_id``/``sent_at`` stay in ``source_asof`` so later
        Telegram edits can find them. A caller without an attempt-bound,
        immutable snapshot cannot manufacture ``SENT_CURRENT`` through this
        compatibility helper.
        """
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        existing = group.source_asof or {}
        merged = {
            **existing,
            "approval_message_id": message_id,
            "approval_chat_id": chat_id,
            "approval_sent_at": now.isoformat(),
            **(
                {"approval_window_policy_stamp": approval_window_policy_stamp}
                if approval_window_policy_stamp is not None
                else {}
            ),
        }
        return await self._repo.update_group(
            group,
            source_asof=merged,
            approval_dispatch_state=ApprovalDispatchState.FAILED.value,
            approval_dispatch_attempted_at=(
                group.approval_dispatch_attempted_at or now
            ),
            approval_dispatch_published_at=None,
            approval_dispatch_failure_code="approval_dispatch_snapshot_missing",
            approval_nonce=None,
            approval_nonce_used_at=None,
        )

    async def start_approval_dispatch(
        self,
        proposal_id: uuid.UUID,
        *,
        attempt_id: uuid.UUID,
        binding: DispatchBinding,
        now: datetime,
        payload_chars: int,
        context_message_count: int,
        channel: str = "telegram",
        scope_hash: str | None = None,
        evidence_hash: str | None = None,
        publication_ref_digest: str | None = None,
    ) -> OrderProposalApprovalDispatchAttempt:
        """Commit a pending attempt before channel publication begins."""
        self._require_timezone_aware(now)
        if payload_chars < 0:
            raise ValueError("payload_chars must be non-negative")
        if context_message_count < 0:
            raise ValueError("context_message_count must be non-negative")
        if channel not in {"telegram", "web"}:
            raise ValueError("approval dispatch channel must be telegram or web")
        if binding.attempt_id != attempt_id:
            raise ValueError("dispatch binding attempt_id mismatch")
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        expected_revision = (group.approval_dispatch_membership_revision or 0) + 1
        if binding.membership_revision != expected_revision:
            raise OrderProposalError("approval_membership_revision_not_next")
        if binding.card_kind is ApprovalCardKind.BATCH:
            raise OrderProposalError("proposal_dispatch_card_kind_invalid")
        expected_digest = build_membership_digest(
            card_kind=binding.card_kind,
            membership_revision=binding.membership_revision,
            members=[
                {
                    "proposal_id": str(group.proposal_id),
                    "approval_nonce": group.approval_nonce,
                }
            ],
        )
        if binding.membership_digest != expected_digest:
            raise OrderProposalError("approval_membership_digest_invalid")

        previous_attempt_id = group.approval_dispatch_attempt_id
        if previous_attempt_id is not None and previous_attempt_id != attempt_id:
            previous = await self._repo.get_approval_dispatch_attempt(
                previous_attempt_id, for_update=True
            )
            if (
                previous is not None
                and previous.state == ApprovalDispatchState.SENT_CURRENT.value
            ):
                await self._repo.update_approval_dispatch_attempt(
                    previous,
                    state=ApprovalDispatchState.SENT_SUPERSEDED.value,
                    failure_code="approval_dispatch_superseded",
                )
        attempt = await self._repo.insert_approval_dispatch_attempt(
            attempt_id=attempt_id,
            proposal_pk=group.id,
            state=ApprovalDispatchState.PENDING.value,
            attempted_at=now,
            payload_chars=payload_chars,
            context_message_count=context_message_count,
            card_kind=binding.card_kind.value,
            channel=channel,
            scope_hash=scope_hash,
            evidence_hash=evidence_hash,
            publication_ref_digest=publication_ref_digest,
            membership_revision=binding.membership_revision,
            membership_digest=binding.membership_digest,
        )
        await self._repo.update_group(
            group,
            approval_dispatch_state=ApprovalDispatchState.PENDING.value,
            approval_dispatch_attempt_id=attempt_id,
            approval_dispatch_attempted_at=now,
            approval_dispatch_published_at=None,
            approval_dispatch_failure_code=None,
            approval_dispatch_payload_chars=payload_chars,
            approval_dispatch_card_kind=binding.card_kind.value,
            approval_dispatch_channel=channel,
            approval_dispatch_scope_hash=scope_hash,
            approval_dispatch_evidence_hash=evidence_hash,
            approval_dispatch_membership_revision=binding.membership_revision,
            approval_dispatch_membership_digest=binding.membership_digest,
        )
        return attempt

    async def finish_approval_dispatch(
        self,
        proposal_id: uuid.UUID,
        *,
        attempt_id: uuid.UUID,
        publication: ApprovalPublication,
        chat_id: str | None,
        now: datetime,
        approval_window_policy_stamp: str | None = None,
        approval_window_day_expiry: DayExpiryExpectation | None = None,
    ) -> TelegramDispatchResult:
        """Resolve physical publication through the current-owner fence.

        #1116: ``approval_window_day_expiry`` is the expected DAY-order death
        of a Toss US pre/post submission (flagged unmeasured). It is stored
        only when present, so every other card writes exactly what it did.
        """
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        attempt = await self._repo.get_approval_dispatch_attempt(
            attempt_id, for_update=True
        )
        if attempt is None or attempt.proposal_pk != group.id:
            raise OrderProposalError("approval_dispatch_attempt_not_found")
        if attempt.channel != "telegram":
            raise OrderProposalError("approval_dispatch_channel_mismatch")
        if attempt.state != ApprovalDispatchState.PENDING.value:
            raise OrderProposalError("approval_dispatch_attempt_already_finished")
        if publication.card_published and (
            publication.message_id is None or chat_id is None
        ):
            raise OrderProposalError(
                "successful dispatch requires message_id and chat_id"
            )

        try:
            attempt_card_kind = ApprovalCardKind(str(attempt.card_kind))
        except ValueError as exc:
            raise OrderProposalError("approval_dispatch_card_kind_invalid") from exc
        expected_digest = build_membership_digest(
            card_kind=attempt_card_kind,
            membership_revision=attempt.membership_revision,
            members=[
                {
                    "proposal_id": str(group.proposal_id),
                    "approval_nonce": group.approval_nonce,
                }
            ],
        )
        is_current_owner = (
            group.approval_dispatch_state == ApprovalDispatchState.PENDING.value
            and group.approval_dispatch_attempt_id == attempt_id
            and group.approval_dispatch_card_kind == attempt.card_kind
            and (
                group.approval_dispatch_channel == attempt.channel
                or (
                    group.approval_dispatch_channel is None
                    and attempt.channel == "telegram"
                )
            )
            and group.approval_dispatch_membership_revision
            == attempt.membership_revision
            and group.approval_dispatch_membership_digest == attempt.membership_digest
            and expected_digest == attempt.membership_digest
        )
        snapshot_missing = publication.card_published and not group.approval_nonce
        if not is_current_owner:
            state = (
                ApprovalDispatchState.SENT_SUPERSEDED
                if publication.card_published
                else ApprovalDispatchState.FAILED_SUPERSEDED
            )
            failure_code = "approval_dispatch_superseded"
        elif snapshot_missing:
            state = ApprovalDispatchState.FAILED
            failure_code = "approval_dispatch_snapshot_missing"
        elif publication.card_published:
            state = ApprovalDispatchState.SENT_CURRENT
            failure_code = None
        elif publication.partial:
            state = ApprovalDispatchState.PARTIAL_FAILED
            failure_code = publication.failure_code or "telegram_dispatch_failed"
        else:
            state = ApprovalDispatchState.FAILED
            failure_code = publication.failure_code or "telegram_dispatch_failed"

        await self._repo.update_approval_dispatch_attempt(
            attempt,
            state=state.value,
            completed_at=now,
            message_id=publication.message_id,
            status_code=publication.status_code,
            telegram_error_code=publication.error_code,
            error_classification=(
                publication.error_classification.value
                if publication.error_classification is not None
                else None
            ),
            failure_code=failure_code,
        )

        result = TelegramDispatchResult.from_publication(
            publication, state=state, failure_code=failure_code
        )
        if not is_current_owner:
            _log_dispatch_outcome(result, surface="proposal")
            return result

        fields: dict[str, Any] = {
            "approval_dispatch_state": state.value,
            "approval_dispatch_failure_code": failure_code,
            "approval_dispatch_payload_chars": publication.payload_chars,
        }
        if state is ApprovalDispatchState.SENT_CURRENT:
            existing = group.source_asof or {}
            fields["source_asof"] = {
                **existing,
                "approval_message_id": publication.message_id,
                "approval_chat_id": chat_id,
                "approval_sent_at": now.isoformat(),
                **(
                    {"approval_window_policy_stamp": approval_window_policy_stamp}
                    if approval_window_policy_stamp is not None
                    else {}
                ),
                **(
                    {
                        "approval_window_day_expiry": (
                            approval_window_day_expiry.to_dict()
                        )
                    }
                    if approval_window_day_expiry is not None
                    else {}
                ),
            }
            fields["approval_dispatch_published_at"] = now
        else:
            # Fail closed if Telegram accepted a message but its response was
            # lost: an unconfirmed button cannot consume this attempt's nonce.
            fields["approval_nonce"] = None
            fields["approval_nonce_used_at"] = None
            fields["approval_dispatch_published_at"] = None
        await self._repo.update_group(group, **fields)
        _log_dispatch_outcome(result, surface="proposal")
        return result

    async def finish_web_approval_dispatch(
        self,
        proposal_id: uuid.UUID,
        *,
        attempt_id: uuid.UUID,
        now: datetime,
        approval_window_policy_stamp: str | None = None,
        approval_window_day_expiry: DayExpiryExpectation | None = None,
    ) -> OrderProposalApprovalDispatchAttempt:
        """Publish a server-local web binding inside the caller transaction.

        hk 8469: a board card passes its window stamp so the approve core
        rechecks against it, exactly as a Telegram card records it.
        """
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        attempt = await self._repo.get_approval_dispatch_attempt(
            attempt_id, for_update=True
        )
        if attempt is None or attempt.proposal_pk != group.id:
            raise OrderProposalError("approval_dispatch_attempt_not_found")
        if attempt.channel != "web":
            raise OrderProposalError("approval_dispatch_channel_mismatch")
        if attempt.state != ApprovalDispatchState.PENDING.value:
            raise OrderProposalError("approval_dispatch_attempt_already_finished")
        try:
            card_kind = ApprovalCardKind(str(attempt.card_kind))
        except ValueError as exc:
            raise OrderProposalError("approval_dispatch_card_kind_invalid") from exc
        expected_digest = build_membership_digest(
            card_kind=card_kind,
            membership_revision=attempt.membership_revision,
            members=[
                {
                    "proposal_id": str(group.proposal_id),
                    "approval_nonce": group.approval_nonce,
                }
            ],
        )
        is_current_owner = all(
            (
                group.approval_dispatch_state == ApprovalDispatchState.PENDING.value,
                group.approval_dispatch_attempt_id == attempt_id,
                group.approval_dispatch_card_kind == attempt.card_kind,
                group.approval_dispatch_channel == "web",
                group.approval_dispatch_membership_revision
                == attempt.membership_revision,
                group.approval_dispatch_membership_digest == attempt.membership_digest,
                expected_digest == attempt.membership_digest,
                bool(group.approval_nonce),
            )
        )
        if not is_current_owner:
            raise OrderProposalError("approval_dispatch_sent_superseded")
        await self._repo.update_approval_dispatch_attempt(
            attempt,
            state=ApprovalDispatchState.SENT_CURRENT.value,
            completed_at=now,
        )
        await self._repo.update_group(
            group,
            approval_dispatch_state=ApprovalDispatchState.SENT_CURRENT.value,
            approval_dispatch_failure_code=None,
            approval_dispatch_published_at=now,
        )
        if approval_window_policy_stamp is not None:
            await self._repo.update_group(
                group,
                source_asof={
                    **(group.source_asof or {}),
                    "approval_sent_at": now.isoformat(),
                    "approval_window_policy_stamp": approval_window_policy_stamp,
                    **(
                        {
                            "approval_window_day_expiry": (
                                approval_window_day_expiry.to_dict()
                            )
                        }
                        if approval_window_day_expiry is not None
                        else {}
                    ),
                },
            )
        return attempt

    async def current_callback_envelope(
        self, proposal_id: uuid.UUID, *, action: str
    ) -> CallbackEnvelope:
        """Build callback material from the current server-side binding only."""
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        nonce = str(group.approval_nonce or "")
        if not nonce:
            raise OrderProposalError("approval_nonce_missing")
        return self._current_callback_envelope(group, action=action, nonce=nonce)

    async def append_approval_event(self, **cols: Any) -> OrderProposalApprovalEvent:
        return await self._repo.insert_approval_event(**cols)

    async def get_approval_event(
        self, *, proposal_pk: int, ceremony_digest: str, step: str
    ) -> OrderProposalApprovalEvent | None:
        return await self._repo.get_approval_event(
            proposal_pk=proposal_pk,
            ceremony_digest=ceremony_digest,
            step=step,
        )

    async def list_approval_events(
        self, proposal_pk: int
    ) -> list[OrderProposalApprovalEvent]:
        return await self._repo.list_approval_events(proposal_pk)

    async def upsert_loss_cut_scope(self, **cols: Any) -> OrderProposalLossCutScope:
        return await self._repo.upsert_loss_cut_scope(**cols)

    async def get_loss_cut_scope(
        self, proposal_pk: int
    ) -> OrderProposalLossCutScope | None:
        return await self._repo.get_loss_cut_scope(proposal_pk)

    async def register_approval_batch_member(
        self,
        proposal_id: uuid.UUID,
        *,
        chat_id: str,
        approval_message_id: int,
        now: datetime,
        window_seconds: int = 600,
        ttl_seconds: int = 600,
        summary_member_threshold: int = 2,
    ) -> BatchRegistration | None:
        """Stage a member, freezing the batch before its first publication.

        A frozen batch is never reopened or edited.  The next proposal starts
        a new staged batch, so membership displayed with a button is immutable.
        """
        self._require_timezone_aware(now)
        if summary_member_threshold < 2:
            raise ValueError("summary_member_threshold must be at least 2")
        await self._repo.acquire_approval_batch_chat_lock(chat_id)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        rungs = await self._repo.list_rungs(group.id)
        block_reason = batch_member_block_reason(group, rungs, now=now)
        if block_reason is not None:
            _log_batch_member_skip(proposal_id=group.proposal_id, reason=block_reason)
            return None
        if await self._repo.get_approval_batch_member_by_nonce(
            proposal_pk=group.id,
            approval_nonce=str(group.approval_nonce),
        ):
            _log_batch_member_skip(
                proposal_id=group.proposal_id, reason="duplicate_nonce_member"
            )
            return None

        batch = await self._repo.get_open_approval_batch(
            chat_id=chat_id, now=now, for_update=True
        )
        if batch is None:
            batch = await self._repo.insert_approval_batch(
                batch_id=uuid.uuid4(),
                chat_id=chat_id,
                window_started_at=now,
                window_closes_at=now + timedelta(seconds=window_seconds),
                expires_at=self._bounded_batch_expiry(
                    now=now,
                    ttl_seconds=ttl_seconds,
                    validity_deadlines=[group.valid_until],
                ),
                approval_nonce=secrets.token_urlsafe(8),
                summary_dispatch_state="idle",
                approval_dispatch_state=ApprovalDispatchState.PENDING.value,
                membership_revision=1,
            )

        existing_members = await self._repo.list_approval_batch_members(batch.id)
        if any(member.proposal_pk == group.id for member in existing_members):
            _log_batch_member_skip(
                proposal_id=group.proposal_id, reason="already_member_of_batch"
            )
            return None

        await self._repo.insert_approval_batch_member(
            batch_pk=batch.id,
            proposal_pk=group.id,
            approval_nonce_snapshot=str(group.approval_nonce),
            approval_message_id=approval_message_id,
            added_at=now,
            approval_dispatch_attempt_id_snapshot=(group.approval_dispatch_attempt_id),
            approval_membership_revision_snapshot=(
                group.approval_dispatch_membership_revision
            ),
            approval_membership_digest_snapshot=(
                group.approval_dispatch_membership_digest
            ),
            approval_card_kind_snapshot=group.approval_dispatch_card_kind,
        )
        members = await self._repo.list_approval_batch_members(batch.id)
        validity_deadlines: list[datetime | None] = []
        # The two-member summary threshold must count only members that are
        # still batch-eligible right now. A replacement created via supersede
        # registers into the same window as the proposal it just invalidated;
        # counting that dead member would announce an "전체 승인" batch whose
        # live membership is a single proposal.
        live_members: list[tuple[OrderProposalApprovalBatchMember, OrderProposal]] = []
        for member in members:
            member_group = await self._repo.get_group_by_pk(member.proposal_pk)
            if member_group is None:
                continue
            validity_deadlines.append(member_group.valid_until)
            member_rungs = await self._repo.list_rungs(member_group.id)
            snapshot_is_current = (
                member_group.approval_nonce == member.approval_nonce_snapshot
                and member_group.approval_dispatch_attempt_id
                == member.approval_dispatch_attempt_id_snapshot
                and member_group.approval_dispatch_membership_revision
                == member.approval_membership_revision_snapshot
                and member_group.approval_dispatch_membership_digest
                == member.approval_membership_digest_snapshot
                and member_group.approval_dispatch_card_kind
                == member.approval_card_kind_snapshot
            )
            if (
                snapshot_is_current
                and batch_member_block_reason(member_group, member_rungs, now=now)
                is None
            ):
                live_members.append((member, member_group))
        await self._repo.update_approval_batch(
            batch,
            expires_at=self._bounded_batch_expiry(
                now=now,
                ttl_seconds=ttl_seconds,
                validity_deadlines=validity_deadlines,
            ),
        )

        member_count = len(live_members)
        summary_action: Literal["none", "send"] = "none"
        binding: DispatchBinding | None = None
        if member_count >= summary_member_threshold:
            revision = batch.membership_revision or 1
            attempt_id = uuid.uuid4()
            digest_members = [
                {
                    "proposal_id": str(member_group.proposal_id),
                    "approval_nonce": member.approval_nonce_snapshot,
                    "approval_message_id": member.approval_message_id,
                    "approval_dispatch_attempt_id": str(
                        member.approval_dispatch_attempt_id_snapshot
                    ),
                    "approval_membership_revision": (
                        member.approval_membership_revision_snapshot
                    ),
                    "approval_membership_digest": (
                        member.approval_membership_digest_snapshot
                    ),
                }
                for member, member_group in live_members
            ]
            digest = build_membership_digest(
                card_kind=ApprovalCardKind.BATCH,
                membership_revision=revision,
                members=digest_members,
            )
            for member, _member_group in live_members:
                await self._repo.update_approval_batch_member(
                    member, membership_revision=revision
                )
            await self._repo.update_approval_batch(
                batch,
                approval_dispatch_state=ApprovalDispatchState.PENDING.value,
                approval_dispatch_attempt_id=attempt_id,
                approval_dispatch_attempted_at=now,
                approval_dispatch_failure_code=None,
                membership_revision=revision,
                membership_digest=digest,
                membership_frozen_at=now,
                summary_dispatch_state="sending",
                summary_dispatch_lease_until=None,
            )
            binding = DispatchBinding(
                attempt_id=attempt_id,
                card_kind=ApprovalCardKind.BATCH,
                membership_revision=revision,
                membership_digest=digest,
            )
            summary_action = "send"
        return BatchRegistration(
            batch=batch,
            member_count=member_count,
            summary_action=summary_action,
            binding=binding,
        )

    @staticmethod
    def _bounded_batch_expiry(
        *,
        now: datetime,
        ttl_seconds: int,
        validity_deadlines: list[datetime | None],
    ) -> datetime:
        expiry = now + timedelta(seconds=ttl_seconds)
        bounded = [deadline for deadline in validity_deadlines if deadline is not None]
        return min([expiry, *bounded]) if bounded else expiry

    async def resolve_approval_batch_id_prefix(
        self, batch_short: str
    ) -> uuid.UUID | None:
        return await self._repo.resolve_approval_batch_id_prefix(batch_short)

    @staticmethod
    def _assert_published_batch_binding(
        batch: OrderProposalApprovalBatch,
        *,
        callback: CallbackEnvelope,
        chat_id: str,
        now: datetime,
        allow_expired: bool = False,
    ) -> None:
        if batch.chat_id != chat_id:
            raise OrderProposalError("approval_batch_chat_mismatch")
        try:
            state = ApprovalDispatchState(str(batch.approval_dispatch_state))
        except ValueError as exc:
            raise OrderProposalError("approval_dispatch_state_invalid") from exc
        try:
            assert_callback_gate(
                snapshot=CallbackGateSnapshot(
                    subject_short=str(batch.batch_id)[:8],
                    state=state,
                    attempt_id=batch.approval_dispatch_attempt_id,
                    card_kind=ApprovalCardKind.BATCH,
                    membership_revision=batch.membership_revision,
                    membership_digest=batch.membership_digest,
                    nonce=batch.approval_nonce,
                    nonce_used=batch.approval_nonce_used_at is not None,
                ),
                callback=callback,
            )
        except ValueError as exc:
            reason = str(exc)
            if reason == "nonce_mismatch":
                reason = "approval_batch_nonce_mismatch"
            elif reason == "nonce_replay":
                reason = "approval_batch_nonce_replay"
            raise OrderProposalError(reason) from exc
        if not allow_expired and now >= batch.expires_at:
            raise OrderProposalError("approval_batch_expired")

    async def preflight_published_batch_callback(
        self,
        batch_id: uuid.UUID,
        *,
        callback: CallbackEnvelope,
        chat_id: str,
        now: datetime,
        allow_expired: bool = False,
    ) -> OrderProposalApprovalBatch:
        """Read-only batch binding gate; consuming gate rechecks under lock."""
        self._require_timezone_aware(now)
        batch = await self._repo.get_approval_batch_by_id(batch_id)
        if batch is None:
            raise OrderProposalError("approval_batch_not_found")
        self._assert_published_batch_binding(
            batch,
            callback=callback,
            chat_id=chat_id,
            now=now,
            allow_expired=allow_expired,
        )
        return batch

    async def acquire_approval_batch_chat_lock(self, chat_id: str) -> None:
        """Serialize batch registration and exact-membership consumption."""
        await self._repo.acquire_approval_batch_chat_lock(chat_id)

    async def consume_approval_batch_nonce(
        self,
        batch_id: uuid.UUID,
        *,
        callback: CallbackEnvelope,
        chat_id: str,
        telegram_user_id: str,
        now: datetime,
        expected_members: tuple[tuple[uuid.UUID, str], ...] | None = None,
    ) -> tuple[OrderProposalApprovalBatch, list[BatchMemberSnapshot]]:
        """Atomically consume the exact immutable membership shown on the card."""
        self._require_timezone_aware(now)
        batch = await self._repo.get_approval_batch_by_id(batch_id, for_update=True)
        if batch is None:
            raise OrderProposalError("approval_batch_not_found")
        self._assert_published_batch_binding(
            batch, callback=callback, chat_id=chat_id, now=now
        )

        members = [
            member
            for member in await self._repo.list_approval_batch_members(batch.id)
            if member.membership_revision == callback.membership_revision
        ]
        if len(members) < 2:
            raise OrderProposalError("approval_batch_too_small")

        snapshots: list[BatchMemberSnapshot] = []
        digest_members: list[dict[str, Any]] = []
        actual_members: list[tuple[uuid.UUID, str]] = []
        for member in members:
            group = await self._repo.get_group_by_pk(
                member.proposal_pk,
                for_update=True,
            )
            if group is None:
                raise OrderProposalError("approval_batch_member_snapshot_invalid")
            rungs = await self._repo.list_rungs(group.id)
            block_reason = batch_member_block_reason(group, rungs, now=now)
            if block_reason is not None:
                raise OrderProposalError(
                    f"approval_batch_member_stale:{group.proposal_id}:{block_reason}"
                )
            try:
                card_kind = ApprovalCardKind(str(member.approval_card_kind_snapshot))
            except ValueError as exc:
                raise OrderProposalError(
                    "approval_batch_member_snapshot_invalid"
                ) from exc
            if (
                member.approval_dispatch_attempt_id_snapshot is None
                or member.approval_membership_revision_snapshot is None
                or member.approval_membership_digest_snapshot is None
            ):
                raise OrderProposalError("approval_batch_member_snapshot_invalid")
            if (
                group.approval_nonce != member.approval_nonce_snapshot
                or group.approval_dispatch_attempt_id
                != member.approval_dispatch_attempt_id_snapshot
                or group.approval_dispatch_membership_revision
                != member.approval_membership_revision_snapshot
                or group.approval_dispatch_membership_digest
                != member.approval_membership_digest_snapshot
                or group.approval_dispatch_card_kind
                != member.approval_card_kind_snapshot
            ):
                raise OrderProposalError("approval_batch_membership_changed")
            digest_members.append(
                {
                    "proposal_id": str(group.proposal_id),
                    "approval_nonce": member.approval_nonce_snapshot,
                    "approval_message_id": member.approval_message_id,
                    "approval_dispatch_attempt_id": str(
                        member.approval_dispatch_attempt_id_snapshot
                    ),
                    "approval_membership_revision": (
                        member.approval_membership_revision_snapshot
                    ),
                    "approval_membership_digest": (
                        member.approval_membership_digest_snapshot
                    ),
                }
            )
            actual_members.append((group.proposal_id, member.approval_nonce_snapshot))
            snapshots.append(
                BatchMemberSnapshot(
                    member_id=member.id,
                    proposal_id=group.proposal_id,
                    approval_nonce=member.approval_nonce_snapshot,
                    approval_message_id=member.approval_message_id,
                    dispatch_binding=DispatchBinding(
                        attempt_id=member.approval_dispatch_attempt_id_snapshot,
                        card_kind=card_kind,
                        membership_revision=(
                            member.approval_membership_revision_snapshot
                        ),
                        membership_digest=(member.approval_membership_digest_snapshot),
                    ),
                )
            )
        actual_digest = build_membership_digest(
            card_kind=ApprovalCardKind.BATCH,
            membership_revision=callback.membership_revision,
            members=digest_members,
        )
        if actual_digest != batch.membership_digest:
            raise OrderProposalError("approval_batch_membership_digest_mismatch")
        if expected_members is not None and tuple(actual_members) != expected_members:
            raise OrderProposalError("approval_batch_membership_changed")

        await self._repo.update_approval_batch(
            batch,
            approval_nonce_used_at=now,
            approved_by_telegram_user_id=telegram_user_id,
            approved_at=now,
        )
        return batch, snapshots

    async def record_approval_batch_payload(
        self,
        batch_id: uuid.UUID,
        *,
        attempt_id: uuid.UUID,
        payload_chars: int,
    ) -> OrderProposalApprovalBatch:
        batch = await self._repo.get_approval_batch_by_id(batch_id, for_update=True)
        if batch is None:
            raise OrderProposalError("approval_batch_not_found")
        if (
            batch.approval_dispatch_attempt_id != attempt_id
            or batch.approval_dispatch_state != ApprovalDispatchState.PENDING.value
        ):
            raise OrderProposalError("approval_batch_dispatch_owner_mismatch")
        return await self._repo.update_approval_batch(
            batch, approval_dispatch_payload_chars=payload_chars
        )

    async def finish_approval_batch_dispatch(
        self,
        batch_id: uuid.UUID,
        *,
        attempt_id: uuid.UUID,
        publication: ApprovalPublication,
        now: datetime,
    ) -> TelegramDispatchResult:
        """Finalize one immutable batch publication through its owner fence."""
        self._require_timezone_aware(now)
        batch = await self._repo.get_approval_batch_by_id(batch_id, for_update=True)
        if batch is None:
            raise OrderProposalError("approval_batch_not_found")
        is_current_owner = (
            batch.approval_dispatch_state == ApprovalDispatchState.PENDING.value
            and batch.approval_dispatch_attempt_id == attempt_id
            and batch.membership_revision is not None
            and batch.membership_digest is not None
            and batch.membership_frozen_at is not None
        )
        if not is_current_owner:
            state = (
                ApprovalDispatchState.SENT_SUPERSEDED
                if publication.card_published
                else ApprovalDispatchState.FAILED_SUPERSEDED
            )
            result = TelegramDispatchResult.from_publication(
                publication,
                state=state,
                failure_code="approval_dispatch_superseded",
            )
            _log_dispatch_outcome(result, surface="batch")
            return result
        if publication.card_published:
            state = ApprovalDispatchState.SENT_CURRENT
            failure_code = None
        elif publication.partial:
            state = ApprovalDispatchState.PARTIAL_FAILED
            failure_code = publication.failure_code or "telegram_dispatch_failed"
        else:
            state = ApprovalDispatchState.FAILED
            failure_code = publication.failure_code or "telegram_dispatch_failed"
        await self._repo.update_approval_batch(
            batch,
            approval_dispatch_state=state.value,
            approval_dispatch_published_at=(
                now if state is ApprovalDispatchState.SENT_CURRENT else None
            ),
            approval_dispatch_failure_code=failure_code,
            approval_dispatch_payload_chars=publication.payload_chars,
            telegram_status_code=publication.status_code,
            telegram_error_code=publication.error_code,
            error_classification=(
                publication.error_classification.value
                if publication.error_classification is not None
                else None
            ),
            summary_message_id=(
                publication.message_id
                if state is ApprovalDispatchState.SENT_CURRENT
                else None
            ),
            summary_dispatch_state=(
                "sent" if state is ApprovalDispatchState.SENT_CURRENT else "idle"
            ),
            summary_dispatch_lease_until=None,
            updated_at=now,
        )
        result = TelegramDispatchResult.from_publication(
            publication, state=state, failure_code=failure_code
        )
        _log_dispatch_outcome(result, surface="batch")
        return result

    async def record_approval_batch_summary(
        self,
        batch_id: uuid.UUID,
        *,
        message_id: int,
        now: datetime,
    ) -> OrderProposalApprovalBatch:
        """Reject the legacy ownerless success transition.

        Batch publication must be finalized with
        ``finish_approval_batch_dispatch`` and its exact attempt ID.
        """
        self._require_timezone_aware(now)
        del batch_id, message_id
        raise OrderProposalError("approval_batch_ownerless_finalize_forbidden")

    async def release_approval_batch_summary_claim(
        self, batch_id: uuid.UUID, *, now: datetime
    ) -> OrderProposalApprovalBatch:
        self._require_timezone_aware(now)
        batch = await self._repo.get_approval_batch_by_id(batch_id, for_update=True)
        if batch is None:
            raise OrderProposalError("approval_batch_not_found")
        return await self._repo.update_approval_batch(
            batch,
            summary_dispatch_state="idle",
            approval_dispatch_state=ApprovalDispatchState.FAILED.value,
            approval_dispatch_failure_code="approval_batch_dispatch_failed",
            summary_dispatch_lease_until=None,
            updated_at=now,
        )

    async def get_approval_batch_display(
        self,
        batch_id: uuid.UUID,
        *,
        for_update: bool = False,
    ) -> tuple[
        OrderProposalApprovalBatch,
        list[tuple[OrderProposal, list[OrderProposalRung]]],
    ]:
        batch = await self._repo.get_approval_batch_by_id(
            batch_id,
            for_update=for_update,
        )
        if batch is None:
            raise OrderProposalError("approval_batch_not_found")
        proposals: list[tuple[OrderProposal, list[OrderProposalRung]]] = []
        for member in await self._repo.list_approval_batch_members(batch.id):
            if (
                batch.membership_frozen_at is not None
                and member.membership_revision != batch.membership_revision
            ):
                continue
            group = await self._repo.get_group_by_pk(
                member.proposal_pk,
                for_update=for_update,
            )
            if group is None:
                raise OrderProposalError("approval_batch_membership_changed")
            proposals.append((group, await self._repo.list_rungs(group.id)))
        return batch, proposals

    async def record_approval_batch_member_result(
        self,
        member_id: int,
        *,
        result: str,
        detail: dict[str, Any],
        now: datetime,
    ) -> OrderProposalApprovalBatchMember:
        self._require_timezone_aware(now)
        member = await self._repo.get_approval_batch_member_by_id(
            member_id, for_update=True
        )
        if member is None:
            raise OrderProposalError("approval_batch_member_not_found")
        bounded_detail = {
            str(key)[:80]: str(value)[:500] for key, value in detail.items()
        }
        return await self._repo.update_approval_batch_member(
            member,
            result=result[:40],
            result_detail=bounded_detail,
            processed_at=now,
        )

    async def record_auto_approval(
        self,
        proposal_id: uuid.UUID,
        *,
        policy_version: str,
        policy_content_hash: str | None = None,
        eligibility: list[dict[str, Any]],
        outcomes: list[str],
        now: datetime,
        evaluated_at: datetime | None = None,
    ) -> OrderProposal:
        """Persist machine approval provenance without impersonating a human."""
        self._require_timezone_aware(now)
        observation_time = evaluated_at or now
        self._require_timezone_aware(observation_time)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        auto_approved: dict[str, Any] = {
            "policy_version": policy_version,
            "approved_at": now.isoformat(),
            "eligibility": eligibility,
            "outcomes": outcomes,
        }
        if cap_observations := build_auto_approve_cap_observations(
            decisions=eligibility,
            policy_content_hash=policy_content_hash,
            evaluated_at=observation_time,
        ):
            auto_approved["cap_observations"] = cap_observations
        source_asof = dict(group.source_asof or {})
        # A successful auto decision is authoritative evidence that the
        # proposal was evaluated. It therefore supersedes the observation-only
        # stamp from an earlier manual pass.
        _clear_auto_approve_not_evaluated_stamp(source_asof)
        source_asof["auto_approved"] = auto_approved
        return await self._repo.update_group(group, source_asof=source_asof)

    async def record_auto_approve_rejections(
        self,
        proposal_id: uuid.UUID,
        *,
        decisions: list[dict[str, Any]],
        now: datetime,
    ) -> OrderProposal:
        """Durably retain safe auto-approve demotion evidence for operators.

        The audit helper permits only reason codes, fixed decision inputs, and
        tag token/location metadata. Proposal free text and arbitrary preview
        payloads deliberately cannot reach this JSONB path.
        """
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        # Rejection evidence is also a completed evaluation, so it cannot
        # coexist with a claim that eligibility was never reached.
        _clear_auto_approve_not_evaluated_stamp(source_asof)
        source_asof = append_auto_approve_rejection_attempt(
            source_asof,
            decisions=decisions,
            now=now,
        )
        return await self._repo.update_group(group, source_asof=source_asof)

    async def record_auto_approve_not_evaluated(
        self,
        proposal_id: uuid.UUID,
        *,
        reason: AutoApproveNotEvaluatedReason,
    ) -> OrderProposal:
        """Stamp a closed cause when manual dispatch bypassed auto eligibility.

        This intentionally writes only the enum value. In particular, preview
        exception text and preview payloads are not audit inputs.
        """
        if not isinstance(reason, AutoApproveNotEvaluatedReason):
            raise ValueError("invalid_auto_approve_not_evaluated_reason")
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        # Do not overwrite durable evidence that this proposal was evaluated.
        # This retains the existing manual route while failing closed on a
        # provenance claim that would be false after redispatch.
        if "auto_approved" in source_asof or "auto_approve_rejections" in source_asof:
            return group
        source_asof[AUTO_APPROVE_NOT_EVALUATED_KEY] = reason.value
        return await self._repo.update_group(group, source_asof=source_asof)

    async def record_auto_veto(
        self,
        proposal_id: uuid.UUID,
        *,
        telegram_user_id: str,
        outcomes: list[dict[str, Any]],
        now: datetime,
    ) -> OrderProposal:
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        auto = dict(source_asof.get("auto_approved") or {})
        auto["veto"] = {
            "telegram_user_id": telegram_user_id,
            "clicked_at": now.isoformat(),
            "outcomes": outcomes,
        }
        source_asof["auto_approved"] = auto
        return await self._repo.update_group(group, source_asof=source_asof)

    async def record_auto_digest_ref(
        self,
        proposal_id: uuid.UUID,
        *,
        chat_id: str,
        message_id: int,
    ) -> OrderProposal:
        """Link a digest-published auto notice to its shared Telegram message.

        Veto edits address ``(chat_id, message_id)``.  When N auto-approve
        items share one digest message this durable link lets the callback
        path find the sibling items so the message can be re-rendered
        instead of wiped (ROB-1052).
        """
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        source_asof["auto_digest"] = {
            "chat_id": str(chat_id),
            "message_id": int(message_id),
        }
        return await self._repo.update_group(group, source_asof=source_asof)

    async def list_auto_digest_members(
        self, *, chat_id: str, message_id: int
    ) -> list[tuple[OrderProposal, list[OrderProposalRung]]]:
        """Return every proposal bound to one shared digest message."""
        groups = await self._repo.list_auto_digest_groups(
            chat_id=chat_id, message_id=message_id
        )
        members: list[tuple[OrderProposal, list[OrderProposalRung]]] = []
        for group in groups:
            rungs = await self._repo.list_rungs(group.id)
            members.append((group, rungs))
        return members

    async def record_auto_notification_failure(
        self,
        proposal_id: uuid.UUID,
        *,
        error: str,
        outcomes: list[dict[str, Any]],
        now: datetime,
    ) -> OrderProposal:
        """Audit compensating cancellation after veto delivery failed."""
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        source_asof = dict(group.source_asof or {})
        auto = dict(source_asof.get("auto_approved") or {})
        auto["notification_failure"] = {
            "error": error,
            "handled_at": now.isoformat(),
            "outcomes": outcomes,
        }
        source_asof["auto_approved"] = auto
        return await self._repo.update_group(group, source_asof=source_asof)

    @staticmethod
    def _toss_auto_freeze_lock_key(group: OrderProposal, *, now: datetime) -> str:
        account_key = group.broker_account_id or "default"
        return (
            "order_proposals:toss_auto_submission_freeze:"
            f"{account_key}:{now.astimezone(KST).date()}"
        )

    async def active_toss_auto_submission_freeze(
        self, group: OrderProposal, *, now: datetime
    ) -> dict[str, Any] | None:
        """Return a current-session fill freeze for this Toss account/market.

        A fill initially writes an account-wide interlock before any rung or
        ledger projection can race it.  That interlock is released only when
        every positive-fill rung in the source group proves a normal full fill
        against one exact, clean Toss ``place`` ledger row, including a clean
        terminal reconciliation for any direct ``cancel``/``modify`` sibling.
        Missing, mismatched, partial, or otherwise unresolved evidence in that
        proposal/order lineage remains frozen.  This is not an assertion about
        unrelated account-wide ledger rows.  Human approval remains available.
        """
        self._require_timezone_aware(now)
        if group.account_mode != "toss_live":
            return None
        session_date = now.astimezone(KST).date().isoformat()
        try:
            await self._repo.acquire_auto_approve_lock(
                self._toss_auto_freeze_lock_key(group, now=now)
            )
            candidates = await self._repo.list_groups_for_toss_auto_submission_freeze(
                broker_account_id=group.broker_account_id,
            )
        except Exception as exc:
            logger.warning(
                "order_proposals.toss_auto_submission_freeze.lookup_failed",
                extra={"error_type": type(exc).__name__},
            )
            return self._toss_auto_submission_freeze_unavailable(
                session_date=session_date,
                market=group.market,
            )

        for candidate in candidates:
            source_asof = candidate.source_asof
            if not isinstance(source_asof, dict):
                return self._toss_auto_submission_freeze_unavailable(
                    session_date=session_date,
                    market=group.market,
                )
            auto = source_asof.get("auto_approved")
            if not isinstance(auto, dict):
                return self._toss_auto_submission_freeze_unavailable(
                    session_date=session_date,
                    market=group.market,
                )
            freeze = auto.get(_TOSS_AUTO_SUBMISSION_FREEZE_KEY)
            if freeze is None:
                continue
            if not isinstance(freeze, dict):
                return self._toss_auto_submission_freeze_unavailable(
                    session_date=session_date,
                    market=group.market,
                )

            current_session = self._toss_freeze_is_current_session(
                freeze, session_date=session_date
            )
            if current_session is None:
                return self._toss_auto_submission_freeze_unavailable(
                    session_date=session_date,
                    market=group.market,
                )
            if not current_session:
                continue
            if freeze.get("state") not in {"frozen", "resolved"}:
                return self._toss_auto_submission_freeze_unavailable(
                    session_date=session_date,
                    market=group.market,
                )

            try:
                normal_full_fill = await self._is_normal_toss_full_fill_reconciled(
                    candidate
                )
            except Exception as exc:
                logger.warning(
                    "order_proposals.toss_auto_submission_freeze.reconcile_lookup_failed",
                    extra={
                        "proposal_id": str(candidate.proposal_id),
                        "error_type": type(exc).__name__,
                    },
                )
                return self._toss_auto_submission_freeze_unavailable(
                    session_date=session_date,
                    market=group.market,
                )

            if normal_full_fill:
                if freeze.get("state") == "frozen":
                    try:
                        await self._resolve_toss_auto_submission_freeze(
                            candidate,
                            freeze=freeze,
                            now=now,
                        )
                    except Exception as exc:
                        logger.warning(
                            "order_proposals.toss_auto_submission_freeze.resolve_failed",
                            extra={
                                "proposal_id": str(candidate.proposal_id),
                                "error_type": type(exc).__name__,
                            },
                        )
                        return self._toss_auto_submission_freeze_unavailable(
                            session_date=session_date,
                            market=group.market,
                        )
                continue

            if freeze.get("state") == "resolved":
                try:
                    freeze = await self._reopen_toss_auto_submission_freeze(
                        candidate,
                        freeze=freeze,
                        now=now,
                    )
                except Exception as exc:
                    logger.warning(
                        "order_proposals.toss_auto_submission_freeze.reopen_failed",
                        extra={
                            "proposal_id": str(candidate.proposal_id),
                            "error_type": type(exc).__name__,
                        },
                    )
                    return self._toss_auto_submission_freeze_unavailable(
                        session_date=session_date,
                        market=group.market,
                    )
            return dict(freeze)
        return None

    @staticmethod
    def _toss_auto_submission_freeze_unavailable(
        *, session_date: str, market: str
    ) -> dict[str, Any]:
        """Return the fail-closed synthetic interlock without leaking errors."""
        return {
            "state": "frozen",
            "reason": "toss_reconciliation_lookup_unavailable",
            "session_date": session_date,
            "market": market,
        }

    @staticmethod
    def _toss_freeze_is_current_session(
        freeze: dict[str, Any], *, session_date: str
    ) -> bool | None:
        """Return ``None`` for malformed session evidence (fail closed)."""
        recorded_session = freeze.get("session_date")
        if not isinstance(recorded_session, str):
            return None
        try:
            date.fromisoformat(recorded_session)
        except ValueError:
            return None
        return recorded_session == session_date

    @staticmethod
    def _toss_ledger_market(market: str) -> str | None:
        return {"equity_kr": "kr", "equity_us": "us"}.get(market)

    @staticmethod
    def _non_empty_exact_string(value: object | None) -> str | None:
        if not isinstance(value, str) or not value or value != value.strip():
            return None
        return value

    @staticmethod
    def _positive_decimal(value: object | None) -> Decimal | None:
        if value is None:
            return None
        try:
            parsed = Decimal(str(value))
        except (ArithmeticError, TypeError, ValueError):
            return None
        if not parsed.is_finite() or parsed <= 0:
            return None
        return parsed

    async def _is_normal_toss_full_fill_reconciled(self, group: OrderProposal) -> bool:
        """Prove a normal full fill from exact rung and Toss-ledger fields.

        Every rung in the source group must be ``filled`` with a positive
        ``filled_qty == quantity``; an unfilled sibling is unresolved order
        evidence, not a normal full fill.  Each exact broker/client identity
        must map to exactly one Toss place row with matching symbol, market,
        side, limit price, order quantity, and filled quantity.  The ledger row
        must be locally and broker ``filled``, reconciled, and free of
        manual-review or reconcile-error residue.  Direct ``cancel``/``modify``
        ledger siblings linked by that place row's ``original_order_id`` must
        also be resolved without review/error residue.  This is deliberately an
        exact proposal/order lineage check, not a claim that every account-wide
        ledger state is understood.  A better-or-equal average fill is normal;
        a worse price is unexpected.  Every missing or mismatched field returns
        ``False`` so the caller retains the interlock.
        """
        ledger_market = self._toss_ledger_market(group.market)
        if (
            ledger_market is None
            or group.action not in {None, "place"}
            or group.order_type != "limit"
            or group.side not in {"buy", "sell"}
        ):
            return False

        rungs = await self._repo.list_rungs(group.id)
        if not rungs:
            return False

        for rung in rungs:
            expected_quantity = self._positive_decimal(rung.quantity)
            filled_qty = self._positive_decimal(rung.filled_qty)
            limit_price = self._positive_decimal(rung.limit_price)
            if (
                expected_quantity is None
                or filled_qty is None
                or limit_price is None
                or filled_qty != expected_quantity
                or rung.state != "filled"
                or rung.side != group.side
            ):
                return False

            rows = await self._matching_toss_place_ledger_rows(group, rung)
            if len(rows) != 1:
                return False
            row = rows[0]
            if (
                row.account_mode != "toss_live"
                or row.operation_kind != "place"
                or row.market != ledger_market
                or row.symbol != group.symbol
                or row.side != rung.side
                or row.order_type != group.order_type
                or row.status != "filled"
                or row.broker_status != "FILLED"
                or row.reconciled_at is None
                or row.requires_manual_review is not False
                or row.manual_review_reason is not None
                or row.last_reconcile_error is not None
            ):
                return False
            if await self._has_unresolved_toss_mutation_sibling(row):
                return False

            ledger_quantity = self._positive_decimal(row.quantity)
            ledger_filled_qty = self._positive_decimal(row.filled_qty)
            ledger_price = self._positive_decimal(row.price)
            average_fill_price = self._positive_decimal(row.avg_fill_price)
            if (
                ledger_quantity != expected_quantity
                or ledger_filled_qty != expected_quantity
                or ledger_price != limit_price
                or average_fill_price is None
            ):
                return False
            if group.side == "buy" and average_fill_price > limit_price:
                return False
            if group.side == "sell" and average_fill_price < limit_price:
                return False
        return True

    async def _has_unresolved_toss_mutation_sibling(
        self, place_row: TossLiveOrderLedger
    ) -> bool:
        """Return whether a direct cancel/modify sibling still clouds a fill.

        A Toss cancel or modify is recorded as a separate ledger row whose
        ``original_order_id`` names the original place order.  It is not safe to
        clear a same-session fill interlock while one of those direct siblings
        is pending, anomalous, unreconciled, or retains manual-review/reconcile
        error residue.  Rows with a clean terminal mutation status are resolved
        siblings and do not independently hold the interlock.
        """
        place_order_id = self._non_empty_exact_string(place_row.broker_order_id)
        if place_order_id is None:
            return True
        siblings = list(
            (
                await self._session.execute(
                    select(TossLiveOrderLedger).where(
                        TossLiveOrderLedger.original_order_id == place_order_id,
                        TossLiveOrderLedger.operation_kind.in_(("cancel", "modify")),
                    )
                )
            ).scalars()
        )
        return any(
            sibling.status not in _TOSS_RESOLVED_MUTATION_SIBLING_STATUSES
            or sibling.reconciled_at is None
            or sibling.requires_manual_review is not False
            or sibling.manual_review_reason is not None
            or sibling.last_reconcile_error is not None
            for sibling in siblings
        )

    async def _matching_toss_place_ledger_rows(
        self, group: OrderProposal, rung: OrderProposalRung
    ) -> list[TossLiveOrderLedger]:
        """Find the one exact Toss place row for a filled proposal rung.

        The broker and client order identifiers are both mandatory.  A present
        correlation id is an additional exact constraint, never a fallback.
        This prevents a content-hash sibling or a partial identity record from
        clearing the account-wide interlock.
        """
        ledger_market = self._toss_ledger_market(group.market)
        broker_order_id = self._non_empty_exact_string(rung.broker_order_id)
        client_order_id = self._non_empty_exact_string(rung.idempotency_key)
        correlation_id = self._non_empty_exact_string(rung.correlation_id)
        if ledger_market is None or broker_order_id is None or client_order_id is None:
            return []

        identity_matches = [
            TossLiveOrderLedger.broker_order_id == broker_order_id,
            TossLiveOrderLedger.client_order_id == client_order_id,
        ]
        if correlation_id is not None:
            identity_matches.append(
                TossLiveOrderLedger.correlation_id == correlation_id
            )
        rows = list(
            (
                await self._session.execute(
                    select(TossLiveOrderLedger).where(
                        TossLiveOrderLedger.account_mode == "toss_live",
                        TossLiveOrderLedger.operation_kind == "place",
                        TossLiveOrderLedger.market == ledger_market,
                        TossLiveOrderLedger.symbol == group.symbol,
                        or_(*identity_matches),
                    )
                )
            ).scalars()
        )
        return [
            row
            for row in rows
            if row.broker_order_id == broker_order_id
            and row.client_order_id == client_order_id
            and (correlation_id is None or row.correlation_id == correlation_id)
        ]

    async def _resolve_toss_auto_submission_freeze(
        self,
        group: OrderProposal,
        *,
        freeze: dict[str, Any],
        now: datetime,
    ) -> None:
        """Record the only safe same-session release: full, clean reconciliation."""
        source_asof = dict(group.source_asof or {})
        auto = source_asof.get("auto_approved")
        if not isinstance(auto, dict):
            raise OrderProposalError("toss_auto_submission_freeze_source_unavailable")
        updated_freeze = dict(freeze)
        updated_freeze["state"] = "resolved"
        updated_freeze["resolution"] = {
            "reason": "normal_full_fill_reconciled",
            "resolved_at": now.isoformat(),
        }
        auto = dict(auto)
        auto[_TOSS_AUTO_SUBMISSION_FREEZE_KEY] = updated_freeze
        source_asof["auto_approved"] = auto
        await self._repo.update_group(group, source_asof=source_asof)

    async def _reopen_toss_auto_submission_freeze(
        self,
        group: OrderProposal,
        *,
        freeze: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        """Re-close a stale release if later ledger evidence becomes unsafe."""
        source_asof = dict(group.source_asof or {})
        auto = source_asof.get("auto_approved")
        if not isinstance(auto, dict):
            raise OrderProposalError("toss_auto_submission_freeze_source_unavailable")
        updated_freeze = dict(freeze)
        updated_freeze["state"] = "frozen"
        updated_freeze["reason"] = "broker_fill_evidence"
        updated_freeze["reopened_at"] = now.isoformat()
        auto = dict(auto)
        auto[_TOSS_AUTO_SUBMISSION_FREEZE_KEY] = updated_freeze
        source_asof["auto_approved"] = auto
        await self._repo.update_group(group, source_asof=source_asof)
        return updated_freeze

    async def _freeze_toss_auto_submission_on_fill(
        self,
        group: OrderProposal,
        *,
        filled_qty: Decimal | None,
        now: datetime,
    ) -> None:
        """Write the immediate fail-closed interlock after verified fill proof."""
        if group.account_mode != "toss_live" or filled_qty is None or filled_qty <= 0:
            return
        source_asof = dict(group.source_asof or {})
        auto = source_asof.get("auto_approved")
        if not isinstance(auto, dict):
            # A human-approved Toss order must not mutate the auto-submission
            # control plane merely because it filled.
            return
        await self._repo.acquire_auto_approve_lock(
            self._toss_auto_freeze_lock_key(group, now=now)
        )
        auto = dict(auto)
        existing = auto.get(_TOSS_AUTO_SUBMISSION_FREEZE_KEY)
        if isinstance(existing, dict) and existing.get("state") == "frozen":
            return
        auto[_TOSS_AUTO_SUBMISSION_FREEZE_KEY] = {
            "state": "frozen",
            "reason": "broker_fill_evidence",
            "filled_qty": str(filled_qty),
            "frozen_at": now.isoformat(),
            "session_date": now.astimezone(KST).date().isoformat(),
            "market": group.market,
        }
        source_asof["auto_approved"] = auto
        await self._repo.update_group(group, source_asof=source_asof)

    async def auto_approved_daily_notional(
        self, group: OrderProposal, *, now: datetime
    ) -> Decimal:
        """Return this account's KST-day cumulative auto-approved notional."""
        self._require_timezone_aware(now)
        local = now.astimezone(KST)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        account_key = group.broker_account_id or "default"
        await self._repo.acquire_auto_approve_lock(
            f"order_proposals:auto_approve:{group.account_mode}:{group.market}:"
            f"{account_key}:{start.date()}"
        )
        return await self._repo.auto_approved_notional_between(
            account_mode=group.account_mode,
            market=group.market,
            broker_account_id=group.broker_account_id,
            start=start,
            end=end,
            is_daily_cap_exempt=lambda source_asof, rung_index, symbol: (
                _is_durable_parking_daily_cap_exempt(
                    source_asof,
                    rung_index,
                    symbol,
                    account_mode=group.account_mode,
                    market=group.market,
                )
            ),
        )

    async def auto_approved_parking_notional(
        self, group: OrderProposal, *, now: datetime
    ) -> Decimal:
        """§163차 — this account's KST-day auto-approved parking BUY notional.

        The §163차 cumulative cap replaces the per-order cap, so it must not be
        measurable from the broker balance alone: an accepted-but-unfilled
        parking buy has no balance row (``ovrs_cblc_qty > 0`` filter), so a
        balance-only cap re-meters the next proposal from zero. This is the
        durable half, and it deliberately reuses the exact window, lock key and
        row filter of ``auto_approved_daily_notional`` -- the already-vetted
        precedent for "what has automation committed to today".
        """
        self._require_timezone_aware(now)
        local = now.astimezone(KST)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        account_key = group.broker_account_id or "default"
        await self._repo.acquire_auto_approve_lock(
            f"order_proposals:auto_approve:{group.account_mode}:{group.market}:"
            f"{account_key}:{start.date()}"
        )
        return await self._repo.auto_approved_parking_notional_between(
            account_mode=group.account_mode,
            market=group.market,
            broker_account_id=group.broker_account_id,
            start=start,
            end=end,
            # Durable rows must use the same symbol×account×market binding as
            # broker balance rows; a US SGOV record cannot count as KR parking
            # and a KR 459580 record cannot count as US parking.
            is_parking_symbol=lambda symbol: is_parking_exposure_symbol(
                symbol,
                account_mode=group.account_mode,
                market=group.market,
            ),
        )

    async def auto_approved_cash_funding_notional(
        self, group: OrderProposal, *, now: datetime
    ) -> Decimal:
        """§S177 — this account's KST-day auto-approved funding-sale notional.

        This deliberately shares §163/BL-39's day window and advisory lock key
        with the durable daily/parking readers.  It measures only durable
        ``exit_intent == cash_funding`` sell rows; the pure exemption classifier
        does not own this account/day state.
        """
        self._require_timezone_aware(now)
        local = now.astimezone(KST)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        account_key = group.broker_account_id or "default"
        await self._repo.acquire_auto_approve_lock(
            f"order_proposals:auto_approve:{group.account_mode}:{group.market}:"
            f"{account_key}:{start.date()}"
        )
        return await self._repo.auto_approved_cash_funding_notional_between(
            account_mode=group.account_mode,
            market=group.market,
            broker_account_id=group.broker_account_id,
            start=start,
            end=end,
        )

    async def acquire_auto_dispatch_lock(self, proposal_id: uuid.UUID) -> None:
        """Serialize dispatch attempts for one proposal across processes."""
        await self._repo.acquire_auto_approve_lock(
            f"order_proposals:auto_dispatch:{proposal_id}"
        )

    async def acquire_commit_lease(
        self,
        proposal_id: uuid.UUID,
        *,
        now: datetime,
        lease_seconds: int = 10,
    ) -> bool:
        self._require_timezone_aware(now)
        group = await self._repo.get_group_by_proposal_id(proposal_id, for_update=True)
        if group is None:
            raise OrderProposalNotFound(str(proposal_id))
        lease_until = group.commit_lease_until
        if lease_until is not None:
            self._require_timezone_aware(lease_until)
            if lease_until > now:
                return False
        await self._repo.update_group(
            group, commit_lease_until=now + timedelta(seconds=lease_seconds)
        )
        return True

    async def record_ack(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        broker_order_id: str,
        correlation_id: str,
        idempotency_key: str,
        approval_hash_digest: str,
        now: datetime,
    ) -> OrderProposalRung:
        self._require_timezone_aware(now)
        return await self.transition_rung(
            proposal_id,
            rung_index,
            new_state="acked",
            broker_order_id=broker_order_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            approval_hash_digest=approval_hash_digest,
            validated_at=now,
            updated_at=now,
        )

    async def record_resting(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        broker_order_id: str,
        correlation_id: str,
        idempotency_key: str,
        approval_hash_digest: str,
        now: datetime,
    ) -> OrderProposalRung:
        self._require_timezone_aware(now)
        return await self.transition_rung(
            proposal_id,
            rung_index,
            new_state="resting",
            broker_order_id=broker_order_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            approval_hash_digest=approval_hash_digest,
            validated_at=now,
            updated_at=now,
        )

    async def record_unverified(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        reason: str,
        now: datetime,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> OrderProposalRung:
        self._require_timezone_aware(now)
        evidence = {}
        if correlation_id is not None:
            evidence["correlation_id"] = correlation_id
        if idempotency_key is not None:
            evidence["idempotency_key"] = idempotency_key
        return await self.transition_rung(
            proposal_id,
            rung_index,
            new_state="unverified",
            void_reason=reason,
            validated_at=now,
            updated_at=now,
            **evidence,
        )

    async def record_cancelled(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        broker_order_id: str,
        now: datetime,
    ) -> OrderProposalRung:
        self._require_timezone_aware(now)
        return await self.transition_rung(
            proposal_id,
            rung_index,
            new_state="cancelled",
            broker_order_id=broker_order_id,
            validated_at=now,
            updated_at=now,
        )

    async def record_fill_evidence(
        self,
        *,
        correlation_id: str | None = None,
        broker_order_id: str | None = None,
        idempotency_key: str | None = None,
        filled_qty: Decimal | None = None,
        terminal_state: Literal[
            "filled", "partially_filled", "cancelled", "expired"
        ] = "filled",
        now: datetime,
        account_mode: str | None = None,
    ) -> OrderProposalRung | None:
        """Converge a rung from broker terminal evidence (ROB-816 PR-3c).

        Called by the live reconcile kernel. Fail-safe by construction:

        - Only rungs in an evidence-accepting (non-terminal) state are matched,
          so re-delivered evidence for an already-terminal rung short-circuits
          to ``None`` instead of raising ``OrderProposalInvalidStateTransition``
          (which reconcile would otherwise mislabel as an anomaly).
        - The matched rung is re-read under a row lock and re-checked for
          terminality, closing the find→transition race with a concurrent pass.
        - ``cancelled`` and ``expired`` carry no fill quantity
          (``filled_qty=None``) so a partial fill booked before terminal broker
          evidence is preserved, not zeroed.
        - No terminal state is ever inferred without matching broker evidence.
        - Upbit client identifiers match the rung ``idempotency_key`` while
          broker UUIDs continue to match ``broker_order_id``.
        """
        self._require_timezone_aware(now)
        match = await self._repo.find_rung_by_evidence(
            correlation_id=correlation_id,
            broker_order_id=broker_order_id,
            idempotency_key=idempotency_key,
            states=_EVIDENCE_ACCEPTING_RUNG_STATES,
            account_mode=account_mode,
            broker_order_owner_gate=True,
        )
        if match is None:
            return None
        proposal_id, rung = match
        group, locked = await self._get_locked_rung(proposal_id, rung.rung_index)
        # ``locked`` may be the same instance ``find_rung_by_evidence`` already
        # loaded into this session's identity map; a plain re-SELECT would return
        # it with its find-time ``state`` intact. Refresh it under the group lock
        # so the terminality re-check below reads the state a concurrent reconcile
        # committed, not a stale snapshot (which could regress a filled rung).
        await self._session.refresh(locked)
        if sm.is_terminal(locked.state):
            # Converged by a concurrent reconcile between find and lock.
            return None
        audit: dict[str, Any] = {"updated_at": now}
        if filled_qty is not None:
            audit["filled_qty"] = filled_qty
        await self._freeze_toss_auto_submission_on_fill(
            group,
            filled_qty=filled_qty,
            now=now,
        )
        if locked.state == terminal_state:
            # Repeated non-terminal evidence (e.g. a larger partial fill on an
            # already-partially_filled rung): refresh audit fields in place
            # rather than attempt an illegal self-transition.
            if (
                filled_qty is not None
                and locked.filled_qty is not None
                and filled_qty <= Decimal(str(locked.filled_qty))
            ):
                return None
            return await self._repo.update_rung(locked, **audit)
        return await self._transition_locked_rung(
            group, locked, new_state=terminal_state, **audit
        )

    async def find_order_rung(
        self,
        *,
        broker_order_id: str,
        idempotency_key: str | None,
        account_mode: str,
    ) -> tuple[int, str, str] | None:
        """Return ``(rung id, symbol, market)`` of the rung owning an order.

        Terminal rungs take part. Only the broker order id and the client order
        id own a rung: a content-hash correlation id is shared with replacement
        orders, so it is not used.
        """
        match = await self._repo.find_rung_by_evidence(
            correlation_id=None,
            broker_order_id=broker_order_id,
            idempotency_key=idempotency_key,
            account_mode=account_mode,
            order_owners_only=True,
        )
        if match is None:
            return None
        proposal_id, rung = match
        group = await self._repo.get_group_by_proposal_id(proposal_id)
        if group is None:
            return None
        return rung.id, group.symbol, group.market

    async def find_unambiguous_evidence_rung_id(
        self,
        *,
        correlation_id: str | None,
        broker_order_id: str | None,
        idempotency_key: str | None = None,
        account_mode: str,
        symbol: str,
        market: str,
        order_owners_only: bool = False,
    ) -> int | None:
        """Resolve one rung only when all nonempty evidence-key sets intersect.

        Terminal rungs intentionally participate in this comparison: their
        presence must block an otherwise matching resting rung rather than be
        hidden by an evidence-accepting state filter. ``order_owners_only``
        leaves out cancel/replace rungs that carry their target's order id.
        """
        if (
            correlation_id is None
            and broker_order_id is None
            and idempotency_key is None
        ):
            return None
        broker_match = (
            OrderProposalRung.broker_order_id == broker_order_id
            if broker_order_id is not None
            else literal(False)
        )
        correlation_match = (
            OrderProposalRung.correlation_id == correlation_id
            if correlation_id is not None
            else literal(False)
        )
        idempotency_match = (
            OrderProposalRung.idempotency_key == idempotency_key
            if idempotency_key is not None
            else literal(False)
        )
        stmt = (
            select(
                OrderProposalRung.id,
                OrderProposalRung.state,
                broker_match.label("broker_match"),
                correlation_match.label("correlation_match"),
                idempotency_match.label("idempotency_match"),
            )
            .join(
                OrderProposal,
                OrderProposalRung.proposal_pk == OrderProposal.id,
            )
            .where(
                or_(broker_match, correlation_match, idempotency_match),
                OrderProposal.account_mode == account_mode,
                OrderProposal.symbol == symbol,
                OrderProposal.market == market,
            )
        )
        if order_owners_only:
            stmt = stmt.where(order_owner_clause())
        rows = list((await self._session.execute(stmt)).all())
        broker_ids = {row.id for row in rows if row.broker_match}
        correlation_ids = {row.id for row in rows if row.correlation_match}
        idempotency_ids = {row.id for row in rows if row.idempotency_match}
        evidence_sets = [
            ids for ids in (broker_ids, correlation_ids, idempotency_ids) if ids
        ]
        if not evidence_sets:
            return None
        # R1 resolving-keys intersection: absence is neutral, while every
        # present key constrains ownership.  This preserves broker attribution
        # when a content-hash correlation has legitimate sibling rungs.
        if len(broker_ids) > 1:
            raise OrderProposalError("broker_id_duplicate")
        if not broker_ids and not idempotency_ids and len(correlation_ids) > 1:
            raise OrderProposalError("content_hash_only_ambiguous")
        intersection = set.intersection(*evidence_sets)
        if not intersection:
            raise OrderProposalError("proposal_evidence_conflict")
        if len(intersection) > 1:
            raise OrderProposalError("proposal_evidence_ambiguous")
        return next(iter(intersection))

    async def record_fill_evidence_for_rung(
        self,
        *,
        rung_id: int,
        correlation_id: str | None,
        broker_order_id: str | None,
        idempotency_key: str | None = None,
        filled_qty: Decimal | None,
        terminal_state: Literal["filled", "partially_filled", "cancelled", "expired"],
        now: datetime,
        account_mode: str,
        symbol: str,
        market: str,
    ) -> OrderProposalRung | None:
        """Lock and transition the already validated exact rung, never re-pick."""
        target = (
            await self._session.execute(
                select(OrderProposal.proposal_id, OrderProposalRung.rung_index)
                .join(
                    OrderProposalRung, OrderProposalRung.proposal_pk == OrderProposal.id
                )
                .where(OrderProposalRung.id == rung_id)
            )
        ).one_or_none()
        if target is None:
            return None
        group, locked = await self._get_locked_rung(
            target.proposal_id, target.rung_index
        )
        cancel_with_fill = (
            account_mode == "upbit"
            and terminal_state == "cancelled"
            and filled_qty is not None
        )
        verified_id = await self.find_unambiguous_evidence_rung_id(
            correlation_id=correlation_id,
            broker_order_id=broker_order_id,
            idempotency_key=idempotency_key,
            account_mode=account_mode,
            symbol=symbol,
            market=market,
            order_owners_only=cancel_with_fill,
        )
        if verified_id != rung_id:
            return None
        if cancel_with_fill:
            # The sweep loads rungs before it locks them.
            await self._session.refresh(locked)
            # A cancel may only close the rung of the order it cancelled.
            own_order = (
                locked.broker_order_id == broker_order_id
                if locked.broker_order_id
                else idempotency_key is not None
                and locked.idempotency_key == idempotency_key
            )
            if not own_order:
                return None
        if sm.is_terminal(locked.state):
            if cancel_with_fill and locked.state == "cancelled":
                # A veto or cancel confirmation can close the rung before its
                # fill is projected, and no sweep revisits a terminal rung.
                if locked.filled_qty is None or (
                    Decimal(str(locked.filled_qty)) < filled_qty
                ):
                    return await self._repo.update_rung(
                        locked, filled_qty=filled_qty, updated_at=now
                    )
                return locked
            if (
                locked.state == terminal_state
                and locked.broker_order_id == broker_order_id
            ):
                return locked
            raise OrderProposalError("proposal_terminal_evidence_conflict")
        if cancel_with_fill and locked.filled_qty is not None:
            filled_qty = max(filled_qty, Decimal(str(locked.filled_qty)))
        audit: dict[str, Any] = {"updated_at": now}
        if filled_qty is not None:
            audit["filled_qty"] = filled_qty
        await self._freeze_toss_auto_submission_on_fill(
            group,
            filled_qty=filled_qty,
            now=now,
        )
        return await self._transition_locked_rung(
            group, locked, new_state=terminal_state, **audit
        )

    async def mark_needs_reconfirm(
        self, proposal_id: uuid.UUID, rung_index: int, *, now: datetime
    ) -> OrderProposalRung:
        self._require_timezone_aware(now)
        group, rung = await self._get_locked_rung(proposal_id, rung_index)
        return await self._transition_locked_rung(
            group,
            rung,
            new_state="needs_reconfirm",
            approval_revision=(rung.approval_revision or 0) + 1,
            validated_at=now,
            updated_at=now,
        )

    async def record_rejected(
        self,
        proposal_id: uuid.UUID,
        rung_index: int,
        *,
        reason: str,
        now: datetime,
    ) -> OrderProposalRung:
        self._require_timezone_aware(now)
        return await self.transition_rung(
            proposal_id,
            rung_index,
            new_state="rejected",
            void_reason=reason,
            updated_at=now,
        )

    async def sweep_local_stale(
        self,
        *,
        now: datetime,
        broker_evidence: Callable[[OrderProposalRung], str | Awaitable[str]],
    ) -> list[uuid.UUID]:
        self._require_timezone_aware(now)
        candidates = await self._repo.list_local_stale_candidates()
        swept: list[uuid.UUID] = []
        swept_set: set[uuid.UUID] = set()
        for proposal_id, candidate in candidates:
            evidence = broker_evidence(candidate)
            if inspect.isawaitable(evidence):
                evidence = await evidence
            if evidence != "no_broker_order":
                continue

            group, rung = await self._get_locked_rung(proposal_id, candidate.rung_index)
            if rung.state != "pending_approval" or rung.broker_order_id is not None:
                continue
            await self._transition_locked_rung(
                group,
                rung,
                new_state="voided_local_stale",
                void_reason="no_broker_order",
                updated_at=now,
            )
            if proposal_id not in swept_set:
                swept.append(proposal_id)
                swept_set.add(proposal_id)
        return swept

    async def list_expiry_candidates(
        self,
        *,
        now: datetime,
        lifecycle_states: frozenset[str] | None = None,
    ) -> list[tuple[OrderProposal, list[OrderProposalRung]]]:
        """Read-only preview of groups ``sweep_expired`` would act on (ROB-897).

        Used by the ``dry_run=True`` MCP tool path and by the sweep's own
        skipped-count accounting -- never mutates.
        """
        self._require_timezone_aware(now)
        candidate_ids = await self._repo.list_expiry_candidates(
            now=now, lifecycle_states=lifecycle_states
        )
        results: list[tuple[OrderProposal, list[OrderProposalRung]]] = []
        for proposal_id in candidate_ids:
            group = await self._repo.get_group_by_proposal_id(proposal_id)
            if group is None:
                continue
            results.append((group, await self._repo.list_rungs(group.id)))
        return results

    async def sweep_expired(
        self,
        *,
        now: datetime,
        lifecycle_states: frozenset[str] | None = None,
        rung_states: frozenset[str] | None = None,
        void_reason: str | None = None,
    ) -> list[ExpirySweepResult]:
        """Batch-expire every non-terminal group whose ``valid_until`` has passed.

        #1112: ``lifecycle_states``/``rung_states`` can only NARROW the sweep
        (the night sweep passes ``proposed`` and the still-awaiting-a-human
        rung states); ``rung_states`` is intersected with the voidable set, so
        no caller can widen it. ``void_reason`` is recorded on every expired
        rung so the sweep that cleared it is identifiable afterwards.

        ROB-897 cause (1) structural fix: ``expire_if_needed`` only ran from the
        Telegram approval callback, so a proposal nobody tapped stayed
        ``proposed``/``needs_reconfirm`` indefinitely once its deadline passed.
        This runs the same per-rung transition ``expire_if_needed`` does, but
        for every due group and with different failure semantics: a group with
        any rung outside ``_VOIDABLE_RUNG_STATES`` (e.g. ``submitting``,
        ``resting``, ``filled``) is *skipped*, not raised on -- a
        partially-submitted or filled proposal past its window must not be
        force-expired, and one bad group must not abort the whole sweep.
        """
        self._require_timezone_aware(now)
        expirable_rung_states = (
            _VOIDABLE_RUNG_STATES
            if rung_states is None
            else _VOIDABLE_RUNG_STATES & rung_states
        )
        rung_audit: dict[str, Any] = {}
        if void_reason is not None:
            rung_audit = {
                "void_reason": void_reason,
                "void_reason_group": classify_rung_void_reason(void_reason),
            }
        candidate_ids = await self._repo.list_expiry_candidates(
            now=now, lifecycle_states=lifecycle_states
        )
        results: list[ExpirySweepResult] = []
        for proposal_id in candidate_ids:
            group = await self._repo.get_group_by_proposal_id(
                proposal_id, for_update=True
            )
            if group is None:
                continue
            # Re-check under the row lock: a concurrent mutation (approval,
            # void, resubmit) may have moved valid_until or lifecycle_state
            # since the candidate scan above.
            if group.valid_until is None or group.valid_until > now:
                continue
            if group.lifecycle_state in _APPROVAL_TERMINAL_GROUP_STATES:
                continue
            if (
                lifecycle_states is not None
                and group.lifecycle_state not in lifecycle_states
            ):
                continue

            rungs = await self._repo.list_rungs(group.id)
            non_voidable_rung = next(
                (rung for rung in rungs if rung.state not in expirable_rung_states),
                None,
            )
            if non_voidable_rung is not None:
                logger.info(
                    "sweep_expired: skipping proposal_id=%s (rung %s in "
                    "non-voidable state %r past valid_until; not force-expired)",
                    proposal_id,
                    non_voidable_rung.rung_index,
                    non_voidable_rung.state,
                )
                continue

            expired_rungs = []
            for rung in rungs:
                sm.assert_rung_transition(rung.state, "expired")
                expired_rungs.append(
                    await self._repo.update_rung(
                        rung, state="expired", updated_at=now, **rung_audit
                    )
                )
            await self._repo.update_group(
                group,
                lifecycle_state=self._recompute_group_state(expired_rungs),
                approval_nonce=None,
            )
            source_asof = group.source_asof or {}
            results.append(
                ExpirySweepResult(
                    proposal_id=proposal_id,
                    symbol=group.symbol,
                    chat_id=source_asof.get("approval_chat_id"),
                    message_id=source_asof.get("approval_message_id"),
                )
            )
        return results

    async def list_expired_defensive_handoff(
        self, *, now: datetime, hours: int = 24, market: str | None = None
    ) -> list[ExpiredDefensiveProposal]:
        """Read-only handoff list of recently expired/voided defensive proposals.

        ROB-929: 07-15 US 방어 제안 6건이 미응답 만료되고 다음 세션이 같은 판단을
        처음부터 재구축했다 -- this surfaces exactly the loss_cut/defensive_trim
        proposals that died without a decision so a session prompt can force a
        current-price re-judgment instead of silently forgetting them. Noise
        suppression: a group already superseded, or sharing a symbol+side with
        a still-active (non-terminal) proposal, is dropped -- both mean the
        decision has already moved on and re-surfacing it would just be noise.
        """
        self._require_timezone_aware(now)
        since = now - timedelta(hours=hours)
        candidates = await self._repo.list_expired_defensive_candidates(
            since=since, market=market
        )
        eligible = [
            group for group in candidates if group.superseded_by_proposal_id is None
        ]
        active_pairs = await self._repo.list_active_symbol_sides(
            [(group.symbol, group.side) for group in eligible]
        )

        results: list[ExpiredDefensiveProposal] = []
        for group in eligible:
            if (group.symbol, group.side) in active_pairs:
                continue
            rungs = await self._repo.list_rungs(group.id)
            limit_price = next(
                (rung.limit_price for rung in rungs if rung.limit_price is not None),
                None,
            )
            results.append(
                ExpiredDefensiveProposal(
                    proposal_id=group.proposal_id,
                    symbol=group.symbol,
                    side=group.side,
                    market=group.market,
                    exit_intent=str(group.exit_intent),
                    lifecycle_state=group.lifecycle_state,
                    limit_price=(
                        Decimal(str(limit_price)) if limit_price is not None else None
                    ),
                    valid_until=group.valid_until,
                    expired_or_voided_at=group.updated_at,
                )
            )
        return results

    @staticmethod
    def _require_timezone_aware(value: datetime) -> None:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("datetime must be timezone-aware")
