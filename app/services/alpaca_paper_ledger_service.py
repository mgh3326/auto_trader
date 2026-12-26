"""Alpaca Paper execution state ledger service (ROB-84/ROB-90).

Pure record-keeping only. Must not import or call broker mutation services,
KIS, Upbit, watch alerts, order intents, or scheduler code.
All writes receive already-produced payload data and persist state only.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Any, Literal

from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.review import AlpacaPaperOrderLedger
from app.models.trading import InstrumentType
from app.schemas.preopen import (
    PreopenBriefingArtifact,
    PreopenPaperApprovalBridge,
    PreopenPaperApprovalCandidate,
)
from app.services.alpaca_paper_account_modes import (
    ALPACA_PAPER_ACCOUNT_MODE,
    ALPACA_PAPER_CRYPTO_ACCOUNT_MODE,
    normalize_alpaca_paper_account_mode,
)
from app.services.alpaca_paper_crypto_fee_evidence import (
    REASON_COVERAGE,
    REASON_CURRENCY,
    REASON_EXCEEDS,
    REASON_FILL_SET,
    REASON_MISSING,
    REASON_NO_ORDER,
    REASON_PENDING,
    REASON_UNATTRIBUTABLE,
    REASON_UNREADABLE,
    RETIRED_FEE_REASONS,
    base_asset,
)
from app.services.orb_paper_order_ids import ORB_ORDER_ID_PATTERN, orb_client_order_id

# ---------------------------------------------------------------------------
OrbNoOrderReason = Literal[
    "orb_send_window_elapsed",
    "orb_broker_validation_rejected",
    "orb_pre_send_report_failed",
]
ORB_NO_ORDER_REASONS = (
    "orb_send_window_elapsed",
    "orb_broker_validation_rejected",
    "orb_pre_send_report_failed",
)


# ROB-90 canonical lifecycle state constants
# ---------------------------------------------------------------------------
LIFECYCLE_PLANNED = "planned"
LIFECYCLE_PREVIEWED = "previewed"
LIFECYCLE_VALIDATED = "validated"
LIFECYCLE_SUBMITTED = "submitted"
LIFECYCLE_FILLED = "filled"
LIFECYCLE_POSITION_RECONCILED = "position_reconciled"
LIFECYCLE_SELL_VALIDATED = "sell_validated"
LIFECYCLE_CLOSED = "closed"
LIFECYCLE_FINAL_RECONCILED = "final_reconciled"
LIFECYCLE_ANOMALY = "anomaly"
LIFECYCLE_STALE_PREVIEW_CLEANUP_REQUIRED = "stale_preview_cleanup_required"
LIFECYCLE_CANCELED = "canceled"

CANONICAL_LIFECYCLE_STATES: frozenset[str] = frozenset(
    {
        LIFECYCLE_PLANNED,
        LIFECYCLE_PREVIEWED,
        LIFECYCLE_VALIDATED,
        LIFECYCLE_SUBMITTED,
        LIFECYCLE_FILLED,
        LIFECYCLE_POSITION_RECONCILED,
        LIFECYCLE_SELL_VALIDATED,
        LIFECYCLE_CLOSED,
        LIFECYCLE_FINAL_RECONCILED,
        LIFECYCLE_ANOMALY,
        LIFECYCLE_STALE_PREVIEW_CLEANUP_REQUIRED,
        LIFECYCLE_CANCELED,
    }
)

# ROB-91: post-submit executed states used for idempotency checks.
# Excludes pre-submit (planned/previewed/validated) and anomaly.
# ROB-920: Include canceled.
EXECUTED_LIFECYCLE_STATES: frozenset[str] = frozenset(
    {
        LIFECYCLE_SUBMITTED,
        LIFECYCLE_FILLED,
        LIFECYCLE_POSITION_RECONCILED,
        LIFECYCLE_SELL_VALIDATED,
        LIFECYCLE_CLOSED,
        LIFECYCLE_FINAL_RECONCILED,
        LIFECYCLE_CANCELED,
    }
)

# ROB-90 record_kind constants
RECORD_KIND_PLAN = "plan"
RECORD_KIND_PREVIEW = "preview"
RECORD_KIND_VALIDATION_ATTEMPT = "validation_attempt"
RECORD_KIND_EXECUTION = "execution"
RECORD_KIND_RECONCILE = "reconcile"
RECORD_KIND_ANOMALY = "anomaly"

# hk 6890: which orders can carry a fee, and the reasons a fee is still unknown.
# A final reconcile flips the execution row to ``reconcile``; both are orders.
CRYPTO_FEE_RECORD_KINDS = (RECORD_KIND_EXECUTION, RECORD_KIND_RECONCILE)
#: Statuses after which the broker adds no fill.
CRYPTO_FEE_ORDER_STATUSES = ("filled", "canceled", "expired")
CRYPTO_FEE_PENDING_REASONS = frozenset(
    {
        REASON_NO_ORDER,
        REASON_CURRENCY,
        REASON_FILL_SET,
        REASON_UNATTRIBUTABLE,
        REASON_PENDING,
        REASON_MISSING,
        REASON_UNREADABLE,
        REASON_COVERAGE,
        REASON_EXCEEDS,
    }
)
CRYPTO_FEE_RETIRED_REASONS = RETIRED_FEE_REASONS

# ROB-954: retrospective-terminal outcomes. ``terminalized_at`` is stamped only
# on the first transition from outside this set into it. Downstream terminal to
# terminal transitions (for example anomaly -> canceled or filled -> closed)
# preserve the original timestamp.
TERMINAL_LIFECYCLE_STATES: frozenset[str] = frozenset(
    {
        LIFECYCLE_FILLED,
        LIFECYCLE_POSITION_RECONCILED,
        LIFECYCLE_CLOSED,
        LIFECYCLE_FINAL_RECONCILED,
        LIFECYCLE_CANCELED,
        LIFECYCLE_ANOMALY,
    }
)

# ROB-953: states a reconcile pass never re-opens as a *booking candidate*.
# The candidate terminal set and retrospective terminal set intentionally match.
RECONCILE_TERMINAL_LIFECYCLE_STATES = TERMINAL_LIFECYCLE_STATES

# ROB-953: states from which a status write must never resurrect a row. Only
# *completed* downstream states qualify — position/close/final bookkeeping has
# already consumed the row, so re-deriving a state from a late broker read would
# corrupt it.
#
# Deliberately EXCLUDES anomaly/canceled/filled: those are terminal outcomes but
# remain legitimately re-transitionable (anomaly -> canceled once cancel evidence
# lands, filled -> anomaly on contradicting evidence). An earlier revision of
# this PR guarded on the full terminal set and silently broke anomaly -> canceled.
RECONCILE_IMMUTABLE_LIFECYCLE_STATES: frozenset[str] = frozenset(
    {
        LIFECYCLE_POSITION_RECONCILED,
        LIFECYCLE_CLOSED,
        LIFECYCLE_FINAL_RECONCILED,
    }
)

# ---------------------------------------------------------------------------
# Sensitive key patterns — redact before any JSON persistence
# ---------------------------------------------------------------------------
_SENSITIVE_KEY_RE = re.compile(
    r"(api[_-]?key|secret|authorization|token|account[_-]?no|"
    r"account[_-]?number|account[_-]?id|account[_-]?identifier|"
    r"email|passwd|password|credential)",
    re.IGNORECASE,
)


_SENSITIVE_TEXT_VALUE_RE = re.compile(
    r"(?P<prefix>\b(api[_-]?key|secret|token|account[_-]?no|"
    r"account[_-]?number|account[_-]?id|account[_-]?identifier|"
    r"email|passwd|password|credential)\b\s*[:=]\s*)"
    r"(?P<value>[^\s,;]+)",
    re.IGNORECASE,
)
_AUTHORIZATION_TEXT_VALUE_RE = re.compile(
    r"(?P<prefix>\b(authorization|bearer)\b\s*[:=]?\s*)"
    r"(?P<value>(?:bearer\s+)?\S+)",
    re.IGNORECASE,
)
_JSON_SENSITIVE_RE = re.compile(
    r"(?P<prefix>\"(?:api[_-]?key|secret|token|account[_-]?no|"
    r"account[_-]?number|account[_-]?id|account[_-]?identifier|"
    r"email|passwd|password|credential)\"\s*:\s*\")"
    r"(?P<value>[^\"]*)"
    r"(?P<suffix>\")",
    re.IGNORECASE,
)


def _redact_sensitive_keys(payload: Any) -> Any:
    """Recursively redact sensitive keys from dicts/lists before persistence."""
    if isinstance(payload, dict):
        return {
            k: "[REDACTED]"
            if _SENSITIVE_KEY_RE.search(str(k))
            else _redact_sensitive_keys(v)
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [_redact_sensitive_keys(item) for item in payload]
    if isinstance(payload, str):
        return _redact_sensitive_text(payload)
    return payload


def _redact_sensitive_text(text: str | None) -> str | None:
    """Redact key=value/key: value secrets from operator narrative text."""
    if text is None:
        return None
    redacted = _AUTHORIZATION_TEXT_VALUE_RE.sub(r"\g<prefix>[REDACTED]", text)
    redacted = _JSON_SENSITIVE_RE.sub(r"\g<prefix>[REDACTED]\g<suffix>", redacted)
    return _SENSITIVE_TEXT_VALUE_RE.sub(r"\g<prefix>[REDACTED]", redacted)


# ---------------------------------------------------------------------------
# Lifecycle state derivation from broker order status (ROB-90 canonical)
# ---------------------------------------------------------------------------
_OPEN_STATUSES = frozenset(
    {
        "new",
        "accepted",
        "pending_new",
        "accepted_for_bidding",
        "held",
        "done_for_day",
        "pending_cancel",
        "pending_replace",
        "replaced",
        "stopped",
        "calculated",
    }
)
_ANOMALY_STATUSES = frozenset({"rejected", "expired", "suspended"})
KNOWN_OPEN_BROKER_STATUSES = frozenset({*_OPEN_STATUSES, "partially_filled"})
KNOWN_TERMINAL_BROKER_STATUSES = frozenset({*_ANOMALY_STATUSES, "filled", "canceled"})
_KNOWN_BROKER_STATUSES = KNOWN_OPEN_BROKER_STATUSES | KNOWN_TERMINAL_BROKER_STATUSES


def normalize_known_broker_order_status(value: Any) -> str | None:
    """Return a normalized Alpaca status only when its semantics are known.

    Unknown, blank, and non-string provider values are not terminal evidence and
    must never release an open sell reservation.
    """
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in _KNOWN_BROKER_STATUSES else None


def _derive_lifecycle_state(
    order_status: Any,
    filled_qty: Decimal | float | None = None,
    has_cancel_evidence: bool = False,
) -> str:
    """Map broker order_status to ROB-90 canonical lifecycle state.

    Mapping:
    - filled → filled
    - partially_filled → submitted (broker status preserved in order_status)
    - open statuses (new/accepted/…) → submitted
    - open status with filled_qty > 0 → anomaly
    - canceled with cancel evidence → canceled (ROB-920)
    - canceled without cancel evidence → anomaly
    - rejected/expired/suspended/unknown → anomaly
    """
    if not isinstance(order_status, str):
        return LIFECYCLE_ANOMALY
    status = order_status.lower()
    if status == "filled":
        return LIFECYCLE_FILLED
    if status == "partially_filled":
        return LIFECYCLE_SUBMITTED
    if status in _OPEN_STATUSES:
        if filled_qty is not None:
            # Exact decimal comparison: crypto fills carry 9 decimals, and a
            # float round-trip here would be the only float on the ledger path.
            try:
                qty = Decimal(str(filled_qty))
            except (ArithmeticError, TypeError, ValueError):
                qty = Decimal(0)
            if not qty.is_nan() and qty > 0:
                return LIFECYCLE_ANOMALY
        return LIFECYCLE_SUBMITTED
    if status == "canceled":
        if has_cancel_evidence:
            return LIFECYCLE_CANCELED
        return LIFECYCLE_ANOMALY
    if status in _ANOMALY_STATUSES:
        return LIFECYCLE_ANOMALY
    return LIFECYCLE_ANOMALY


# ROB-953: public handle on the canonical mapping. The reconcile service derives
# the state it reports from this exact function, so a reported action can never
# diverge from what ``record_status`` persists.
derive_lifecycle_state = _derive_lifecycle_state


# ---------------------------------------------------------------------------
# ApprovalProvenance dataclass
# ---------------------------------------------------------------------------
@dataclass
class ApprovalProvenance:
    """Provenance metadata merged into a ledger row's insert values.

    ROB-1152: ``execution_asset_class`` is intentionally NOT a field here.
    Every caller of ``claim_submit``/``reserve_sell_and_claim``/``record_preview``
    already carries ``execution_asset_class`` as a required first-class keyword
    argument; those functions previously spread this dataclass's dict LAST,
    so a default ``ApprovalProvenance()`` (all fields ``None``) silently
    overwrote the caller's explicit ``execution_asset_class`` with ``NULL`` on
    every insert. Keep asset-class provenance out of this dataclass so the
    explicit parameter is always the single source of truth.
    """

    candidate_uuid: uuid.UUID | None = None
    signal_symbol: str | None = None
    signal_venue: str | None = None
    strategy_key: str | None = None
    workflow_stage: str | None = None
    purpose: str | None = None
    briefing_artifact_run_uuid: uuid.UUID | None = None
    briefing_artifact_status: str | None = None
    qa_evaluator_status: str | None = None
    approval_bridge_generated_at: datetime | None = None
    approval_bridge_status: str | None = None


def from_approval_bridge(
    bridge: PreopenPaperApprovalBridge,
    candidate: PreopenPaperApprovalCandidate,
    briefing_artifact: PreopenBriefingArtifact | None = None,
    qa_evaluator_status: str | None = None,
) -> ApprovalProvenance:
    """Build ApprovalProvenance from approval bridge/candidate objects.

    Tolerates missing briefing_artifact and qa_evaluator_status.
    """
    briefing_run_uuid: uuid.UUID | None = None
    briefing_status: str | None = None
    if briefing_artifact is not None:
        if briefing_artifact.run_uuid is not None:
            briefing_run_uuid = briefing_artifact.run_uuid
        briefing_status = briefing_artifact.status

    return ApprovalProvenance(
        candidate_uuid=candidate.candidate_uuid,
        signal_symbol=candidate.signal_symbol,
        signal_venue=candidate.signal_venue,
        workflow_stage=candidate.workflow_stage,
        purpose=candidate.purpose,
        briefing_artifact_run_uuid=briefing_run_uuid,
        briefing_artifact_status=briefing_status,
        qa_evaluator_status=qa_evaluator_status,
        approval_bridge_generated_at=bridge.generated_at,
        approval_bridge_status=bridge.status,
    )


# ---------------------------------------------------------------------------
# ROB-842: atomic submit-claim support
# ---------------------------------------------------------------------------
@dataclass
class SubmitClaim:
    """Result of an atomic submit claim on the existing execution unique slot.

    won:  True if this caller inserted the execution claim row (owns the broker
          POST); False if a concurrent/sequential caller already claimed it.
    row:  the execution/lifecycle row for the client_order_id (winner's fresh claim
          row, or the row a losing caller must inspect for replay vs in-flight).
    """

    won: bool
    row: AlpacaPaperOrderLedger | None


@dataclass(frozen=True)
class OrbTerminalEntry:
    """Identity-checked terminal broker evidence for one ORB entry."""

    session: date
    broker_order_id: str
    status: str
    filled_qty: Decimal


@dataclass
class SellReservationClaim:
    """Result of an advisory-locked sell reservation + atomic claim.

    won:          True if this caller inserted the execution claim row.
    insufficient: True if the requested qty exceeds the reservation-adjusted
                  available position (no claim attempted); ``available`` is set.
    available:    conservative min of broker qty_available and position qty minus
                  already-reserved open sell qty (Decimal).
    row:          the execution row for the client_order_id (for replay lookups).
    source_reason_code: Stable source-authority rejection, when the exact BUY
                  cannot back this claim. ``None`` means source authority passed
                  (or this is a legacy/manual claim without an exact source).
    source_available: Remaining quantity attributable to the exact source BUY.
    """

    won: bool
    insufficient: bool
    available: Decimal | None
    row: AlpacaPaperOrderLedger | None
    source_reason_code: str | None = None
    source_available: Decimal | None = None


@dataclass(frozen=True)
class StatusWriteResult:
    """Fresh execution row plus the conditional UPDATE outcome."""

    applied: bool
    row: AlpacaPaperOrderLedger


def is_inflight_execution(row: Any) -> bool:
    """True when an execution row is a claimed-but-not-yet-recorded submit.

    The winner inserts an execution row with ``submitted_at``/``broker_order_id``
    NULL, then fills them in ``record_submit`` after the broker responds. An
    execution row still missing both markers therefore denotes an in-flight (or
    crashed-mid-flight) submit that must not be re-POSTed.
    """
    if row is None:
        return False
    if str(_get_attr(row, "record_kind") or "") != RECORD_KIND_EXECUTION:
        return False
    return (
        _get_attr(row, "error_summary") not in ORB_NO_ORDER_REASONS
        and _get_attr(row, "submitted_at") is None
        and _get_attr(row, "broker_order_id") is None
    )


def _require_ledger_decimal(value: Any, name: str) -> None:
    """A positive finite Decimal that ``Numeric(38, 18)`` stores unrounded."""
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or value <= 0
        or value.as_tuple().exponent < -18
        or value.adjusted() >= 20
    ):
        raise ValueError(f"{name} must be a positive Decimal the ledger holds exactly")


def _get_attr(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _initial_terminalized_at(lifecycle_state: str) -> Any | None:
    """Database timestamp for a row inserted directly into a terminal state."""
    return func.now() if lifecycle_state in TERMINAL_LIFECYCLE_STATES else None


def _terminal_transition_timestamp(lifecycle_state: str) -> Any:
    """Stamp only a live-row non-terminal -> terminal transition.

    The CASE is evaluated by PostgreSQL against the row version being updated,
    not against a possibly stale ORM read. Checking both the current lifecycle
    and the nullable timestamp preserves the first transition under retries and
    concurrent terminal writes. A legacy terminal row with NULL stays NULL on a
    repeated terminal write and continues through the scanner's stable fallback.
    """
    if lifecycle_state not in TERMINAL_LIFECYCLE_STATES:
        return AlpacaPaperOrderLedger.terminalized_at
    return case(
        (
            and_(
                AlpacaPaperOrderLedger.terminalized_at.is_(None),
                AlpacaPaperOrderLedger.lifecycle_state.not_in(
                    TERMINAL_LIFECYCLE_STATES
                ),
            ),
            func.now(),
        ),
        else_=AlpacaPaperOrderLedger.terminalized_at,
    )


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class LedgerNotFoundError(Exception):
    """Raised when a ledger row with the given client_order_id does not exist."""


# ---------------------------------------------------------------------------
# AlpacaPaperLedgerService
# ---------------------------------------------------------------------------
class AlpacaPaperLedgerService:
    """Pure record-keeping service for Alpaca Paper order lifecycle.

    No broker calls. Receives already-produced payload data.
    All sensitive keys in JSONB payloads are redacted before persistence.
    """

    def __init__(
        self,
        db: AsyncSession,
        account_mode: str = ALPACA_PAPER_ACCOUNT_MODE,
    ) -> None:
        self._db = db
        self._account_mode = normalize_alpaca_paper_account_mode(account_mode)

    @property
    def session(self) -> AsyncSession:
        """Underlying async session (used to force a fresh READ COMMITTED snapshot)."""
        return self._db

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------

    async def get_by_client_order_id(
        self, client_order_id: str
    ) -> AlpacaPaperOrderLedger | None:
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.client_order_id == client_order_id,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.desc(),
                AlpacaPaperOrderLedger.id.desc(),
            )
            .limit(1)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_id(self, ledger_id: int) -> AlpacaPaperOrderLedger | None:
        stmt = select(AlpacaPaperOrderLedger).where(
            AlpacaPaperOrderLedger.id == ledger_id,
            AlpacaPaperOrderLedger.account_mode == self._account_mode,
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_recent(
        self,
        limit: int = 50,
        lifecycle_state: str | None = None,
    ) -> list[AlpacaPaperOrderLedger]:
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.account_mode == self._account_mode)
            .order_by(AlpacaPaperOrderLedger.created_at.desc())
        )
        if lifecycle_state is not None:
            stmt = stmt.where(AlpacaPaperOrderLedger.lifecycle_state == lifecycle_state)
        stmt = stmt.limit(limit)
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def list_reconcile_candidates(
        self,
        limit: int = 100,
        symbol: str | None = None,
    ) -> list[AlpacaPaperOrderLedger]:
        """Execution rows still eligible for fill booking, newest first.

        ROB-953: eligibility (``record_kind``, non-terminal lifecycle, optional
        symbol) is filtered in SQL *before* ``limit``. Selecting the newest N rows
        first and filtering afterwards made an older open execution unrecoverable
        as soon as N newer preview/terminal rows existed.
        """
        conditions: list[Any] = [
            AlpacaPaperOrderLedger.account_mode == self._account_mode,
            AlpacaPaperOrderLedger.record_kind == RECORD_KIND_EXECUTION,
            AlpacaPaperOrderLedger.lifecycle_state.not_in(
                RECONCILE_TERMINAL_LIFECYCLE_STATES
            ),
        ]
        if symbol is not None:
            conditions.append(AlpacaPaperOrderLedger.execution_symbol == symbol)
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(*conditions)
            .order_by(
                AlpacaPaperOrderLedger.created_at.desc(),
                AlpacaPaperOrderLedger.id.desc(),
            )
            .limit(limit)
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # hk 6890: Alpaca paper crypto fees
    # ------------------------------------------------------------------

    def _require_crypto_account(self) -> None:
        if self._account_mode != ALPACA_PAPER_CRYPTO_ACCOUNT_MODE:
            raise ValueError("crypto fees belong to the alpaca_paper_crypto account")

    async def list_crypto_fee_candidates(
        self,
        *,
        after_id: int = 0,
        limit: int = 100,
        client_order_id: str | None = None,
    ) -> list[AlpacaPaperOrderLedger]:
        """Filled, finished crypto orders without a booked fee, in ``id`` order.

        ``after_id`` is a keyset cursor: an order that stays unresolved does not
        hold back the ones after it.
        """
        self._require_crypto_account()
        conditions: list[Any] = [
            AlpacaPaperOrderLedger.account_mode == self._account_mode,
            AlpacaPaperOrderLedger.record_kind.in_(CRYPTO_FEE_RECORD_KINDS),
            AlpacaPaperOrderLedger.side.in_(("buy", "sell")),
            AlpacaPaperOrderLedger.order_status.in_(CRYPTO_FEE_ORDER_STATUSES),
            AlpacaPaperOrderLedger.filled_qty > 0,
            AlpacaPaperOrderLedger.fee_amount.is_(None),
            AlpacaPaperOrderLedger.id > after_id,
        ]
        if client_order_id is None:
            conditions.append(
                or_(
                    AlpacaPaperOrderLedger.fee_evidence_reason.is_(None),
                    AlpacaPaperOrderLedger.fee_evidence_reason.notin_(
                        CRYPTO_FEE_RETIRED_REASONS
                    ),
                )
            )
        if client_order_id is not None:
            conditions.append(AlpacaPaperOrderLedger.client_order_id == client_order_id)
        result = await self._db.execute(
            select(AlpacaPaperOrderLedger)
            .where(*conditions)
            .order_by(AlpacaPaperOrderLedger.id.asc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_crypto_fee_orders_by_broker_order_id(
        self, broker_order_ids: set[str]
    ) -> dict[str, int]:
        """Count every ledger row per broker id, including retired and booked rows."""
        self._require_crypto_account()
        order_ids = sorted({order_id for order_id in broker_order_ids if order_id})
        if not order_ids:
            return {}
        result = await self._db.execute(
            select(
                AlpacaPaperOrderLedger.broker_order_id,
                func.count(AlpacaPaperOrderLedger.id),
            )
            .where(
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
                AlpacaPaperOrderLedger.broker_order_id.in_(order_ids),
            )
            .group_by(AlpacaPaperOrderLedger.broker_order_id)
        )
        return {order_id: int(count) for order_id, count in result.all()}

    def _unbooked_fee_snapshot(
        self,
        broker_order_id: str | None,
        filled_qty: Decimal,
    ) -> list[Any]:
        """A row still as the evidence saw it, and still without a fee."""
        return [
            AlpacaPaperOrderLedger.account_mode == self._account_mode,
            AlpacaPaperOrderLedger.record_kind.in_(CRYPTO_FEE_RECORD_KINDS),
            AlpacaPaperOrderLedger.order_status.in_(CRYPTO_FEE_ORDER_STATUSES),
            AlpacaPaperOrderLedger.broker_order_id.is_(None)
            if broker_order_id is None
            else AlpacaPaperOrderLedger.broker_order_id == broker_order_id,
            AlpacaPaperOrderLedger.filled_qty == filled_qty,
            AlpacaPaperOrderLedger.fee_amount.is_(None),
        ]

    async def _crypto_fee_row(self, ledger_id: int) -> AlpacaPaperOrderLedger:
        result = await self._db.execute(
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.id == ledger_id,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
            )
            .execution_options(populate_existing=True)
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise LedgerNotFoundError(f"No ledger row with id={ledger_id}")
        return row

    async def record_crypto_fee(
        self,
        ledger_id: int,
        *,
        broker_order_id: str,
        filled_qty: Decimal,
        fee_amount: Decimal,
        fee_currency: str,
        net_received_qty: Decimal | None,
    ) -> str:
        """Book a proven fee once. A booked fee is never rewritten.

        Returns ``booked``, ``already_booked`` (same values), ``booked_fee_kept``
        (different values; nothing written) or ``stale_snapshot`` (the row no
        longer matches the evidence; nothing written).
        """
        self._require_crypto_account()
        if not broker_order_id:
            raise ValueError("a booked fee needs the broker order id")
        _require_ledger_decimal(filled_qty, "filled_qty")
        _require_ledger_decimal(fee_amount, "fee_amount")
        row = await self._crypto_fee_row(ledger_id)
        base = base_asset(row.execution_symbol)
        if row.side == "buy":
            _require_ledger_decimal(net_received_qty, "net_received_qty")
            with localcontext() as context:
                context.prec = 80
                expected_net = filled_qty - fee_amount
            if fee_currency != base or net_received_qty != expected_net:
                raise ValueError("a buy fee is in the base asset and reduces receipt")
        elif row.side == "sell":
            if fee_currency != "USD" or base is None or net_received_qty is not None:
                raise ValueError("a sell fee is in USD and has no received quantity")
        else:
            raise ValueError("unknown ledger side")

        sibling = aliased(AlpacaPaperOrderLedger)
        result = await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.id == ledger_id,
                *self._unbooked_fee_snapshot(broker_order_id, filled_qty),
                # One broker order's fee is booked on one ledger row only.
                ~select(sibling.id)
                .where(
                    sibling.account_mode == self._account_mode,
                    sibling.broker_order_id == broker_order_id,
                    sibling.id != ledger_id,
                    sibling.fee_amount.is_not(None),
                )
                .exists(),
            )
            .values(
                fee_amount=fee_amount,
                fee_currency=fee_currency,
                net_received_qty=net_received_qty,
                fee_evidence_reason=None,
            )
        )
        if result.rowcount:
            await self._db.commit()
            return "booked"
        current = await self._crypto_fee_row(ledger_id)
        # Read the row before the rollback expires it.
        if current.fee_amount is None:
            outcome = "stale_snapshot"
        elif (
            Decimal(str(current.fee_amount)) == fee_amount
            and current.fee_currency == fee_currency
            and current.net_received_qty == net_received_qty
        ):
            outcome = "already_booked"
        else:
            outcome = "booked_fee_kept"
        await self._db.rollback()
        return outcome

    async def record_crypto_fee_pending(
        self,
        ledger_id: int,
        *,
        broker_order_id: str | None,
        filled_qty: Decimal,
        reason: str,
    ) -> str:
        """Record why a fee is still unbooked, without touching any fee value.

        Returns ``pending_recorded`` or ``unchanged`` (same reason already
        stored, a fee was booked meanwhile, or the row changed).
        """
        self._require_crypto_account()
        if reason not in CRYPTO_FEE_PENDING_REASONS:
            raise ValueError("unknown crypto fee reason")
        result = await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.id == ledger_id,
                *self._unbooked_fee_snapshot(broker_order_id, filled_qty),
                AlpacaPaperOrderLedger.fee_evidence_reason.is_distinct_from(reason),
            )
            .values(fee_evidence_reason=reason)
        )
        if not result.rowcount:
            await self._db.rollback()
            return "unchanged"
        await self._db.commit()
        return "pending_recorded"

    async def list_by_correlation_id(
        self,
        lifecycle_correlation_id: str,
    ) -> list[AlpacaPaperOrderLedger]:
        """Return all ledger rows sharing a lifecycle_correlation_id, ordered by created_at, id."""
        if not lifecycle_correlation_id or not lifecycle_correlation_id.strip():
            raise ValueError("lifecycle_correlation_id must not be empty")
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.lifecycle_correlation_id
                == lifecycle_correlation_id,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.asc(),
                AlpacaPaperOrderLedger.id.asc(),
            )
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def list_by_candidate_uuid(
        self,
        candidate_uuid: uuid.UUID,
    ) -> list[AlpacaPaperOrderLedger]:
        """Return all ledger rows for a candidate UUID, ordered by created_at, id."""
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.candidate_uuid == candidate_uuid,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.asc(),
                AlpacaPaperOrderLedger.id.asc(),
            )
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def list_by_briefing_artifact_run_uuid(
        self,
        briefing_artifact_run_uuid: uuid.UUID,
    ) -> list[AlpacaPaperOrderLedger]:
        """Return all ledger rows for a briefing artifact UUID, ordered by created_at, id."""
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.briefing_artifact_run_uuid
                == briefing_artifact_run_uuid,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.asc(),
                AlpacaPaperOrderLedger.id.asc(),
            )
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def find_executed_by_client_order_id(
        self,
        client_order_id: str,
    ) -> AlpacaPaperOrderLedger | None:
        """Return the execution row for client_order_id if it is in an executed lifecycle state.

        Returns None if the row does not exist or is in a pre-submit / preview-only state.
        Filters to record_kind='execution' and lifecycle_state in EXECUTED_LIFECYCLE_STATES.
        """
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.client_order_id == client_order_id,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
                AlpacaPaperOrderLedger.record_kind == RECORD_KIND_EXECUTION,
                AlpacaPaperOrderLedger.lifecycle_state.in_(EXECUTED_LIFECYCLE_STATES),
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.desc(),
                AlpacaPaperOrderLedger.id.desc(),
            )
            .limit(1)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # ROB-842: atomic submit claim
    # ------------------------------------------------------------------

    async def claim_submit(
        self,
        *,
        client_order_id: str,
        lifecycle_correlation_id: str | None = None,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None = None,
        instrument_type: InstrumentType,
        side: str,
        order_type: str = "limit",
        time_in_force: str | None = None,
        requested_qty: Decimal | float | None = None,
        requested_notional: Decimal | float | None = None,
        requested_price: Decimal | float | None = None,
        currency: str = "USD",
        preview_payload: dict[str, Any] | None = None,
        provenance: ApprovalProvenance | None = None,
    ) -> SubmitClaim:
        """Atomically claim submit ownership for ``client_order_id``.

        Inserts the single execution row for this order (record_kind='execution',
        lifecycle_state='submitted', broker_order_id/submitted_at NULL) using
        ``INSERT ... ON CONFLICT DO NOTHING RETURNING id`` against the existing
        partial-unique execution slot. The winner is whichever caller inserts the
        row; every other concurrent/sequential caller conflicts and observes
        ``won=False``. No new table/column/index is introduced — this reuses the
        ROB-90 ``(client_order_id, record_kind)`` unique slot that
        ``record_submit`` later updates in place.
        """
        if not client_order_id or not client_order_id.strip():
            raise ValueError("client_order_id must not be empty")

        prov = provenance or ApprovalProvenance()
        correlation_id = lifecycle_correlation_id or client_order_id
        sanitized_preview = (
            _redact_sensitive_keys(preview_payload) if preview_payload else None
        )

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": correlation_id,
            "record_kind": RECORD_KIND_EXECUTION,
            "broker": "alpaca",
            "account_mode": self._account_mode,
            "lifecycle_state": LIFECYCLE_SUBMITTED,
            "execution_symbol": execution_symbol,
            "execution_venue": execution_venue,
            "execution_asset_class": execution_asset_class,
            "instrument_type": instrument_type,
            "side": side,
            "order_type": order_type,
            "time_in_force": time_in_force,
            "requested_qty": requested_qty,
            "requested_notional": requested_notional,
            "requested_price": requested_price,
            "currency": currency,
            "preview_payload": sanitized_preview,
            # In-flight markers: intentionally NULL until record_submit fills them.
            "broker_order_id": None,
            "submitted_at": None,
            "confirm_flag": True,
            **self._build_provenance_values(prov),
        }

        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["client_order_id", "record_kind"],
                index_where=text("validation_attempt_no IS NULL"),
            )
            .returning(AlpacaPaperOrderLedger.id)
        )
        result = await self._db.execute(stmt)
        inserted_id = result.scalar_one_or_none()
        await self._db.commit()

        # Re-read from the committed state so a losing caller sees the winner's row.
        self._db.expire_all()
        row = await self._find_execution_row(client_order_id)
        return SubmitClaim(won=inserted_id is not None, row=row)

    async def reserve_sell_and_claim(
        self,
        *,
        client_order_id: str,
        lifecycle_correlation_id: str | None = None,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None = None,
        instrument_type: InstrumentType,
        account_mode: str | None = None,
        requested_qty: Decimal,
        position_qty: Decimal,
        position_available: Decimal,
        order_type: str = "limit",
        time_in_force: str | None = None,
        requested_price: Decimal | float | None = None,
        currency: str = "USD",
        preview_payload: dict[str, Any] | None = None,
        source_client_order_id: str | None = None,
        orb_terminal_entry: OrbTerminalEntry | None = None,
        provenance: ApprovalProvenance | None = None,
    ) -> SellReservationClaim:
        """Atomically reserve sellable qty and claim the submit under one lock.

        Serializes concurrent sells for the same ``(account_mode, execution_symbol)``
        across sessions/processes via a transaction-scoped PostgreSQL advisory lock,
        so two *different* sell intents cannot each read the full position and both
        POST. Within the lock: available = position_qty − Σ(open sell requested_qty
        already reserved for this symbol/account), bounded again by the broker's
        qty_available, and only if the request fits inserts the execution claim row
        (ON CONFLICT DO NOTHING). The claim stores its position baseline in the
        existing position_snapshot JSONB and counts as a reservation for the next
        caller. No new schema.
        """
        if not client_order_id or not client_order_id.strip():
            raise ValueError("client_order_id must not be empty")
        selected_account_mode = normalize_alpaca_paper_account_mode(
            account_mode or self._account_mode
        )
        if selected_account_mode != self._account_mode:
            raise ValueError(
                "sell reservation account_mode does not match ledger account_mode"
            )

        prov = provenance or ApprovalProvenance()
        correlation_id = lifecycle_correlation_id or client_order_id
        exact_source_id = (source_client_order_id or "").strip() or None
        if orb_terminal_entry is not None and exact_source_id is None:
            raise ValueError("ORB terminal evidence requires the canonical source ID")
        await self.acquire_sell_reservation_lock(
            account_mode=selected_account_mode, execution_symbol=execution_symbol
        )

        source_available: Decimal | None = None
        if exact_source_id is not None:
            source = await self._find_execution_row(exact_source_id, for_update=True)
            source_filled = self._validated_source_filled_qty(
                source,
                account_mode=selected_account_mode,
                execution_symbol=execution_symbol,
                execution_venue=execution_venue,
                execution_asset_class=execution_asset_class,
                instrument_type=instrument_type,
            )
            if orb_terminal_entry is not None:
                source_filled = self._validated_orb_terminal_entry(
                    source,
                    evidence=orb_terminal_entry,
                    exit_id=client_order_id,
                    symbol=execution_symbol,
                    requested_qty=requested_qty,
                )
            if source_filled is None:
                return await self._reject_source_claim(
                    client_order_id,
                    reason_code="source_authority_unavailable",
                    source_available=None,
                )

            source_sells_stmt = select(AlpacaPaperOrderLedger).where(
                AlpacaPaperOrderLedger.record_kind.in_(
                    (RECORD_KIND_EXECUTION, RECORD_KIND_RECONCILE)
                    if re.fullmatch(ORB_ORDER_ID_PATTERN, exact_source_id)
                    else (RECORD_KIND_EXECUTION,)
                ),
                AlpacaPaperOrderLedger.side == "sell",
                AlpacaPaperOrderLedger.account_mode == selected_account_mode,
                AlpacaPaperOrderLedger.execution_symbol == execution_symbol,
                AlpacaPaperOrderLedger.client_order_id != client_order_id,
                AlpacaPaperOrderLedger.preview_payload[
                    "source_buy_client_order_id"
                ].astext
                == exact_source_id,
            )
            source_sells = list(
                (await self._db.execute(source_sells_stmt)).scalars().all()
            )
            source_consumed = sum(
                (
                    self._source_consumption_qty(row, source_filled=source_filled)
                    for row in source_sells
                ),
                start=Decimal("0"),
            )
            source_available = max(source_filled - source_consumed, Decimal("0"))
            if requested_qty > source_available:
                return await self._reject_source_claim(
                    client_order_id,
                    reason_code="qty_exceeds_source_available",
                    source_available=source_available,
                )

        # Only OPEN sells still consume sellable qty: a `filled` sell has already
        # reduced the live position, and a canceled (`cancel_status` set) or
        # `anomaly`/terminal sell releases its hold. Subtracting a filled sell would
        # double-count it against the (already-reduced) live position.
        reserved_stmt = select(
            func.coalesce(func.sum(AlpacaPaperOrderLedger.requested_qty), 0)
        ).where(
            AlpacaPaperOrderLedger.record_kind == RECORD_KIND_EXECUTION,
            AlpacaPaperOrderLedger.side == "sell",
            AlpacaPaperOrderLedger.execution_symbol == execution_symbol,
            AlpacaPaperOrderLedger.account_mode == selected_account_mode,
            AlpacaPaperOrderLedger.lifecycle_state == LIFECYCLE_SUBMITTED,
            AlpacaPaperOrderLedger.cancel_status.is_(None),
            AlpacaPaperOrderLedger.client_order_id != client_order_id,
        )
        reserved_raw = (await self._db.execute(reserved_stmt)).scalar_one()
        reserved = Decimal(str(reserved_raw or 0))
        available = min(
            Decimal(str(position_qty)) - reserved,
            Decimal(str(position_available)),
        )

        if requested_qty > available:
            # No write yet — end the txn to release the advisory lock immediately.
            await self._db.rollback()
            self._db.expire_all()
            existing = await self._find_execution_row(client_order_id)
            return SellReservationClaim(
                won=False, insufficient=True, available=available, row=existing
            )

        persisted_preview = dict(preview_payload or {})
        if exact_source_id is not None:
            persisted_preview["source_buy_client_order_id"] = exact_source_id
        else:
            # Only the trusted argument may create source-allocation evidence;
            # never let an arbitrary preview field consume another BUY authority.
            persisted_preview.pop("source_buy_client_order_id", None)

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": correlation_id,
            "record_kind": RECORD_KIND_EXECUTION,
            "broker": "alpaca",
            "account_mode": selected_account_mode,
            "lifecycle_state": LIFECYCLE_SUBMITTED,
            "execution_symbol": execution_symbol,
            "execution_venue": execution_venue,
            "execution_asset_class": execution_asset_class,
            "instrument_type": instrument_type,
            "side": "sell",
            "order_type": order_type,
            "time_in_force": time_in_force,
            "requested_qty": requested_qty,
            "requested_price": requested_price,
            "currency": currency,
            "preview_payload": _redact_sensitive_keys(persisted_preview)
            if persisted_preview
            else None,
            "position_snapshot": {
                "snapshot_kind": "sell_claim_baseline",
                "qty": str(position_qty),
                "qty_available": str(position_available),
                "fetched_at": datetime.now(UTC).isoformat(),
            },
            "broker_order_id": None,
            "submitted_at": None,
            "confirm_flag": True,
            **self._build_provenance_values(prov),
        }
        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["client_order_id", "record_kind"],
                index_where=text("validation_attempt_no IS NULL"),
            )
            .returning(AlpacaPaperOrderLedger.id)
        )
        inserted_id = (await self._db.execute(stmt)).scalar_one_or_none()
        await self._db.commit()  # releases the advisory lock
        self._db.expire_all()
        row = await self._find_execution_row(client_order_id)
        return SellReservationClaim(
            won=inserted_id is not None,
            insufficient=False,
            available=available,
            row=row,
            source_available=source_available,
        )

    async def _reject_source_claim(
        self,
        client_order_id: str,
        *,
        reason_code: str,
        source_available: Decimal | None,
    ) -> SellReservationClaim:
        """Release the xact lock and return a fail-closed source claim result."""
        await self._db.rollback()
        self._db.expire_all()
        existing = await self._find_execution_row(client_order_id)
        return SellReservationClaim(
            won=False,
            insufficient=False,
            available=None,
            row=existing,
            source_reason_code=reason_code,
            source_available=source_available,
        )

    @staticmethod
    def _validated_source_filled_qty(
        source: AlpacaPaperOrderLedger | None,
        *,
        account_mode: str,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None,
        instrument_type: InstrumentType,
    ) -> Decimal | None:
        """Return exact BUY capacity only while its authority remains reusable."""
        if source is None:
            return None
        if (
            source.record_kind != RECORD_KIND_EXECUTION
            or source.side != "buy"
            or source.account_mode != account_mode
            or source.execution_symbol != execution_symbol
            or source.execution_venue != execution_venue
            or source.execution_asset_class != execution_asset_class
            or source.instrument_type != instrument_type
            or source.lifecycle_state
            not in {LIFECYCLE_FILLED, LIFECYCLE_POSITION_RECONCILED}
        ):
            return None
        try:
            filled = Decimal(str(source.filled_qty))
        except Exception:
            return None
        if not filled.is_finite() or filled <= 0:
            return None
        return filled

    @staticmethod
    def _validated_orb_terminal_entry(
        source: AlpacaPaperOrderLedger | None,
        *,
        evidence: OrbTerminalEntry,
        exit_id: str,
        symbol: str,
        requested_qty: Decimal,
    ) -> Decimal | None:
        """Bound an ORB exit by a positively bound, terminal entry's cumulative fill."""
        if (
            source is None
            or exit_id != orb_client_order_id(evidence.session, symbol, "exit")
            or source.client_order_id
            != orb_client_order_id(evidence.session, symbol, "entry")
            or source.account_mode != ALPACA_PAPER_ACCOUNT_MODE
            or source.execution_venue != ALPACA_PAPER_ACCOUNT_MODE
            or source.execution_asset_class != "us_equity"
            or source.instrument_type != InstrumentType.equity_us
            or source.execution_symbol != symbol
            or source.side != "buy"
            or not evidence.broker_order_id
            or source.broker_order_id != evidence.broker_order_id
            or evidence.status not in {"filled", "canceled", "expired", "rejected"}
            or not evidence.filled_qty.is_finite()
            or evidence.filled_qty <= 0
            or requested_qty != evidence.filled_qty
            or (
                source.filled_qty is not None
                and source.filled_qty > evidence.filled_qty
            )
        ):
            return None
        return evidence.filled_qty

    @staticmethod
    def _source_consumption_qty(
        row: AlpacaPaperOrderLedger, *, source_filled: Decimal
    ) -> Decimal:
        """Conservatively attribute one sell execution to its exact source BUY."""
        try:
            requested = Decimal(str(row.requested_qty))
        except Exception:
            return source_filled
        if not requested.is_finite() or requested <= 0:
            return source_filled

        filled: Decimal | None = None
        if row.filled_qty is not None:
            try:
                candidate = Decimal(str(row.filled_qty))
            except Exception:
                candidate = Decimal("NaN")
            if candidate.is_finite() and candidate >= 0:
                filled = candidate

        order_status = normalize_known_broker_order_status(row.order_status)
        cancel_status = normalize_known_broker_order_status(row.cancel_status)
        released_terminal = (
            order_status
            in {
                "canceled",
                "rejected",
                "expired",
                "suspended",
            }
            or cancel_status == "canceled"
        )
        if released_terminal:
            # A known terminal status releases only quantity proven unfilled.
            # Missing/malformed fill evidence remains conservatively reserved.
            return filled if filled is not None else requested
        if order_status == "filled" or row.lifecycle_state == LIFECYCLE_FILLED:
            return filled if filled is not None and filled > 0 else requested
        # Open, partial-open, unknown, and in-flight outcomes reserve the full
        # request because the final broker fill is not yet bounded.
        return requested

    async def acquire_sell_reservation_lock(
        self, *, account_mode: str, execution_symbol: str
    ) -> None:
        """Hold the account+symbol sell lock until the current transaction ends."""
        selected_account_mode = normalize_alpaca_paper_account_mode(account_mode)
        if selected_account_mode != self._account_mode:
            raise ValueError(
                "sell lock account_mode does not match ledger account_mode"
            )
        lock_key = f"alpaca_paper_sell:{selected_account_mode}:{execution_symbol}"
        await self._db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": lock_key}
        )

    async def list_open_sells(
        self, *, account_mode: str, execution_symbol: str, for_update: bool = False
    ) -> list[AlpacaPaperOrderLedger]:
        """Return OPEN sell execution rows (lifecycle='submitted', not canceled).

        These are the rows the reservation sum treats as still consuming sellable
        position. Callers reconcile them against broker truth before computing
        availability so a stale ``submitted`` row (actually filled/canceled at the
        broker) is not double-counted.
        """
        selected_account_mode = normalize_alpaca_paper_account_mode(account_mode)
        if selected_account_mode != self._account_mode:
            raise ValueError(
                "open-sell account_mode does not match ledger account_mode"
            )
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.record_kind == RECORD_KIND_EXECUTION,
                AlpacaPaperOrderLedger.side == "sell",
                AlpacaPaperOrderLedger.execution_symbol == execution_symbol,
                AlpacaPaperOrderLedger.account_mode == selected_account_mode,
                AlpacaPaperOrderLedger.lifecycle_state == LIFECYCLE_SUBMITTED,
                AlpacaPaperOrderLedger.cancel_status.is_(None),
            )
            .order_by(AlpacaPaperOrderLedger.id.asc())
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def _find_execution_row(
        self, client_order_id: str, *, for_update: bool = False
    ) -> AlpacaPaperOrderLedger | None:
        """Return the execution row for client_order_id regardless of lifecycle state."""
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.client_order_id == client_order_id,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
                AlpacaPaperOrderLedger.record_kind == RECORD_KIND_EXECUTION,
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.desc(),
                AlpacaPaperOrderLedger.id.desc(),
            )
            .limit(1)
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_execution_by_client_order_id(
        self, client_order_id: str
    ) -> AlpacaPaperOrderLedger | None:
        """Public: the execution row for a client_order_id in ANY lifecycle state.

        Includes terminal ``anomaly`` rows (unlike ``find_executed_by_client_order_id``
        which is scoped to executed states) so a deterministic broker failure is
        replayed instead of re-attempted.
        """
        return await self._find_execution_row(client_order_id)

    async def bind_orb_submit(
        self,
        client_order_id: str,
        *,
        broker_order_id: str,
        submitted_at: datetime | None,
    ) -> bool:
        """Bind identity from an exact POST or GET echo without changing booked state."""
        if self._account_mode != ALPACA_PAPER_ACCOUNT_MODE or not re.fullmatch(
            ORB_ORDER_ID_PATTERN, client_order_id
        ):
            raise ValueError(
                "expected an ORB order on the default Alpaca paper account"
            )
        order = AlpacaPaperOrderLedger
        result = await self._db.execute(
            update(order)
            .where(
                order.client_order_id == client_order_id,
                order.account_mode == self._account_mode,
                order.record_kind.in_((RECORD_KIND_EXECUTION, RECORD_KIND_RECONCILE)),
                or_(
                    order.broker_order_id.is_(None),
                    order.broker_order_id == broker_order_id,
                ),
                or_(
                    order.error_summary.is_(None),
                    order.error_summary.not_in(ORB_NO_ORDER_REASONS),
                ),
            )
            .values(
                broker_order_id=broker_order_id,
                submitted_at=func.coalesce(order.submitted_at, submitted_at),
            )
        )
        await self._db.commit()
        return result.rowcount == 1

    async def reject_unbound_orb_submit(
        self,
        client_order_id: str,
        *,
        reason: OrbNoOrderReason,
    ) -> bool:
        """Release a proven no-order claim atomically while it still has no broker evidence."""
        if self._account_mode != ALPACA_PAPER_ACCOUNT_MODE or not re.fullmatch(
            ORB_ORDER_ID_PATTERN, client_order_id
        ):
            raise ValueError(
                "expected an ORB order on the default Alpaca paper account"
            )
        order = AlpacaPaperOrderLedger
        result = await self._db.execute(
            update(order)
            .where(
                order.client_order_id == client_order_id,
                order.account_mode == self._account_mode,
                order.record_kind == RECORD_KIND_EXECUTION,
                order.lifecycle_state == LIFECYCLE_SUBMITTED,
                order.broker_order_id.is_(None),
                order.submitted_at.is_(None),
                or_(order.filled_qty.is_(None), order.filled_qty == 0),
            )
            .values(
                lifecycle_state=LIFECYCLE_ANOMALY,
                order_status="rejected",
                filled_qty=Decimal(0),
                terminalized_at=_terminal_transition_timestamp(LIFECYCLE_ANOMALY),
                error_summary=reason,
            )
        )
        await self._db.commit()
        return result.rowcount == 1

    async def record_submit_failure(
        self,
        client_order_id: str,
        *,
        order_status: str = "rejected",
        error_summary: str,
    ) -> AlpacaPaperOrderLedger:
        """Book a deterministic broker rejection as a terminal execution outcome.

        Marks the existing execution (claim) row ``anomaly`` and stamps
        ``submitted_at`` so it is no longer in-flight — a retry of the same key
        replays this failure instead of re-POSTing. ``error_summary`` is redacted
        and length-bounded so no raw broker body / token is persisted.
        """
        target = await self._find_execution_row(client_order_id)
        if target is None:
            raise LedgerNotFoundError(
                f"No execution row to fail for client_order_id={client_order_id!r}"
            )
        safe_summary = (_redact_sensitive_text(error_summary) or "")[:300]
        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target.id)
            .values(
                lifecycle_state=LIFECYCLE_ANOMALY,
                terminalized_at=_terminal_transition_timestamp(LIFECYCLE_ANOMALY),
                order_status=order_status,
                submitted_at=datetime.now(UTC),
                confirm_flag=True,
                error_summary=safe_summary,
            )
        )
        await self._db.commit()
        self._db.expire_all()
        row = await self._find_execution_row(client_order_id)
        if row is None:
            raise LedgerNotFoundError(
                f"No execution row for client_order_id={client_order_id!r}"
            )
        return row

    async def get_preview_by_client_order_id(
        self, client_order_id: str
    ) -> AlpacaPaperOrderLedger | None:
        """Return the persisted preview row for a client_order_id, if any.

        Used by the automated submit path to bind the submit to the server-owned
        packet built and persisted at preview time.
        """
        stmt = (
            select(AlpacaPaperOrderLedger)
            .where(
                AlpacaPaperOrderLedger.client_order_id == client_order_id,
                AlpacaPaperOrderLedger.account_mode == self._account_mode,
                AlpacaPaperOrderLedger.record_kind == RECORD_KIND_PREVIEW,
            )
            .order_by(
                AlpacaPaperOrderLedger.created_at.desc(),
                AlpacaPaperOrderLedger.id.desc(),
            )
            .limit(1)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _require_row(self, client_order_id: str) -> AlpacaPaperOrderLedger:
        row = await self.get_by_client_order_id(client_order_id)
        if row is None:
            raise LedgerNotFoundError(
                f"No ledger row found for client_order_id={client_order_id!r}"
            )
        return row

    async def _accumulate_raw_response(
        self,
        client_order_id: str,
        event_key: str,
        raw_response: dict[str, Any] | None,
        *,
        row: AlpacaPaperOrderLedger | None = None,
    ) -> None:
        if raw_response is None:
            return
        sanitized = _redact_sensitive_keys(raw_response)
        row = row or await self._require_row(client_order_id)
        existing: dict[str, Any] = dict(row.raw_responses or {})
        target_key = event_key
        suffix = 2
        while target_key in existing:
            target_key = f"{event_key}_{suffix}"
            suffix += 1
        existing[target_key] = sanitized
        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == row.id)
            .values(raw_responses=existing)
        )

    def _build_provenance_values(self, prov: ApprovalProvenance) -> dict[str, Any]:
        return {
            "signal_symbol": prov.signal_symbol,
            "signal_venue": prov.signal_venue,
            "strategy_key": prov.strategy_key,
            "workflow_stage": prov.workflow_stage,
            "purpose": prov.purpose,
            "briefing_artifact_run_uuid": prov.briefing_artifact_run_uuid,
            "briefing_artifact_status": prov.briefing_artifact_status,
            "qa_evaluator_status": prov.qa_evaluator_status,
            "approval_bridge_generated_at": prov.approval_bridge_generated_at,
            "approval_bridge_status": prov.approval_bridge_status,
            "candidate_uuid": prov.candidate_uuid,
        }

    # ------------------------------------------------------------------
    # Lifecycle write methods
    # ------------------------------------------------------------------

    async def record_plan(
        self,
        *,
        client_order_id: str,
        lifecycle_correlation_id: str | None = None,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None = None,
        instrument_type: InstrumentType,
        side: str,
        order_type: str = "limit",
        time_in_force: str | None = None,
        requested_qty: Decimal | float | None = None,
        requested_notional: Decimal | float | None = None,
        requested_price: Decimal | float | None = None,
        currency: str = "USD",
        leg_role: str | None = None,
        provenance: ApprovalProvenance | None = None,
        notes: str | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Insert a planned row (lifecycle_state='planned', record_kind='plan')."""
        if not client_order_id or not client_order_id.strip():
            raise ValueError("client_order_id must not be empty")

        prov = provenance or ApprovalProvenance()
        correlation_id = lifecycle_correlation_id or client_order_id

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": correlation_id,
            "record_kind": RECORD_KIND_PLAN,
            "broker": "alpaca",
            "account_mode": self._account_mode,
            "lifecycle_state": LIFECYCLE_PLANNED,
            "execution_symbol": execution_symbol,
            "execution_venue": execution_venue,
            "execution_asset_class": execution_asset_class,
            "instrument_type": instrument_type,
            "side": side,
            "order_type": order_type,
            "time_in_force": time_in_force,
            "requested_qty": requested_qty,
            "requested_notional": requested_notional,
            "requested_price": requested_price,
            "currency": currency,
            "leg_role": leg_role,
            "confirm_flag": None,
            "notes": _redact_sensitive_text(notes),
            **self._build_provenance_values(prov),
        }

        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["client_order_id", "record_kind"],
                index_where=text("validation_attempt_no IS NULL"),
            )
        )
        await self._db.execute(stmt)
        await self._db.commit()

        row = await self.get_by_client_order_id(client_order_id)
        if row is None:
            raise LedgerNotFoundError(
                f"No ledger row found for client_order_id={client_order_id!r}"
            )
        return row

    async def record_preview(
        self,
        *,
        client_order_id: str,
        lifecycle_correlation_id: str | None = None,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None = None,
        instrument_type: InstrumentType,
        side: str,
        order_type: str = "limit",
        time_in_force: str | None = None,
        requested_qty: Decimal | float | None = None,
        requested_notional: Decimal | float | None = None,
        requested_price: Decimal | float | None = None,
        currency: str = "USD",
        preview_payload: dict[str, Any] | None = None,
        validation_summary: dict[str, Any] | None = None,
        lifecycle_state: str = LIFECYCLE_PREVIEWED,
        leg_role: str | None = None,
        provenance: ApprovalProvenance | None = None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Insert a preview row (record_kind='preview'); idempotent on duplicate."""
        if not client_order_id or not client_order_id.strip():
            raise ValueError("client_order_id must not be empty")

        prov = provenance or ApprovalProvenance()
        correlation_id = lifecycle_correlation_id or client_order_id
        sanitized_preview = (
            _redact_sensitive_keys(preview_payload) if preview_payload else None
        )
        sanitized_validation = (
            _redact_sensitive_keys(validation_summary) if validation_summary else None
        )
        initial_raw = {}
        if raw_response is not None:
            initial_raw["preview"] = _redact_sensitive_keys(raw_response)

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": correlation_id,
            "record_kind": RECORD_KIND_PREVIEW,
            "broker": "alpaca",
            "account_mode": self._account_mode,
            "lifecycle_state": lifecycle_state,
            "terminalized_at": _initial_terminalized_at(lifecycle_state),
            "execution_symbol": execution_symbol,
            "execution_venue": execution_venue,
            "execution_asset_class": execution_asset_class,
            "instrument_type": instrument_type,
            "side": side,
            "order_type": order_type,
            "time_in_force": time_in_force,
            "requested_qty": requested_qty,
            "requested_notional": requested_notional,
            "requested_price": requested_price,
            "currency": currency,
            "preview_payload": sanitized_preview,
            "validation_summary": sanitized_validation,
            "leg_role": leg_role,
            "confirm_flag": None,
            "raw_responses": initial_raw if initial_raw else None,
            **self._build_provenance_values(prov),
        }

        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["client_order_id", "record_kind"],
                index_where=text("validation_attempt_no IS NULL"),
            )
        )
        await self._db.execute(stmt)
        await self._db.commit()

        return await self._require_row(client_order_id)

    async def record_validation_attempt(
        self,
        *,
        client_order_id: str,
        lifecycle_correlation_id: str | None = None,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None = None,
        instrument_type: InstrumentType,
        side: str,
        order_type: str = "limit",
        time_in_force: str | None = None,
        requested_qty: Decimal | float | None = None,
        requested_notional: Decimal | float | None = None,
        requested_price: Decimal | float | None = None,
        currency: str = "USD",
        validation_attempt_no: int = 1,
        validation_outcome: str = "failed",
        validation_summary: dict[str, Any] | None = None,
        leg_role: str | None = None,
        provenance: ApprovalProvenance | None = None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Insert a validation attempt row (confirm=false).

        Each attempt is distinguished by validation_attempt_no.
        lifecycle_state is set to 'validated' for passed, 'anomaly' for failed.
        """
        if not client_order_id or not client_order_id.strip():
            raise ValueError("client_order_id must not be empty")
        if validation_attempt_no < 1:
            raise ValueError("validation_attempt_no must be >= 1")

        prov = provenance or ApprovalProvenance()
        correlation_id = lifecycle_correlation_id or client_order_id
        sanitized_validation = (
            _redact_sensitive_keys(validation_summary) if validation_summary else None
        )
        initial_raw: dict[str, Any] = {}
        if raw_response is not None:
            initial_raw[f"validation_{validation_attempt_no}"] = _redact_sensitive_keys(
                raw_response
            )

        if validation_outcome == "passed":
            lc_state = LIFECYCLE_VALIDATED
        else:
            lc_state = LIFECYCLE_ANOMALY

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": correlation_id,
            "record_kind": RECORD_KIND_VALIDATION_ATTEMPT,
            "broker": "alpaca",
            "account_mode": self._account_mode,
            "lifecycle_state": lc_state,
            "terminalized_at": _initial_terminalized_at(lc_state),
            "execution_symbol": execution_symbol,
            "execution_venue": execution_venue,
            "execution_asset_class": execution_asset_class,
            "instrument_type": instrument_type,
            "side": side,
            "order_type": order_type,
            "time_in_force": time_in_force,
            "requested_qty": requested_qty,
            "requested_notional": requested_notional,
            "requested_price": requested_price,
            "currency": currency,
            "validation_attempt_no": validation_attempt_no,
            "validation_outcome": validation_outcome,
            "validation_summary": sanitized_validation,
            "leg_role": leg_role,
            "confirm_flag": False,
            "raw_responses": initial_raw if initial_raw else None,
            **self._build_provenance_values(prov),
        }

        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    "lifecycle_correlation_id",
                    "side",
                    "validation_attempt_no",
                ],
                index_where=text("record_kind = 'validation_attempt'"),
            )
        )
        await self._db.execute(stmt)
        await self._db.commit()

        row = await self.get_by_client_order_id(client_order_id)
        if row is None:
            raise LedgerNotFoundError(
                f"No ledger row found for client_order_id={client_order_id!r}"
            )
        return row

    async def record_submit(
        self,
        client_order_id: str,
        order: dict[str, Any],
        raw_response: dict[str, Any] | None = None,
        *,
        lifecycle_state_override: str | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Record a confirmed submit as a distinct execution row."""
        source_row = await self._require_row(client_order_id)

        broker_order_id = (
            order.get("id") or order.get("order_id") or order.get("broker_order_id")
        )
        raw_order_status = order.get("status")
        order_status = raw_order_status if isinstance(raw_order_status, str) else None
        filled_qty_raw = order.get("filled_qty") or order.get("filled_quantity")
        filled_avg_price_raw = order.get("filled_avg_price") or order.get(
            "avg_fill_price"
        )

        filled_qty: Decimal | None = None
        if filled_qty_raw is not None:
            try:
                filled_qty = Decimal(str(filled_qty_raw))
            except Exception:
                filled_qty = None

        filled_avg_price: Decimal | None = None
        if filled_avg_price_raw is not None:
            try:
                filled_avg_price = Decimal(str(filled_avg_price_raw))
            except Exception:
                filled_avg_price = None

        has_cancel_evidence = (
            getattr(source_row, "cancel_status", None) is not None
            or getattr(source_row, "canceled_at", None) is not None
        )
        lifecycle_state = lifecycle_state_override or _derive_lifecycle_state(
            raw_order_status, filled_qty, has_cancel_evidence=has_cancel_evidence
        )
        raw_responses = None
        if raw_response is not None:
            raw_responses = {"submit": _redact_sensitive_keys(raw_response)}

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": source_row.lifecycle_correlation_id
            or client_order_id,
            "record_kind": RECORD_KIND_EXECUTION,
            "broker": "alpaca",
            "account_mode": self._account_mode,
            "lifecycle_state": lifecycle_state,
            "terminalized_at": _initial_terminalized_at(lifecycle_state),
            "execution_symbol": source_row.execution_symbol,
            "execution_venue": source_row.execution_venue,
            "instrument_type": source_row.instrument_type,
            "side": source_row.side,
            "order_type": source_row.order_type,
            "time_in_force": source_row.time_in_force,
            "requested_qty": source_row.requested_qty,
            "requested_notional": source_row.requested_notional,
            "requested_price": source_row.requested_price,
            "currency": source_row.currency,
            "leg_role": source_row.leg_role,
            "preview_payload": source_row.preview_payload,
            "validation_summary": source_row.validation_summary,
            "signal_symbol": source_row.signal_symbol,
            "signal_venue": source_row.signal_venue,
            "strategy_key": source_row.strategy_key,
            "execution_asset_class": source_row.execution_asset_class,
            "workflow_stage": source_row.workflow_stage,
            "purpose": source_row.purpose,
            "briefing_artifact_run_uuid": source_row.briefing_artifact_run_uuid,
            "briefing_artifact_status": source_row.briefing_artifact_status,
            "qa_evaluator_status": source_row.qa_evaluator_status,
            "approval_bridge_generated_at": source_row.approval_bridge_generated_at,
            "approval_bridge_status": source_row.approval_bridge_status,
            "candidate_uuid": source_row.candidate_uuid,
            "order_status": order_status,
            "broker_order_id": str(broker_order_id) if broker_order_id else None,
            "submitted_at": datetime.now(UTC),
            "filled_qty": filled_qty,
            "filled_avg_price": filled_avg_price,
            "confirm_flag": True,
            "raw_responses": raw_responses,
        }
        if lifecycle_state == LIFECYCLE_ANOMALY:
            values["error_summary"] = (
                f"anomaly: order_status={order_status!r} after submit"
            )

        update_vals = {
            k: v
            for k, v in values.items()
            if k not in {"client_order_id", "record_kind", "terminalized_at"}
            and v is not None
        }
        if lifecycle_state in TERMINAL_LIFECYCLE_STATES:
            update_vals["terminalized_at"] = _terminal_transition_timestamp(
                lifecycle_state
            )
        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["client_order_id", "record_kind"],
                index_where=text("validation_attempt_no IS NULL"),
                set_=update_vals,
            )
        )
        await self._db.execute(stmt)
        await self._db.commit()
        # ON CONFLICT updates bypass ORM identity-map synchronization. Refresh a
        # pre-existing submit-claim row so callers observe the persisted state
        # and first terminalized_at rather than the stale claimed object. A
        # preview source has no execution identity to refresh, so re-query it.
        if source_row.record_kind == RECORD_KIND_EXECUTION:
            await self._db.refresh(source_row)
            return source_row
        return await self._require_row(client_order_id)

    async def record_status(
        self,
        client_order_id: str,
        order: dict[str, Any],
        raw_response: dict[str, Any] | None = None,
        *,
        commit: bool = True,
        lifecycle_state_override: str | None = None,
        return_write_result: bool = False,
        expected_broker_order_id: str | None = None,
    ) -> AlpacaPaperOrderLedger | StatusWriteResult:
        """Update lifecycle state from a status-check response."""
        if lifecycle_state_override not in {None, LIFECYCLE_SUBMITTED}:
            raise ValueError("status lifecycle override may only retain submitted")
        target_row = await self.get_execution_by_client_order_id(client_order_id)
        if target_row is None:
            raise LedgerNotFoundError(
                f"No execution row found for client_order_id={client_order_id!r}"
            )

        order_status = order.get("status")
        filled_qty_raw = order.get("filled_qty") or order.get("filled_quantity")

        filled_qty: Decimal | None = None
        if filled_qty_raw is not None:
            try:
                filled_qty = Decimal(str(filled_qty_raw))
            except Exception:
                filled_qty = None

        filled_avg_price_raw = order.get("filled_avg_price") or order.get(
            "avg_fill_price"
        )
        filled_avg_price: Decimal | None = None
        if filled_avg_price_raw is not None:
            try:
                filled_avg_price = Decimal(str(filled_avg_price_raw))
            except Exception:
                filled_avg_price = None

        has_cancel_evidence = (
            getattr(target_row, "cancel_status", None) is not None
            or getattr(target_row, "canceled_at", None) is not None
        )
        lifecycle_state = lifecycle_state_override or _derive_lifecycle_state(
            order_status, filled_qty, has_cancel_evidence=has_cancel_evidence
        )

        update_vals: dict[str, Any] = {
            "lifecycle_state": lifecycle_state,
            "order_status": order_status,
            "filled_qty": filled_qty,
            "filled_avg_price": filled_avg_price,
        }
        if lifecycle_state in TERMINAL_LIFECYCLE_STATES:
            update_vals["terminalized_at"] = _terminal_transition_timestamp(
                lifecycle_state
            )
        if lifecycle_state == LIFECYCLE_ANOMALY:
            update_vals["error_summary"] = (
                f"anomaly: order_status={order_status!r} during status check"
            )

        # ROB-953 optimistic write guard, evaluated in SQL against the *live* row
        # rather than the possibly-stale row read above.
        guard_predicates: list[Any] = [
            AlpacaPaperOrderLedger.lifecycle_state.not_in(
                RECONCILE_IMMUTABLE_LIFECYCLE_STATES
            )
        ]
        if expected_broker_order_id is not None:
            guard_predicates.append(
                AlpacaPaperOrderLedger.broker_order_id == expected_broker_order_id
            )
            if re.fullmatch(ORB_ORDER_ID_PATTERN, client_order_id):
                guard_predicates.append(
                    AlpacaPaperOrderLedger.lifecycle_state == LIFECYCLE_SUBMITTED
                )
        if filled_qty is not None:
            # Cumulative fills are monotonic at the broker. Under concurrent
            # partial-fill reconciles, a stale lower reading must not overwrite a
            # higher already-persisted quantity (0.8 then 0.7 -> keep 0.8).
            guard_predicates.append(
                or_(
                    AlpacaPaperOrderLedger.filled_qty.is_(None),
                    AlpacaPaperOrderLedger.filled_qty <= filled_qty,
                )
            )

        update_result = await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target_row.id, *guard_predicates)
            .values(**update_vals)
        )
        rowcount = getattr(update_result, "rowcount", None)
        write_applied = rowcount is None or rowcount > 0

        if raw_response is not None and write_applied:
            await self._accumulate_raw_response(
                client_order_id, "status", raw_response, row=target_row
            )

        if commit:
            await self._db.commit()
        else:
            await self._db.flush()

        if return_write_result:
            # expire_on_commit=False keeps target_row stale after a competing
            # session wins. Refresh the execution row before reporting the write.
            await self._db.refresh(target_row)
            return StatusWriteResult(applied=write_applied, row=target_row)
        if commit:
            return await self._require_row(client_order_id)
        return target_row

    async def record_cancel(
        self,
        client_order_id: str,
        cancel_status: str,
        raw_response: dict[str, Any] | None = None,
        error_summary: str | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Record cancel metadata. Updates lifecycle state to canceled if status matches."""
        target_row = await self._require_row(client_order_id)

        update_vals: dict[str, Any] = {
            "cancel_status": cancel_status,
            "canceled_at": datetime.now(UTC),
        }
        if error_summary is not None:
            update_vals["error_summary"] = _redact_sensitive_text(error_summary)

        # ROB-920: If broker order status is already canceled (either on the row or in
        # the incoming raw response), we transition lifecycle_state to 'canceled' and
        # clear any temporary status check anomaly error summary.
        current_status = getattr(target_row, "order_status", None)
        if raw_response and isinstance(raw_response, dict):
            incoming_status = raw_response.get("status")
            if isinstance(incoming_status, str):
                current_status = incoming_status

        if current_status and current_status.lower() == "canceled":
            update_vals["lifecycle_state"] = LIFECYCLE_CANCELED
            update_vals["terminalized_at"] = _terminal_transition_timestamp(
                LIFECYCLE_CANCELED
            )
            err = getattr(target_row, "error_summary", None)
            if (
                err
                and err.lower().startswith("anomaly: order_status=")
                and "canceled" in err.lower()
            ):
                update_vals["error_summary"] = None

        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target_row.id)
            .values(**update_vals)
        )

        if raw_response is not None:
            await self._accumulate_raw_response(client_order_id, "cancel", raw_response)

        await self._db.commit()
        return await self._require_row(client_order_id)

    async def record_position_snapshot(
        self,
        client_order_id: str,
        position: dict[str, Any] | None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Record position snapshot and advance lifecycle to position_reconciled.

        position=None means no position found (explicit zero).
        position=dict means record qty and avg_entry_price from broker response.
        """
        target_row = await self._require_row(client_order_id)

        if position is None:
            snapshot: dict[str, Any] = {
                "qty": "0",
                "avg_entry_price": None,
                "fetched_at": datetime.now(UTC).isoformat(),
            }
        else:
            sanitized = _redact_sensitive_keys(position)
            snapshot = {
                "qty": str(sanitized.get("qty") or sanitized.get("quantity") or "0"),
                "avg_entry_price": sanitized.get("avg_entry_price")
                or sanitized.get("avg_cost"),
                "fetched_at": datetime.now(UTC).isoformat(),
                **{
                    k: v
                    for k, v in sanitized.items()
                    if k not in {"qty", "quantity", "avg_entry_price", "avg_cost"}
                },
            }

        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target_row.id)
            .values(
                position_snapshot=snapshot,
                lifecycle_state=LIFECYCLE_POSITION_RECONCILED,
                terminalized_at=_terminal_transition_timestamp(
                    LIFECYCLE_POSITION_RECONCILED
                ),
            )
        )

        if raw_response is not None:
            await self._accumulate_raw_response(
                client_order_id, "position", raw_response
            )

        await self._db.commit()
        return await self._require_row(client_order_id)

    async def record_sell_validation(
        self,
        *,
        client_order_id: str,
        lifecycle_correlation_id: str | None = None,
        execution_symbol: str,
        execution_venue: str,
        execution_asset_class: str | None = None,
        instrument_type: InstrumentType,
        side: str = "sell",
        order_type: str = "limit",
        time_in_force: str | None = None,
        requested_qty: Decimal | float | None = None,
        requested_notional: Decimal | float | None = None,
        requested_price: Decimal | float | None = None,
        currency: str = "USD",
        validation_attempt_no: int = 1,
        validation_outcome: str = "passed",
        validation_summary: dict[str, Any] | None = None,
        leg_role: str | None = "sell",
        provenance: ApprovalProvenance | None = None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Insert a sell-side validation attempt row (lifecycle_state='sell_validated')."""
        if not client_order_id or not client_order_id.strip():
            raise ValueError("client_order_id must not be empty")

        prov = provenance or ApprovalProvenance()
        correlation_id = lifecycle_correlation_id or client_order_id
        sanitized_validation = (
            _redact_sensitive_keys(validation_summary) if validation_summary else None
        )
        initial_raw: dict[str, Any] = {}
        if raw_response is not None:
            initial_raw[f"sell_validation_{validation_attempt_no}"] = (
                _redact_sensitive_keys(raw_response)
            )

        values: dict[str, Any] = {
            "client_order_id": client_order_id,
            "lifecycle_correlation_id": correlation_id,
            "record_kind": RECORD_KIND_VALIDATION_ATTEMPT,
            "broker": "alpaca",
            "account_mode": self._account_mode,
            "lifecycle_state": LIFECYCLE_SELL_VALIDATED,
            "execution_symbol": execution_symbol,
            "execution_venue": execution_venue,
            "execution_asset_class": execution_asset_class,
            "instrument_type": instrument_type,
            "side": side,
            "order_type": order_type,
            "time_in_force": time_in_force,
            "requested_qty": requested_qty,
            "requested_notional": requested_notional,
            "requested_price": requested_price,
            "currency": currency,
            "validation_attempt_no": validation_attempt_no,
            "validation_outcome": validation_outcome,
            "validation_summary": sanitized_validation,
            "leg_role": leg_role,
            "confirm_flag": False,
            "raw_responses": initial_raw if initial_raw else None,
            **self._build_provenance_values(prov),
        }

        stmt = (
            pg_insert(AlpacaPaperOrderLedger)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    "lifecycle_correlation_id",
                    "side",
                    "validation_attempt_no",
                ],
                index_where=text("record_kind = 'validation_attempt'"),
            )
        )
        await self._db.execute(stmt)
        await self._db.commit()

        row = await self.get_by_client_order_id(client_order_id)
        if row is None:
            raise LedgerNotFoundError(
                f"No ledger row found for client_order_id={client_order_id!r}"
            )
        return row

    async def record_close(
        self,
        client_order_id: str,
        *,
        qty_delta: Decimal | float | None = None,
        notes: str | None = None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Advance lifecycle to 'closed' after sell execution."""
        target_row = await self._require_row(client_order_id)

        update_vals: dict[str, Any] = {
            "lifecycle_state": LIFECYCLE_CLOSED,
            "terminalized_at": _terminal_transition_timestamp(LIFECYCLE_CLOSED),
        }
        if qty_delta is not None:
            update_vals["qty_delta"] = qty_delta
        if notes is not None:
            update_vals["notes"] = _redact_sensitive_text(notes)

        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target_row.id)
            .values(**update_vals)
        )

        if raw_response is not None:
            await self._accumulate_raw_response(client_order_id, "close", raw_response)

        await self._db.commit()
        return await self._require_row(client_order_id)

    async def record_reconcile(
        self,
        client_order_id: str,
        reconcile_status: str,
        notes: str | None = None,
        error_summary: str | None = None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Record reconciliation result."""
        target_row = await self._require_row(client_order_id)

        update_vals: dict[str, Any] = {
            "reconcile_status": reconcile_status,
            "reconciled_at": datetime.now(UTC),
            "error_summary": _redact_sensitive_text(error_summary)
            if error_summary is not None
            else None,
        }
        if notes is not None:
            update_vals["notes"] = _redact_sensitive_text(notes)

        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target_row.id)
            .values(**update_vals)
        )

        if raw_response is not None:
            await self._accumulate_raw_response(
                client_order_id, "reconcile", raw_response
            )

        await self._db.commit()
        return await self._require_row(client_order_id)

    async def record_final_reconcile(
        self,
        client_order_id: str,
        *,
        reconcile_status: str = "ok",
        settlement_status: str = "n_a",
        qty_delta: Decimal | float | None = None,
        notes: str | None = None,
        error_summary: str | None = None,
        raw_response: dict[str, Any] | None = None,
    ) -> AlpacaPaperOrderLedger:
        """Record final roundtrip reconciliation (lifecycle_state='final_reconciled')."""
        target_row = await self._require_row(client_order_id)

        update_vals: dict[str, Any] = {
            "lifecycle_state": LIFECYCLE_FINAL_RECONCILED,
            "terminalized_at": _terminal_transition_timestamp(
                LIFECYCLE_FINAL_RECONCILED
            ),
            "record_kind": RECORD_KIND_RECONCILE,
            "reconcile_status": reconcile_status,
            "reconciled_at": datetime.now(UTC),
            "settlement_status": settlement_status,
            "error_summary": _redact_sensitive_text(error_summary)
            if error_summary is not None
            else None,
        }
        if qty_delta is not None:
            update_vals["qty_delta"] = qty_delta
        if notes is not None:
            update_vals["notes"] = _redact_sensitive_text(notes)

        await self._db.execute(
            update(AlpacaPaperOrderLedger)
            .where(AlpacaPaperOrderLedger.id == target_row.id)
            .values(**update_vals)
        )

        if raw_response is not None:
            await self._accumulate_raw_response(
                client_order_id, "final_reconcile", raw_response
            )

        await self._db.commit()
        return await self._require_row(client_order_id)

    # ------------------------------------------------------------------
    # ROB-1152: service-layer backfill for execution_asset_class
    # ------------------------------------------------------------------
    _BACKFILL_INSTRUMENT_TYPE_TO_ASSET_CLASS: dict[InstrumentType, str] = {
        InstrumentType.crypto: "crypto",
        InstrumentType.equity_us: "us_equity",
    }

    async def backfill_execution_asset_class_from_instrument_type(
        self, *, dry_run: bool = True
    ) -> dict[str, Any]:
        """Derive NULL ``execution_asset_class`` from the same row's ``instrument_type``.

        AGENTS.md #5 requires ledger writes to go through the service layer
        rather than a bare ``op.execute(...)`` SQL string in a migration -- this
        is that service-layer entry point (ROB-1152 review finding). It uses
        the ORM ``update(...).values(...)`` construct (no raw SQL string), is
        scoped to every account_mode (not just ``self._account_mode``), and is
        NOT auto-invoked by any migration, scheduler, or import side effect
        (AGENTS.md #6). An operator runs it explicitly via
        ``scripts/backfill_alpaca_paper_execution_asset_class.py``.

        Only NULL rows whose ``instrument_type`` is in the verified mapping
        (crypto -> 'crypto', equity_us -> 'us_equity'; ROB-1152 investigation,
        2026-07-29 -- 38/38 existing rows conform, 0 exceptions) are touched.
        Any row with an ``instrument_type`` outside this mapping is left NULL
        and reported separately rather than guessed.

        ``dry_run=True`` (default) computes the exact row count that WOULD be
        updated without writing or committing anything. ``dry_run=False``
        performs and commits the update.
        """
        mapping = self._BACKFILL_INSTRUMENT_TYPE_TO_ASSET_CLASS

        per_instrument_type: dict[str, int] = {}
        ids_by_asset_class: dict[str, list[int]] = {}
        for instrument_type, asset_class in mapping.items():
            id_stmt = select(AlpacaPaperOrderLedger.id).where(
                AlpacaPaperOrderLedger.execution_asset_class.is_(None),
                AlpacaPaperOrderLedger.instrument_type == instrument_type,
            )
            matched_ids = list((await self._db.execute(id_stmt)).scalars().all())
            ids_by_asset_class[asset_class] = matched_ids
            per_instrument_type[asset_class] = len(matched_ids)

        unmapped_stmt = select(func.count(AlpacaPaperOrderLedger.id)).where(
            AlpacaPaperOrderLedger.execution_asset_class.is_(None),
            AlpacaPaperOrderLedger.instrument_type.not_in(mapping.keys()),
        )
        unmapped_count = (await self._db.execute(unmapped_stmt)).scalar_one()
        planned_total = sum(per_instrument_type.values())

        if dry_run:
            return {
                "dry_run": True,
                "would_update": planned_total,
                "by_asset_class": dict(per_instrument_type),
                "left_null_unmapped_instrument_type": unmapped_count,
            }

        updated_ids: list[int] = []
        for asset_class, matched_ids in ids_by_asset_class.items():
            if not matched_ids:
                continue
            # Scoped by AlpacaPaperOrderLedger.id (the primary key), exactly
            # like every other lifecycle update in this service (see
            # test_lifecycle_update_statements_scope_by_primary_key) -- the
            # only difference from a single-row lifecycle update is that this
            # id set was computed by the SELECT above rather than being one
            # caller-supplied client_order_id's row.
            stmt = (
                update(AlpacaPaperOrderLedger)
                .where(
                    AlpacaPaperOrderLedger.id.in_(matched_ids),
                    AlpacaPaperOrderLedger.execution_asset_class.is_(None),
                )
                .values(execution_asset_class=asset_class)
                .returning(AlpacaPaperOrderLedger.id)
            )
            result = await self._db.execute(stmt)
            updated_ids.extend(result.scalars().all())
        await self._db.commit()

        return {
            "dry_run": False,
            "updated": len(updated_ids),
            "by_asset_class": dict(per_instrument_type),
            "left_null_unmapped_instrument_type": unmapped_count,
            "updated_ids": updated_ids,
        }


__all__ = [
    "AlpacaPaperLedgerService",
    "ApprovalProvenance",
    "CANONICAL_LIFECYCLE_STATES",
    "EXECUTED_LIFECYCLE_STATES",
    "RECONCILE_IMMUTABLE_LIFECYCLE_STATES",
    "RECONCILE_TERMINAL_LIFECYCLE_STATES",
    "TERMINAL_LIFECYCLE_STATES",
    "derive_lifecycle_state",
    "LIFECYCLE_ANOMALY",
    "LIFECYCLE_CANCELED",
    "LIFECYCLE_CLOSED",
    "LIFECYCLE_FILLED",
    "LIFECYCLE_FINAL_RECONCILED",
    "LIFECYCLE_PLANNED",
    "LIFECYCLE_POSITION_RECONCILED",
    "LIFECYCLE_PREVIEWED",
    "LIFECYCLE_SELL_VALIDATED",
    "LIFECYCLE_STALE_PREVIEW_CLEANUP_REQUIRED",
    "LIFECYCLE_SUBMITTED",
    "LIFECYCLE_VALIDATED",
    "KNOWN_OPEN_BROKER_STATUSES",
    "KNOWN_TERMINAL_BROKER_STATUSES",
    "LedgerNotFoundError",
    "RECORD_KIND_ANOMALY",
    "RECORD_KIND_EXECUTION",
    "RECORD_KIND_PLAN",
    "RECORD_KIND_PREVIEW",
    "RECORD_KIND_RECONCILE",
    "RECORD_KIND_VALIDATION_ATTEMPT",
    "SellReservationClaim",
    "StatusWriteResult",
    "SubmitClaim",
    "_derive_lifecycle_state",
    "_redact_sensitive_keys",
    "_redact_sensitive_text",
    "from_approval_bridge",
    "is_inflight_execution",
    "normalize_known_broker_order_status",
]
