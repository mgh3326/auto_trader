"""hk 8004 — the AT intent issuer for level plans: one plan version → one v3 intent.

Design 6939 §1.3, direction ``decision/2026-12-02/score-plan-trigger-retro-loop``
§2d. The issuer turns one ``public.level_plans`` row (``account_type`` mock,
KRX, ``krx_regular``, a buy) into an immutable ``schema_version`` 3 intent that
binds the scoring run, the batch, the plan row and its version. Every value is a
copy of the plan row; the row stays the source.

* **Superseded versions issue nothing.** A newer version of the same symbol
  (active or watch) exists → ``plan_version_stale``, nothing stored. The gateway
  repeats the rule at reservation and pre-send (``plan_binding``), so an intent
  issued before a newer version arrived still cannot send.
* **Refused rows.** Anything that is not an active, v2-complete, mock, KRX
  regular-session buy with whole-won prices and a whole quantity is refused with
  a closed code (:data:`REFUSAL_CODES`); nothing is stored.
* **An existing order is read before it is touched.** Earlier v3 intents of the
  same (account, symbol, venue) are reconciled from the E1 journal and the
  kis_mock ledger (``query.build_reconciliation``). Unknown → nothing issued,
  nothing cancelled. A working order → one cancel with a deterministic key
  (replayed, never re-sent) and still nothing issued: a journal "cancel
  accepted" is not a settled order. Only a reconciled lineage is replaced, and
  its execution-ledger fills of the same batch session date reduce the new
  intent's quantity (remainder handling).
* **Deterministic.** The intent id is a pure function of the plan row and the KST
  issue day; the contents are a pure function of the row, that day and the prior
  fills; ``expires_at`` is the earlier of the plan's expiry and that day's
  session close (never ``now``, and inside the store's 24 hour window). An intent
  that already exists for the plan and day is returned as it is, so the same
  trigger delivered twice, or after a reconnect, issues one intent.

The issuer never sends an order. Its only broker-facing act is the optional
cancel it passes to the gateway, after the status read, and only for an order the
journal and ledger show as working.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.schemas.execution_intent import (
    MAX_INTENT_NOTIONAL_KRW,
    MAX_SLIPPAGE_BPS,
    CancelChild,
    LevelPlanIntentV3,
    SubmitChild,
)
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
    _root_of,
)
from app.services.execution_intent_gateway.kis_mock_forwarder import (
    OPEN_LEDGER_STATES,
)
from app.services.execution_intent_gateway.level_plan_funding import (
    RESERVATION_LOOKBACK,
    AccountLockBusy,
    AccountLockLost,
    CashRead,
    CashUnknown,
    Funding,
    FundingEntry,
    HeldLock,
    ReservedBook,
    check_fresh,
    fit,
    held_notional,
    order_candidates,
    reserved_book,
    terminal_roots,
)
from app.services.execution_intent_gateway.level_plan_source import (
    MARKET_OF_VENUE,
    LevelPlanRow,
    PriorIntent,
)
from app.services.execution_intent_gateway.plan_binding import (
    intent_unsettled,
    snapshot_of_level_plan,
)
from app.services.execution_intent_gateway.plan_issuer import IssueRefused
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    Reconciliation,
    WorkingOrder,
    _order_number,
    build_reconciliation,
)
from app.services.execution_intent_gateway.store import IntentConflict

logger = logging.getLogger(__name__)

_NAMESPACE: Final = UUID("8004c0de-0000-5000-8000-000000006939")
_KST = ZoneInfo("Asia/Seoul")
_KRX_SYMBOL = re.compile(r"^[0-9][0-9A-Z]{5}$")
_ACCOUNT_REF = re.compile(r"^(?:acct_[0-9a-f]{32}|[0-9a-f]{64})$")

#: What the issuer binds. Everything else is refused (``*_not_supported``).
MARKET: Final = "kr"
VENUE: Final = "KRX"
SESSION: Final = "krx_regular"
ACCOUNT_TYPE: Final = "mock"
SIDE: Final = "buy"
HORIZON: Final = "short"
#: The one buy rule this issuer acts on (hk 8003, ``trigger_rules``): the trigger
#: compares the best ask with the buy limit, and the order is a limit at the plan buy
#: limit, never above the buy maximum. A row that still carries the hk 8002 trigger
#: ``price_at_or_below`` "names no quote and so never starts an order", so it is not
#: a buy to act on and is refused (the producer wrote it before hk 8003; since hk 8024
#: a held symbol gets a ``reduce`` row instead, which the side check refuses). A test
#: pins both literals to ``trigger_rules``.
TRIGGER_KIND: Final = "ask_at_or_below"
PRICE_METHOD: Final = "limit_at_plan"
RULE_PREFIX: Final = "level_plan."

#: The closed refusal vocabulary. A test pins it, with one case per code.
REFUSAL_CODES: Final[frozenset[str]] = frozenset(
    {
        "plan_not_found",
        "row_not_active",
        "row_not_v2",
        "scoring_run_missing",
        "account_type_not_mock",
        "market_not_supported",
        "venue_not_supported",
        "session_not_supported",
        "side_not_supported",
        "horizon_not_supported",
        "trigger_not_supported",
        "price_method_not_supported",
        "symbol_invalid",
        "price_not_whole_krw",
        "price_zone_invalid",
        "invalidation_not_below_limit",
        "quantity_not_whole",
        "notional_cap_exceeded",
        "row_expired",
        "account_unassigned",
        "position_invalid",
        "calendar_unknown",
        "session_closed",
        "plan_version_stale",
        "prior_order_status_unknown",
        "prior_order_working",
        "prior_intent_unsettled",
        "prior_fills_invalid",
        "no_remaining_quantity",
        "intent_invalid",
        "intent_conflict",
        # hk 8027: the account cannot pay for the buy (``not_funded``: the round ran
        # and this plan did not fit, or sits behind one that did not) or the cash is
        # not known (``cash_unknown``: nothing is issued, never read as 0).
        "not_funded",
        "cash_unknown",
        # hk 8027: another round holds the account's lock for the whole wait; nothing
        # was read or issued, and the trigger can be served again.
        "account_busy",
    }
)


class LevelPlanRefused(IssueRefused):
    """The plan version cannot be issued. ``code`` is in :data:`REFUSAL_CODES`;
    ``detail`` is closed, read-only context (intent ids, journal keys, reasons).
    """

    def __init__(self, code: str, detail: Mapping[str, Any] | None = None) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError(f"unknown level plan refusal {code!r}")
        super().__init__(code)
        self.detail: Mapping[str, Any] = dict(detail or {})


# --- ids and keys -----------------------------------------------------------


def level_plan_intent_id(
    market: str, symbol: str, plan_version: int, issue_day: date
) -> UUID:
    """One intent per plan *execution* per KST issue day.

    The identity is (market, symbol, plan version), not the plan row: a batch that
    restates the same plan keeps its version (hk 8003) and stores a new row, and a
    trigger that arrives through either row is the same trigger. Keyed by the row
    id it would mint a second intent, find the first intent's live order as a
    "working prior order" and cancel it. The version advances only when what the
    order does changes, which is when a new intent is wanted.
    """
    return uuid5(
        _NAMESPACE,
        f"level-plan:{market}:{symbol}:{plan_version}:{issue_day.isoformat()}",
    )


def submit_key(intent_id: UUID) -> str:
    """The journal key of the intent's one entry order.

    A function of the intent only — never of the trigger event, a receipt time or
    a quote — so a duplicate or reconnect redelivery of the same trigger reuses
    the key and E1 replays the first answer instead of sending again.
    """
    return f"lps:{intent_id}"


def cancel_key(intent_id: UUID, target_key: str) -> str:
    """The journal key of the cancel of one working order."""
    digest = hashlib.sha256(target_key.encode()).hexdigest()[:16]
    return f"lpx:{intent_id}:{digest}"


def trigger_child(intent: IntentSnapshot) -> SubmitChild:
    """The entry order of a level plan intent: all of it, at the plan's limit."""
    return SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=submit_key(intent.intent_id),
        quantity=intent.max_quantity,
        limit_price_krw=intent.limit_price_krw,
    )


# --- the row ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedRow:
    limit: int
    ceiling: int
    invalidation: int
    approved: int
    valid_until: datetime
    scoring_run_id: UUID


def _whole(value: Decimal | None, code: str) -> int:
    if value is None:
        raise LevelPlanRefused(code)
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise LevelPlanRefused(code) from exc
    if not number.is_finite() or number < 1 or number != number.to_integral_value():
        raise LevelPlanRefused(code)
    return int(number)


def check_row(row: LevelPlanRow, *, now: datetime) -> ParsedRow:
    """Pure: refuse a row the issuer must not trade, in a fixed order.

    The order is the order of :data:`REFUSAL_CODES`' meaning: what the row is,
    then what it asks for, then its numbers.
    """
    if row.state != "active":
        raise LevelPlanRefused("row_not_active", {"reason_code": row.reason_code})
    v2 = (
        row.session,
        row.venue,
        row.account_type,
        row.side,
        row.rule_version,
        row.horizon,
        row.trigger_kind,
        row.price_method,
        row.price_lower,
        row.price_upper,
    )
    if any(value is None for value in v2):
        raise LevelPlanRefused("row_not_v2")
    if row.scoring_run_id is None:
        raise LevelPlanRefused("scoring_run_missing")
    if row.account_type != ACCOUNT_TYPE or not row.mock_only:
        raise LevelPlanRefused("account_type_not_mock")
    if row.market != MARKET:
        raise LevelPlanRefused("market_not_supported")
    if row.venue != VENUE:
        raise LevelPlanRefused("venue_not_supported")
    if row.session != SESSION:
        raise LevelPlanRefused("session_not_supported")
    if row.side != SIDE:
        raise LevelPlanRefused("side_not_supported")
    if row.horizon != HORIZON:
        raise LevelPlanRefused("horizon_not_supported")
    if row.trigger_kind != TRIGGER_KIND:
        raise LevelPlanRefused("trigger_not_supported")
    if row.price_method != PRICE_METHOD:
        raise LevelPlanRefused("price_method_not_supported")
    if not _KRX_SYMBOL.fullmatch(row.symbol):
        raise LevelPlanRefused("symbol_invalid")

    limit = _whole(row.price_lower, "price_not_whole_krw")
    ceiling = _whole(row.price_upper, "price_not_whole_krw")
    invalidation = _whole(row.invalidation_price, "price_not_whole_krw")
    if ceiling < limit:
        raise LevelPlanRefused("price_zone_invalid")
    if invalidation >= limit:
        raise LevelPlanRefused("invalidation_not_below_limit")
    approved = _whole(row.quantity, "quantity_not_whole")
    if row.valid_until is None or row.valid_until.utcoffset() is None:
        raise LevelPlanRefused("row_expired")
    if row.valid_until <= now:
        raise LevelPlanRefused("row_expired")
    return ParsedRow(
        limit=limit,
        ceiling=ceiling,
        invalidation=invalidation,
        approved=approved,
        valid_until=row.valid_until,
        scoring_run_id=row.scoring_run_id,
    )


def build_level_plan_intent(
    *,
    row: LevelPlanRow,
    parsed: ParsedRow,
    account_ref: str,
    position: int,
    prior_filled_quantity: int,
    issue_day: date,
    session_close: datetime,
) -> LevelPlanIntentV3:
    """Pure: the intent for a checked row. Nothing here reads a clock."""
    if prior_filled_quantity < 0:
        raise LevelPlanRefused("prior_fills_invalid")
    quantity = parsed.approved - prior_filled_quantity
    if quantity < 1:
        raise LevelPlanRefused("no_remaining_quantity")
    if quantity * parsed.limit > MAX_INTENT_NOTIONAL_KRW:
        raise LevelPlanRefused("notional_cap_exceeded")
    if position < 0:
        raise LevelPlanRefused("position_invalid")
    slippage = min(
        MAX_SLIPPAGE_BPS, (parsed.ceiling - parsed.limit) * 10_000 // parsed.limit
    )
    # The earlier of the plan's own expiry and the issue day's session close: an
    # authorization that outlives the day is a standing permission, and the
    # store refuses more than 24 hours.
    expires_at = min(parsed.valid_until, session_close)
    rule_version = row.rule_version or ""
    try:
        return LevelPlanIntentV3.model_validate(
            {
                "schema_version": 3,
                "intent_id": level_plan_intent_id(
                    row.market, row.symbol, row.plan_version, issue_day
                ),
                "strategy": f"{RULE_PREFIX}{rule_version}",
                "account": "kis_mock",
                "venue": "krx",
                "symbol": row.symbol,
                "side": "buy",
                "max_quantity": quantity,
                "max_notional_krw": quantity * parsed.limit,
                "limit_price_krw": parsed.limit,
                "max_slippage_bps": int(slippage),
                "expires_at": expires_at,
                "inventory": {
                    "position_at_authorization": position,
                    "min_position_after": position,
                    "max_position_after": position + quantity,
                },
                "policy_version": rule_version,
                "authorization_ref": (
                    f"level-plan:{parsed.scoring_run_id}:{row.batch_id}:{row.plan_id}"
                ),
                "level_plan": {
                    "scoring_run_id": parsed.scoring_run_id,
                    "batch_id": row.batch_id,
                    "plan_id": row.plan_id,
                    "plan_version": row.plan_version,
                    "market": row.market,
                    "side": row.side,
                    "account_ref": account_ref,
                    "venue": row.venue,
                    "session": row.session,
                    "invalidation_price_krw": parsed.invalidation,
                },
            }
        )
    except ValidationError as exc:
        raise LevelPlanRefused("intent_invalid") from exc


# --- earlier orders -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PriorStatus:
    """What the journal and the ledger say about one earlier intent's orders."""

    intent_id: UUID
    reconciliation: Reconciliation
    #: The same plan lineage: a level plan intent of the same batch session date.
    same_lineage: bool
    #: The gateway's own ``prior_intent_unsettled`` rule for this intent: a send
    #: in flight, or an order without terminal ledger evidence. A journal "cancel
    #: accepted" does not settle an order; only the ledger does.
    unsettled: bool = False
    #: A level plan intent: the only kind this issuer replaces. An order of any
    #: other binding (a daily_plan row) is reported, never cancelled.
    ours: bool = True
    #: Why a follow-up cancel of its working order would be refused, ``None`` when
    #: it would be accepted (see :func:`cancel_blocker`).
    cancel_blocker: str | None = None


@dataclass(frozen=True, slots=True)
class PriorAssessment:
    unknown: tuple[PriorStatus, ...] = ()
    #: Working orders this issuer may cancel, as ``(status, order key)``.
    working: tuple[tuple[PriorStatus, str], ...] = ()
    #: Working orders it may not or cannot cancel: ``(status, order key, reason)``.
    blocked: tuple[tuple[PriorStatus, str, str], ...] = ()
    unsettled: tuple[PriorStatus, ...] = ()
    #: Execution-ledger fills of the same lineage; ``None`` when any is unknown.
    filled_quantity: int | None = 0


#: ``cancel_blocker`` / blocked reasons that mean "not ours to cancel", as opposed
#: to "its ledger does not yet prove it can be cancelled".
OTHER_BINDING: Final = "other_binding"


def cancel_blocker(
    children: Sequence[ChildSnapshot],
    evidence: LedgerEvidence,
    working: WorkingOrder,
) -> str | None:
    """Why the forwarder would refuse a follow-up cancel of this order, else ``None``.

    A cancel the forwarder refuses (``followup_refusal``) is still journaled, as
    ``uncertain`` under its deterministic key, and a key is never sent twice. So
    the earlier intent would read as unresolved for good and the symbol would stay
    at ``prior_order_status_unknown``. The cancel is therefore sent only when the
    ledger already proves what the forwarder needs: one row for the order's
    lineage (so it is the gateway's own order), still open, naming the journaled
    order number, with a remainder left to cancel.
    """
    by_key = {child.idempotency_key: child for child in children}
    target = by_key.get(working.key)
    if target is None or not _order_number(target.broker_order_id):
        return "order_not_numbered"
    rows = evidence.orders_by_root.get(_root_of(working.key, by_key), ())
    if not rows:
        return "ledger_row_missing"
    if len(rows) > 1:
        return "ledger_row_ambiguous"
    (row,) = rows
    if row.lifecycle_state not in OPEN_LEDGER_STATES:
        return "ledger_row_not_open"
    if _order_number(row.order_no) != _order_number(target.broker_order_id):
        return "ledger_order_number_mismatch"
    if row.lifecycle_state == "fill" and (
        row.filled_qty is None or row.filled_qty >= working.qty
    ):
        # The forwarder reads the remainder from the row's own fill estimate.
        return "remainder_unknown"
    return None


def assess_prior(statuses: list[PriorStatus]) -> PriorAssessment:
    """Pure: sort earlier intents into unknown, working, blocked, unsettled, fills."""
    unknown = tuple(s for s in statuses if not s.reconciliation.reconciled)
    working: list[tuple[PriorStatus, str]] = []
    blocked: list[tuple[PriorStatus, str, str]] = []
    for status in statuses:
        order = status.reconciliation.order
        if not status.reconciliation.reconciled or order is None:
            continue
        if not status.ours:
            blocked.append((status, order.key, OTHER_BINDING))
        elif status.cancel_blocker is not None:
            blocked.append((status, order.key, status.cancel_blocker))
        else:
            working.append((status, order.key))
    unsettled = tuple(
        s
        for s in statuses
        if s.reconciliation.reconciled
        and s.reconciliation.order is None
        and s.unsettled
    )
    if unknown:
        return PriorAssessment(
            unknown=unknown,
            working=tuple(working),
            blocked=tuple(blocked),
            unsettled=unsettled,
            filled_quantity=None,
        )
    filled = sum(s.reconciliation.filled_qty or 0 for s in statuses if s.same_lineage)
    return PriorAssessment(
        working=tuple(working),
        blocked=tuple(blocked),
        unsettled=unsettled,
        filled_quantity=filled,
    )


def _unknown_detail(assessment: PriorAssessment) -> dict[str, Any]:
    return {
        "intents": [
            {
                "intent_id": str(status.intent_id),
                "unresolved": [
                    {
                        "idempotency_key": item.idempotency_key,
                        "reason": item.reason.value,
                    }
                    for item in status.reconciliation.unresolved
                ],
            }
            for status in assessment.unknown
        ]
    }


# --- the issuer ---------------------------------------------------------------


class PlanSource(Protocol):
    async def plan(self, plan_id: int) -> LevelPlanRow | None: ...

    async def latest_version(self, *, market: str, symbol: str) -> int | None: ...

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None: ...

    async def other_intents(
        self, *, account_ref: str, symbol: str, venue: str, exclude: UUID
    ) -> list[PriorIntent]: ...

    async def account_buy_intents(self, *, since: datetime) -> list[PriorIntent]:
        """Every kis_mock buy intent, any symbol, that can still hold cash at ``since``."""
        ...


class EvidenceReader(Protocol):
    async def read(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> LedgerEvidence: ...


class IntentWriter(Protocol):
    async def store_intent(
        self, intent: LevelPlanIntentV3, *, now: datetime
    ) -> None: ...


class CancelOutcome(Protocol):
    status: str
    reason: str | None


CancelSender = Callable[[CancelChild], Awaitable[CancelOutcome]]


@dataclass(frozen=True, slots=True)
class IssueRequest:
    plan_id: int
    #: The broker-confirmed holding the intent assumes (inventory bound).
    position: int
    #: ``derive_account_ref("kis_mock", ...)``; ``None`` is refused, never guessed.
    account_ref: str | None


@dataclass(frozen=True, slots=True)
class IssueResult:
    intent_id: UUID
    #: ``False`` when an intent for this plan and day already existed.
    created: bool
    #: What was built (``None`` when an existing intent was returned as stored).
    intent: LevelPlanIntentV3 | None
    #: The intent as the journal reads it; the entry order is built from this.
    snapshot: IntentSnapshot
    prior_filled_quantity: int = 0
    #: How the account funded it (``None`` when an existing intent was returned: it
    #: was funded when it was issued, and holds its reservation already).
    funding: FundingEntry | None = None


def kis_mock_account_ref() -> str | None:
    """The lock-identity reference of the configured kis_mock account.

    ``derive_account_ref(account_mode, identifier)`` with the same ``SECRET_KEY``
    keyed digest the mandate and daily_plan evidence use; ``None`` (refused as
    ``account_unassigned``) when the account number or secret is missing.
    """
    from app.core.config import settings
    from app.services.mandate.account_ref import derive_account_ref

    identifier = getattr(settings, "kis_mock_account_no", None)
    if identifier is None:
        return None
    return derive_account_ref("kis_mock", str(identifier), secret=settings.SECRET_KEY)


def krx_session_close(day: date) -> tuple[str, datetime | None]:
    """``("open", close)`` for an XKRX session, else ``("closed"|"unknown", None)``."""
    from app.services.market_events.session_calendar import (
        regular_session_bounds,
        trading_session_status,
    )

    status = trading_session_status("kr", day)
    if status != "open":
        return status, None
    bounds = regular_session_bounds("kr", day)
    return ("open", None) if bounds is None else ("open", bounds[1])


@dataclass(frozen=True, slots=True)
class Prepared:
    """A plan version that passed every check except the account's cash."""

    request: IssueRequest
    row: LevelPlanRow
    account_ref: str
    intent: LevelPlanIntentV3
    prior_filled_quantity: int


async def _prepare(
    source: PlanSource,
    evidence: EvidenceReader,
    *,
    request: IssueRequest,
    now: datetime,
    cancel: CancelSender | None,
    session_close: Callable[[date], tuple[str, datetime | None]],
) -> Prepared | IssueResult:
    """Everything an issue checks before it needs the account's cash.

    The plan row, its version, the account, the session, an existing intent for the
    plan and day (returned as it is: one trigger, one intent), and the earlier orders
    on the symbol (read before any is cancelled). Raises :class:`LevelPlanRefused`.
    """
    if request.position < 0:
        raise LevelPlanRefused("position_invalid")
    row = await source.plan(request.plan_id)
    if row is None:
        raise LevelPlanRefused("plan_not_found")
    parsed = check_row(row, now=now)

    latest = await source.latest_version(market=row.market, symbol=row.symbol)
    if latest is None or latest > row.plan_version:
        raise LevelPlanRefused(
            "plan_version_stale",
            {"plan_version": row.plan_version, "latest_version": latest},
        )

    account_ref = request.account_ref
    if not account_ref or not _ACCOUNT_REF.fullmatch(account_ref):
        raise LevelPlanRefused("account_unassigned")

    issue_day = now.astimezone(_KST).date()
    status, close = session_close(issue_day)
    if status == "unknown":
        raise LevelPlanRefused("calendar_unknown")
    if close is None or now >= close:
        raise LevelPlanRefused("session_closed")

    intent_id = level_plan_intent_id(
        row.market, row.symbol, row.plan_version, issue_day
    )
    existing = await source.intent(intent_id)
    if existing is not None:
        # The intent binds the first row of this version that was issued; a row
        # that restates the same version is the same plan and the same intent.
        if existing.plan_version != row.plan_version or existing.symbol != row.symbol:
            raise LevelPlanRefused("intent_conflict")
        return IssueResult(
            intent_id=intent_id, created=False, intent=None, snapshot=existing
        )

    # Everything that does not depend on the remainder is decided before any order
    # can be cancelled: an intent that cannot be issued must not cost a working
    # order. Fills of the earlier order can only shrink the quantity, never below
    # one share, so a build at one share proves the rest of the intent (the schema,
    # the rule version, the price) and leaves out only the notional cap of the real
    # remainder, which the final build decides. A limit price above the cap fails
    # here: not even one share fits, so no remainder can cure it.
    build_level_plan_intent(
        row=row,
        parsed=parsed,
        account_ref=account_ref,
        position=request.position,
        prior_filled_quantity=parsed.approved - 1,
        issue_day=issue_day,
        session_close=close,
    )

    others = await source.other_intents(
        account_ref=account_ref,
        symbol=row.symbol,
        venue=row.venue or VENUE,
        exclude=intent_id,
    )
    statuses: list[PriorStatus] = []
    for other in others:
        # A child proven never sent (refused, or ended ``not_sent`` by the pre-send
        # guard when a newer version arrived between reservation and send) is not an
        # order: nothing to read, cancel or wait for. The gateway's own ``order_roots``
        # skips it, and read here it would look like a working order that can never be
        # cancelled and block every later version of the symbol for good.
        children = tuple(
            child for child in other.children if child.state not in NEVER_SENT_STATES
        )
        if not children:
            continue  # nothing was ever sent: nothing to read or cancel
        reading = await evidence.read(other.intent, children)
        reconciliation = build_reconciliation(children, reading)
        ours = other.intent.level_plan_id is not None
        blocker: str | None = None
        if reconciliation.reconciled and reconciliation.order is not None and ours:
            blocker = cancel_blocker(children, reading, reconciliation.order)
        statuses.append(
            PriorStatus(
                intent_id=other.intent.intent_id,
                reconciliation=reconciliation,
                same_lineage=(ours and other.batch_session_date == row.session_date),
                unsettled=intent_unsettled(children, terminal_roots(children, reading)),
                ours=ours,
                cancel_blocker=blocker,
            )
        )
    assessment = assess_prior(statuses)
    if assessment.unknown:
        # The status of an earlier order is not known: send nothing, cancel
        # nothing, issue nothing (a cancel of an order that may not exist, or a
        # new order beside one that may be live, are both worse than waiting).
        raise LevelPlanRefused(
            "prior_order_status_unknown", _unknown_detail(assessment)
        )
    if assessment.blocked:
        # A working order this issuer may not cancel (another binding's) or whose
        # ledger does not yet prove a cancel would be accepted. Nothing is sent
        # for any order: a partial replacement helps nobody.
        detail = {
            "blocked": [
                {
                    "intent_id": str(status_.intent_id),
                    "idempotency_key": key,
                    "reason": reason,
                }
                for status_, key, reason in assessment.blocked
            ],
            "cancels": [],
        }
        if all(reason == OTHER_BINDING for _, _, reason in assessment.blocked):
            raise LevelPlanRefused("prior_order_working", detail)
        raise LevelPlanRefused("prior_order_status_unknown", detail)
    if assessment.working:
        sent: list[str] = []
        if cancel is not None:
            for status_, target in assessment.working:
                child = CancelChild(
                    action="cancel",
                    intent_id=status_.intent_id,
                    idempotency_key=cancel_key(status_.intent_id, target),
                    target_idempotency_key=target,
                )
                outcome = await cancel(child)
                sent.append(f"{child.idempotency_key}:{outcome.status}")
        raise LevelPlanRefused(
            "prior_order_working",
            {
                "working": [
                    {"intent_id": str(s.intent_id), "idempotency_key": key}
                    for s, key in assessment.working
                ],
                "cancels": sent,
            },
        )

    if assessment.unsettled:
        # The journal may say a cancel was accepted, but only the ledger settles
        # an order. The gateway would refuse the new submit with the same code.
        raise LevelPlanRefused(
            "prior_intent_unsettled",
            {"intents": [str(s.intent_id) for s in assessment.unsettled]},
        )

    prior_filled = assessment.filled_quantity or 0
    intent = build_level_plan_intent(
        row=row,
        parsed=parsed,
        account_ref=account_ref,
        position=request.position,
        prior_filled_quantity=prior_filled,
        issue_day=issue_day,
        session_close=close,
    )
    return Prepared(
        request=request,
        row=row,
        account_ref=account_ref,
        intent=intent,
        prior_filled_quantity=prior_filled,
    )


@dataclass(frozen=True, slots=True)
class BatchEntry:
    """The outcome of one request of a round: an issue, or the refusal."""

    request: IssueRequest
    result: IssueResult | None = None
    refusal: LevelPlanRefused | None = None


async def reserved_for_account(
    source: PlanSource, evidence: EvidenceReader, *, now: datetime
) -> ReservedBook:
    """What every earlier buy intent of the mock account still holds.

    Each intent's hold is derived from its journal and the ledger evidence
    (:func:`held_notional`), so a cancel the ledger confirms releases it and a fill
    consumes it, and an intent whose order the evidence cannot place stays held.

    An intent bound to a level plan version that a newer version has replaced can
    never send again (the gateway refuses it as ``plan_version_stale`` at
    reservation and before every send), so its *unsent* hold is released (hk 8061).
    Only that part: an order it already sent keeps its hold until the ledger
    settles it. "Replaced" is the gateway's own predicate (the newest stored version
    of the intent's market and symbol is greater than the intent's), and anything
    that cannot be placed under it (no market for the venue, no stored version, a
    daily_plan binding) stays held.
    """
    latest: dict[tuple[str, str], int | None] = {}

    async def superseded(intent: IntentSnapshot) -> bool:
        if intent.level_plan_id is None or intent.plan_version is None:
            return False
        market = MARKET_OF_VENUE.get(intent.plan_venue or "")
        if market is None:
            return False
        slot = (market, intent.symbol)
        if slot not in latest:
            latest[slot] = await source.latest_version(
                market=market, symbol=intent.symbol
            )
        newest = latest[slot]
        return newest is not None and newest > intent.plan_version

    held = []
    for prior in await source.account_buy_intents(since=now - RESERVATION_LOOKBACK):
        # The same children the other readers pass: a child proven never sent is
        # not an order and has nothing to read.
        sent = tuple(c for c in prior.children if c.state not in NEVER_SENT_STATES)
        reading = await evidence.read(prior.intent, sent) if sent else LedgerEvidence()
        held.append(
            held_notional(
                prior.intent,
                prior.children,
                reading,
                now=now,
                superseded=await superseded(prior.intent),
            )
        )
    return reserved_book(held)


def _funding_entry(
    prepared: Prepared,
    *,
    round_id: UUID,
    now: datetime,
    outcome: str,
    reason: str,
    cash: CashRead | None,
    reserved: int | None,
    available: int | None,
    funded: bool,
) -> FundingEntry:
    row = prepared.row
    return FundingEntry(
        round_id=round_id,
        account_ref=prepared.account_ref,
        plan_id=row.plan_id,
        plan_version=row.plan_version,
        symbol=row.symbol,
        scoring_run_id=row.scoring_run_id,
        scoring_rank=row.scoring_rank,
        scoring_score=row.scoring_score,
        requested_krw=prepared.intent.max_notional_krw,
        outcome=outcome,
        reason=reason,
        cash_krw=None if cash is None else cash.orderable_krw,
        cash_read_at=None if cash is None else cash.read_at,
        reserved_krw=reserved,
        available_krw=available,
        intent_id=prepared.intent.intent_id if funded else None,
        decided_at=now,
    )


async def _fund_round(
    source: PlanSource,
    evidence: EvidenceReader,
    writer: IntentWriter,
    funding: Funding,
    lease: HeldLock,
    pending: Sequence[tuple[int, Prepared]],
    *,
    now: datetime,
) -> tuple[dict[int, BatchEntry], list[FundingEntry]]:
    """Fund the prepared plans of one account from its orderable cash, in rank order.

    The caller holds the account lock (``lease``). The cash is read once; the earlier
    intents' holds come out of the journal and ledger evidence after the lock was
    taken, so two rounds never fund from the same cash. The first plan that does not
    fit stops the round (strict priority), and an unknown cash funds nobody. Before
    each intent is stored the lease is asked whether the lock is still the round's
    own: if it is not, nothing more is stored (``account_busy``, ``lock_lost``) and
    nothing is recorded as a decision, because the figures the rest of the round
    would rest on may already be another round's.
    """
    results: dict[int, BatchEntry] = {}
    records: list[FundingEntry] = []
    round_id = uuid4()
    cash: CashRead | None = None
    cash_error: CashUnknown | None = None
    try:
        cash = check_fresh(await funding.cash.read(), now=now)
    except CashUnknown as unknown:
        cash_error = unknown
    reserved = 0
    if cash is not None:
        reserved = (await reserved_for_account(source, evidence, now=now)).total_krw
    available = None if cash is None else cash.orderable_krw - reserved
    # One trigger delivered twice in one round is one plan and one intent.
    ordered = order_candidates(
        list(pending),
        rank=lambda item: item[1].row.scoring_rank,
        score=lambda item: item[1].row.scoring_score,
        plan_id=lambda item: item[1].row.plan_id,
    )
    decided: dict[UUID, BatchEntry] = {}
    stopped = False
    lost = False
    for index, prepared in ordered:
        intent_id = prepared.intent.intent_id
        first = decided.get(intent_id)
        if first is not None:
            results[index] = BatchEntry(
                prepared.request,
                result=(
                    None
                    if first.result is None
                    else IssueResult(
                        intent_id=intent_id,
                        created=False,
                        intent=None,
                        snapshot=first.result.snapshot,
                    )
                ),
                refusal=first.refusal,
            )
            continue
        if lost:
            # The lock went away under an earlier plan of this round: what is left of
            # it was priced from figures that may already be another round's.
            entry = BatchEntry(
                prepared.request,
                refusal=LevelPlanRefused("account_busy", {"reason": "lock_lost"}),
            )
            decided[intent_id] = entry
            results[index] = entry
            continue
        need = prepared.intent.max_notional_krw
        if cash_error is not None or cash is None or available is None:
            reason = "cash_read_failed" if cash_error is None else cash_error.reason
            records.append(
                _funding_entry(
                    prepared,
                    round_id=round_id,
                    now=now,
                    outcome="cash_unknown",
                    reason=reason,
                    cash=None,
                    reserved=None,
                    available=None,
                    funded=False,
                )
            )
            entry = BatchEntry(
                prepared.request,
                refusal=LevelPlanRefused("cash_unknown", {"reason": reason}),
            )
        else:
            step = fit(requested_krw=need, available_krw=available, stopped=stopped)
            stopped = step.stopped
            if not step.funded:
                records.append(
                    _funding_entry(
                        prepared,
                        round_id=round_id,
                        now=now,
                        outcome="not_funded",
                        reason=step.reason,
                        cash=cash,
                        reserved=reserved,
                        available=available,
                        funded=False,
                    )
                )
                entry = BatchEntry(
                    prepared.request,
                    refusal=LevelPlanRefused(
                        "not_funded",
                        {
                            "reason": step.reason,
                            "requested_krw": need,
                            "available_krw": available,
                            "cash_krw": cash.orderable_krw,
                            "reserved_krw": reserved,
                            "scoring_rank": prepared.row.scoring_rank,
                        },
                    ),
                )
            else:
                try:
                    await lease.check()
                    await writer.store_intent(prepared.intent, now=now)
                except AccountLockLost:
                    lost = True
                    entry = BatchEntry(
                        prepared.request,
                        refusal=LevelPlanRefused(
                            "account_busy", {"reason": "lock_lost"}
                        ),
                    )
                except IntentConflict:
                    entry = BatchEntry(
                        prepared.request, refusal=LevelPlanRefused("intent_conflict")
                    )
                else:
                    available = step.available_krw
                    record = _funding_entry(
                        prepared,
                        round_id=round_id,
                        now=now,
                        outcome="funded",
                        reason=step.reason,
                        cash=cash,
                        reserved=reserved,
                        available=available + need,
                        funded=True,
                    )
                    records.append(record)
                    entry = BatchEntry(
                        prepared.request,
                        result=IssueResult(
                            intent_id=intent_id,
                            created=True,
                            intent=prepared.intent,
                            snapshot=snapshot_of_level_plan(prepared.intent),
                            prior_filled_quantity=prepared.prior_filled_quantity,
                            funding=record,
                        ),
                    )
        decided[intent_id] = entry
        results[index] = entry
    return results, records


async def issue_level_plan_intents(
    source: PlanSource,
    evidence: EvidenceReader,
    writer: IntentWriter,
    *,
    requests: Sequence[IssueRequest],
    now: datetime,
    funding: Funding,
    cancel: CancelSender | None = None,
    session_close: Callable[[date], tuple[str, datetime | None]] = krx_session_close,
) -> list[BatchEntry]:
    """Issue the intents of plans that triggered together, funded in rank order.

    Every request first passes the checks of :func:`_prepare` (policy, price and
    limits: nothing here is funded that could not be issued). The survivors of one
    account then share a funding round under that account's lock: ordered by scoring
    rank, each reserves its notional from the account's orderable cash less what the
    earlier intents still hold, and the first that does not fit ends the round. The
    result is in request order; a refusal never raises here.
    """
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    entries: dict[int, BatchEntry] = {}
    groups: dict[str, list[int]] = defaultdict(list)
    for index, request in enumerate(requests):
        ref = request.account_ref
        # An unusable account reference never reaches funding: ``_prepare`` refuses
        # it in its usual place, with no lock taken.
        groups[ref if ref and _ACCOUNT_REF.fullmatch(ref) else ""].append(index)

    async def prepare(indexes: Sequence[int]) -> list[tuple[int, Prepared]]:
        pending: list[tuple[int, Prepared]] = []
        for index in indexes:
            request = requests[index]
            try:
                prepared = await _prepare(
                    source,
                    evidence,
                    request=request,
                    now=now,
                    cancel=cancel,
                    session_close=session_close,
                )
            except LevelPlanRefused as refused:
                entries[index] = BatchEntry(request, refusal=refused)
                continue
            if isinstance(prepared, IssueResult):
                entries[index] = BatchEntry(request, result=prepared)
            else:
                pending.append((index, prepared))
        return pending

    for account_ref, indexes in groups.items():
        if not account_ref:
            await prepare(indexes)  # every one of these is refused
            continue
        async with AsyncExitStack() as stack:
            try:
                lease = await stack.enter_async_context(funding.lock.hold(account_ref))
            except AccountLockBusy:
                # Another round holds the account. Nothing was read or issued: the
                # caller's trigger is simply not served yet.
                for index in indexes:
                    entries[index] = BatchEntry(
                        requests[index], refusal=LevelPlanRefused("account_busy")
                    )
                continue
            pending = await prepare(indexes)
            if not pending:
                continue
            results, records = await _fund_round(
                source, evidence, writer, funding, lease, pending, now=now
            )
            entries.update(results)
            if funding.recorder is not None:
                try:
                    await funding.recorder.record(records)
                except Exception as exc:  # noqa: BLE001 - evidence, not authority
                    # The intents are stored: a record that cannot be written must
                    # not turn a funded round into an error, and must not be retried
                    # into a second reservation.
                    logger.warning(
                        "level plan funding decisions not recorded: error_class=%s",
                        type(exc).__name__,
                    )
    return [entries[index] for index in range(len(requests))]


async def issue_level_plan_intent(
    source: PlanSource,
    evidence: EvidenceReader,
    writer: IntentWriter,
    *,
    request: IssueRequest,
    now: datetime,
    funding: Funding,
    cancel: CancelSender | None = None,
    session_close: Callable[[date], tuple[str, datetime | None]] = krx_session_close,
) -> IssueResult:
    """Read the plan version, check the orders it would replace, fund and store it.

    One request of :func:`issue_level_plan_intents`. Raises :class:`LevelPlanRefused`
    (nothing stored) for anything not issuable, including ``not_funded`` and
    ``cash_unknown``.
    """
    (entry,) = await issue_level_plan_intents(
        source,
        evidence,
        writer,
        requests=[request],
        now=now,
        funding=funding,
        cancel=cancel,
        session_close=session_close,
    )
    if entry.refusal is not None:
        raise entry.refusal
    if entry.result is None:  # pragma: no cover - a BatchEntry has one of the two
        raise RuntimeError("batch entry has neither a result nor a refusal")
    return entry.result


__all__ = [
    "ACCOUNT_TYPE",
    "REFUSAL_CODES",
    "BatchEntry",
    "IssueRequest",
    "IssueResult",
    "LevelPlanRefused",
    "OTHER_BINDING",
    "PriorAssessment",
    "PriorStatus",
    "assess_prior",
    "build_level_plan_intent",
    "cancel_blocker",
    "cancel_key",
    "check_row",
    "issue_level_plan_intent",
    "issue_level_plan_intents",
    "kis_mock_account_ref",
    "krx_session_close",
    "level_plan_intent_id",
    "reserved_for_account",
    "submit_key",
    "trigger_child",
]
