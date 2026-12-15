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
  a closed code (:data:`REFUSAL_CODES`); nothing is stored. The live accounts take
  the same checks in their own shape (:class:`Scope`): ``kis_live`` keeps KRX and
  whole won (hk 8274/8219), ``toss_live`` (hk 8354) reads the US regular session at
  ``US`` with the plan's USD prices in whole cents and whole shares.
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

**NXT rows (hk 8459, decision ``decision/2026-12-05/at-8288-nxt-shared-journal``
D7).** A live ``kr_nxt`` buy row of session ``nxt_pre`` or ``nxt_after`` is issued
for ``kis_live`` only, with the same buy rule and refusals, as an NXT intent. It
expires at the earlier of the plan's expiry and the end of that session on the KST
issue day (08:50, 20:00; the trading day is the XKRX calendar's), and the P2
envelope the shared journal applies at the send edge is applied here first: the fixed
symbol list, the end date and the new-order window (``check_envelope``), the stored
NXT eligibility the P2 runner reads, and exactly ``p2_order_quantity(limit)`` shares.
An intent no claim could ever accept is refused before anything is stored, and so is
every NXT intent while either default-off NXT send switch is off or the P2 journal is
killed: it could not be sent, and its cash would stay held. NXT reduce rows are not
issued: E1 may sell only its own open P2 entry (D4).

**Reduce rows (hk 8063).** A held symbol's ``reduce`` row (hk 8003/8024: a limit sell
with a take-profit target leg and a protective stop leg) is issued as a *sell* intent
under the same rules, in the same kis_mock/KRX/krx_regular scope:

* the two price legs cannot be sent together, so each leg is its own intent, bound to
  the same scoring run, batch, plan row and version. The take-profit intent's floor is
  the target; the stop intent's floor is the row's bounded floor
  (``ceil_tick(stop * (1 - slippage))``), and its notional ceiling the stop. A child
  below the floor or above the ceiling is refused by the gateway (price bound,
  notional cap). The second leg cannot be sent while the first is working: the issuer
  cancels a working order first and refuses (``prior_order_working``) until the
  ledger shows the cancel confirmed, and the gateway's own ``prior_intent_unsettled``
  rule refuses a submit beside any order without terminal ledger evidence;
* the quantity is the broker-proven sellable quantity (supplied by the caller or
  resolved from the mock balance and reservations), bounded by the position and
  the plan quantity less what the same lineage already sold;
* a version is delivered one way only. ``pre_submit`` rests the take-profit limit at
  the broker once the regular session is open; ``trigger`` has Fillwire send when the
  best bid reaches the target with depth. The stop leg is a trigger in both modes
  (the issuer re-checks the book quote with the plan's own trigger rule). The mode is
  stored on the intent, and the other mode is refused for that version;
* a ``hold`` or ``watch`` row issues nothing, a superseded version never issues, an
  existing order is read before it is cancelled, and a duplicate or reconnect trigger
  returns the stored intent and reuses its journal key. A sell needs no cash, so it is
  not part of the funding round.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, Final, Protocol
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.schemas.execution_intent import (
    MAX_INTENT_NOTIONAL_KRW,
    MAX_SLIPPAGE_BPS,
    TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS,
    AlpacaPaperLevelPlanIntentV3,
    CancelChild,
    LevelPlanIntentV3,
    LevelPlanReduceIntentV3,
    LiveKisLevelPlanIntentV3,
    SubmitChild,
    TossLiveLevelPlanIntentV3,
    UpbitLevelPlanIntentV3,
    UpbitSubmitChild,
)
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
    _exposure_by_order,
    _root_of,
)
from app.services.execution_intent_gateway.kis_live_final_fill import LiveSettled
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
    Held,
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
    snapshot_of_level_plan_reduce,
    snapshot_of_upbit_level_plan,
)
from app.services.execution_intent_gateway.plan_issuer import IssueRefused
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    Reconciliation,
    WorkingOrder,
    _order_number,
    build_reconciliation,
)
from app.services.execution_intent_gateway.store import (
    IntentConflict,
    IntentNotStorable,
)
from app.services.kis_mock_runner.envelope import LOCKED_ENVELOPE
from app.services.level_plans import trigger_rules

logger = logging.getLogger(__name__)

_NAMESPACE: Final = UUID("8004c0de-0000-5000-8000-000000006939")
_KST = ZoneInfo("Asia/Seoul")
_KRX_SYMBOL = re.compile(r"^[0-9][0-9A-Z]{5}$")
_ACCOUNT_REF = re.compile(r"^(?:acct_[0-9a-f]{32}|[0-9a-f]{64})$")
_UPBIT_ACCOUNT_REF = re.compile(r"^upbit:upbit:[0-9a-f]{64}$")


def _account_ref_valid(account: str, ref: str | None) -> bool:
    pattern = _UPBIT_ACCOUNT_REF if account == "upbit_live" else _ACCOUNT_REF
    return bool(ref and pattern.fullmatch(ref))


#: What the issuer binds. Everything else is refused (``*_not_supported``).
MARKET: Final = "kr"
VENUE: Final = "KRX"
SESSION: Final = "krx_regular"
ACCOUNT_TYPE: Final = "mock"
#: hk 8459: the NXT level plan market a ``kis_live`` buy is also issued for. A test
#: pins the sessions to the level plan vocabulary and to the NXT forwarder's.
NXT_MARKET: Final = "kr_nxt"
NXT_VENUE: Final = "NXT"
NXT_SESSIONS: Final[frozenset[str]] = frozenset({"nxt_pre", "nxt_after"})
#: hk 8274: the accounts an intent can be issued for, and the plan row
#: ``account_type`` each binds. ``kis_live`` is the KRX regular session and (buys
#: only, hk 8459) the NXT sessions; its strategy must be ``live`` for market ``kr``
#: in the registry.
ACCOUNTS: Final[Mapping[str, str]] = {
    "kis_mock": "mock",
    "alpaca_paper": "mock",
    "kis_live": "live",
    # hk 8354: the Toss live US regular session. Same level plan binding, whole
    # USD cents in the ``*_krw`` fields, its strategy ``live`` for market ``us``.
    "toss_live": "live",
    "upbit_live": "live",
}
ALPACA_PAPER_ACCOUNT: Final = "alpaca_paper"
LIVE_ACCOUNT: Final = "kis_live"
TOSS_LIVE_ACCOUNT: Final = "toss_live"
UPBIT_LIVE_ACCOUNT: Final = "upbit_live"
#: The accounts whose orders are real: they settle by their own rule (the KIS final
#: fill, the Toss order detail), never by the mock ledger, and the issuer never
#: cancels their orders.
LIVE_ACCOUNTS: Final[frozenset[str]] = frozenset(
    {LIVE_ACCOUNT, TOSS_LIVE_ACCOUNT, UPBIT_LIVE_ACCOUNT}
)
#: The registry market a live account's strategy must be ``live`` for.
REGISTRY_MARKET: Final[Mapping[str, str]] = {
    "kis_live": "kr",
    "toss_live": "us",
    "upbit_live": "upbit",
    "alpaca_paper": "us",
}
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


def strategy_for_account(account: str, rule_version: str) -> str:
    if account == ALPACA_PAPER_ACCOUNT:
        return f"{RULE_PREFIX}{rule_version}.e1_alpaca"
    return f"{RULE_PREFIX}{rule_version}"


#: hk 8063: the reduce rule this issuer acts on (``trigger_rules``): the trigger
#: compares the best bid with the target (with depth) and the stop, and the order is a
#: limit at the best bid clamped into ``[floor, target]``. A test pins both literals.
REDUCE_SIDE: Final = "reduce"
REDUCE_TRIGGER_KIND: Final = "bid_target_or_stop"
REDUCE_PRICE_METHOD: Final = "limit_at_bid"
#: How a reduce plan version reaches the broker, exactly one per version.
DELIVERY_MODES: Final[frozenset[str]] = frozenset({"pre_submit", "trigger"})
#: The two price legs of a reduce row, one intent each.
LEGS: Final[frozenset[str]] = frozenset({"target", "stop"})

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
        "position_unproven",
        "protected_exceeds_position",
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
        # hk 8063 (reduce rows): the version is not delivered one way, the request
        # does not name a leg, the leg did not fire, or the sell quantity is not
        # proven. ``delivery_not_applicable``: a buy row takes none of these.
        "delivery_mode_required",
        "delivery_mode_unsupported",
        "delivery_mode_conflict",
        "delivery_not_applicable",
        "leg_required",
        "trigger_required",
        "trigger_not_fired",
        "session_not_open",
        "sellable_unproven",
        "reduce_bounds_invalid",
        # hk 8274 (kis_live): the request names no supported account, the row is not
        # a live row, or the registry does not show the strategy ``live`` for ``kr``
        # (``strategy_unavailable``: the registry could not be read).
        "account_not_supported",
        "account_type_not_live",
        "strategy_not_live",
        "strategy_unavailable",
        # hk 8353: the gateway store will not hold a live intent while the E1 KIS
        # live gate is off (``kis_live_disabled``). A closed answer, nothing stored.
        "kis_live_disabled",
        "upbit_live_disabled",
        "quote_unavailable",
        "quote_stale",
        # hk 8354 (toss_live): the row's or the request's market is not the US
        # regular session, or the row's symbol is not a US ticker; the intent's own
        # numbers cannot be expressed (a sub-cent US tick is not a whole cent), or
        # the Toss live path is off at the store (``toss_live_us_disabled``).
        "toss_live_us_disabled",
        "price_not_whole_cent",
        # hk 8217/8354: the Toss live buy does not fit its stage-one per-order
        # bound (1,500 USD = 150,000 cents): floor(cap / limit) whole shares, one
        # share only when the limit is at or below the cap.
        "stage_one_cap_exceeded",
        # hk 8459 (kis_live NXT): no path could send the intent, so nothing is stored
        # or funded: a default-off NXT send switch is off (``kis_live_nxt_disabled``),
        # or the P2 journal holds its permanent kill (``pilot_killed``).
        "kis_live_nxt_disabled",
        "pilot_killed",
        # hk 8459: the P2 shared journal's other closed answers, said before anything
        # is stored. ``pilot_envelope_refused``: outside the fixed P2 symbols, past
        # the P2 end date, no claim window left, or not NXT eligible.
        # ``pilot_order_terms_refused``: no order of exactly p2_order_quantity(limit)
        # shares is possible (the limit is above the P2 price cap, or less of the plan
        # is left than the P2 quantity).
        "pilot_envelope_refused",
        "pilot_order_terms_refused",
    }
)


def _not_storable(exc: IntentNotStorable) -> LevelPlanRefused:
    """The store's closed refusal of an intent, as the issuer's own closed answer.

    The store speaks in the gateway's refusal words; the ones it can say for a live
    intent (a live or NXT send switch is off, the registry does not show the strategy
    live) are issuer codes already. Anything else (an expiry outside the window) is
    an invalid intent. Nothing was stored in any case.
    """
    reason = str(exc)
    if reason in (
        "kis_live_disabled",
        "kis_live_nxt_disabled",
        "toss_live_us_disabled",
        "strategy_not_live",
        "strategy_unavailable",
        "plan_version_stale",
        "upbit_live_disabled",
        "quote_stale",
    ):
        return LevelPlanRefused(reason)
    return LevelPlanRefused("intent_invalid", {"reason": reason})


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


def reduce_intent_id(
    market: str, symbol: str, plan_version: int, issue_day: date, leg: str
) -> UUID:
    """One intent per reduce *leg* per plan version per KST issue day (hk 8063).

    The take-profit and the stop are separate intents because their orders cannot
    both be live: a second order under one intent would count against the same cap,
    and a cancelled order never frees it. The leg is part of the identity, the
    delivery mode is not: a version delivered both ways must find the same intent
    and be refused, not mint a second one.
    """
    return uuid5(
        _NAMESPACE,
        f"level-plan:{market}:{symbol}:{plan_version}:{issue_day.isoformat()}:{leg}",
    )


def trigger_child(
    intent: IntentSnapshot, *, price: int | None = None
) -> SubmitChild | UpbitSubmitChild:
    """The order of a level plan intent: all of it.

    A buy goes at the plan's limit. A reduce goes at ``price``: the take-profit
    target for a resting take-profit (the default, which is the intent's own limit),
    and for a stop leg the clamped best bid, which only the trigger knows.
    """
    if intent.account == UPBIT_LIVE_ACCOUNT:
        if intent.max_quantity_decimal is None:
            raise ValueError("an Upbit plan intent needs its decimal quantity")
        if price is not None and price != intent.limit_price_krw:
            raise ValueError("an Upbit plan order uses its issued price")
        return UpbitSubmitChild(
            action="submit",
            intent_id=intent.intent_id,
            idempotency_key=submit_key(intent.intent_id),
            quantity_decimal=format(intent.max_quantity_decimal, "f"),
            limit_price_krw=intent.limit_price_krw if price is None else price,
        )
    if intent.level_plan_side == REDUCE_SIDE:
        if price is None:
            if intent.level_plan_leg != "target":
                raise ValueError("a stop leg is sent at the triggered price")
            price = intent.limit_price_krw
        elif price < intent.limit_price_krw:
            raise ValueError("a reduce order is never priced below its floor")
        return SubmitChild(
            action="submit",
            intent_id=intent.intent_id,
            idempotency_key=submit_key(intent.intent_id),
            quantity=intent.max_quantity,
            limit_price_krw=price,
        )
    return SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=submit_key(intent.intent_id),
        quantity=intent.max_quantity,
        limit_price_krw=intent.limit_price_krw if price is None else price,
    )


# --- the row ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedRow:
    limit: int
    ceiling: int
    invalidation: int
    approved: int | Decimal
    valid_until: datetime
    scoring_run_id: UUID


def _whole(value: Decimal | None, code: str, *, scale: int = 1) -> int:
    """``value`` in whole units of the account's unit (``scale`` of them each).

    The KR accounts count whole won (``scale`` 1); the Toss account counts whole USD
    cents (``scale`` 100), because a tick below one cent (sub-dollar US names) cannot
    be expressed in the intent's integer columns and is refused, never rounded.
    """
    if value is None:
        raise LevelPlanRefused(code)
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise LevelPlanRefused(code) from exc
    if not number.is_finite() or number <= 0:
        raise LevelPlanRefused(code)
    scaled = number * scale
    if scaled != scaled.to_integral_value():
        raise LevelPlanRefused(code)
    if scaled < 1:
        raise LevelPlanRefused(code)
    return int(scaled)


def _plan_quantity(value: Decimal | None, account: str) -> int | Decimal:
    if account != UPBIT_LIVE_ACCOUNT:
        return _whole(value, "quantity_not_whole")
    if value is None:
        raise LevelPlanRefused("quantity_not_whole")
    try:
        number = Decimal(value)
        if (
            not number.is_finite()
            or number <= 0
            or number > 1_000_000
            or number != number.quantize(Decimal("0.00000001"))
        ):
            raise ValueError("invalid decimal quantity")
    except (InvalidOperation, ValueError) as exc:
        raise LevelPlanRefused("quantity_not_whole") from exc
    return number.quantize(Decimal("0.00000001"))


def _check_account_type(row: LevelPlanRow, account: str) -> None:
    if account in LIVE_ACCOUNTS:
        if row.account_type != ACCOUNTS[account] or row.mock_only:
            raise LevelPlanRefused("account_type_not_live")
        return
    if row.account_type != ACCOUNT_TYPE or not row.mock_only:
        raise LevelPlanRefused("account_type_not_mock")


@dataclass(frozen=True, slots=True)
class Scope:
    """What one account's plans look like, and the unit its numbers are in.

    The KR path is whole won; the Toss path is whole **USD cents** in the same
    ``*_krw`` fields and columns (hk 8354: the columns are shared, the unit is the
    account's). ``scale`` converts a plan price to the intent unit.
    """

    market: str
    plan_venue: str
    plan_sessions: frozenset[str]
    intent_venue: str
    symbol: re.Pattern[str]
    scale: int
    #: The refusal a price that is not whole in that unit gets.
    price_code: str
    #: The calendar market whose regular session bounds the intent's day.
    calendar_market: str
    #: The timezone of the issue day: the day an intent is minted for.
    day_zone: str
    #: hk 8459: the order is the P2 pilot's: its envelope, its eligibility, its
    #: quantity, and the plan session's own end instead of the calendar's close.
    p2_pilot: bool = False


_US_SYMBOL: Final = re.compile(r"^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$")
_KR_SCOPE: Final = Scope(
    market=MARKET,
    plan_venue=VENUE,
    plan_sessions=frozenset({SESSION}),
    intent_venue="krx",
    symbol=_KRX_SYMBOL,
    scale=1,
    price_code="price_not_whole_krw",
    calendar_market="kr",
    day_zone="Asia/Seoul",
)
_TOSS_SCOPE: Final = Scope(
    market="us",
    plan_venue="US",
    plan_sessions=frozenset({"us_regular"}),
    intent_venue="us",
    symbol=_US_SYMBOL,
    scale=100,
    price_code="price_not_whole_cent",
    calendar_market="us",
    day_zone="America/New_York",
)


_ALPACA_SCOPE: Final = replace(
    _TOSS_SCOPE, plan_sessions=frozenset({"us_pre", "us_regular", "us_post"})
)

_NXT_SCOPE: Final = Scope(
    market=NXT_MARKET,
    plan_venue=NXT_VENUE,
    plan_sessions=NXT_SESSIONS,
    intent_venue="nxt",
    symbol=_KRX_SYMBOL,
    scale=1,
    price_code="price_not_whole_krw",
    calendar_market="kr",
    day_zone="Asia/Seoul",
    p2_pilot=True,
)

_UPBIT_SCOPE: Final = Scope(
    market="upbit",
    plan_venue="UPBIT",
    plan_sessions=frozenset({"crypto_24h"}),
    intent_venue="upbit",
    symbol=re.compile(r"^KRW-[A-Z0-9]{2,10}$"),
    scale=1,
    price_code="price_not_whole_krw",
    calendar_market="upbit",
    day_zone="Asia/Seoul",
)


def scope_for(account: str, market: str | None = None) -> Scope:
    """The scope of ``account``'s plans. A ``kis_live`` plan of market ``kr_nxt``
    is the NXT scope (hk 8459); every other account reads such a row against the KR
    scope and refuses its market.
    """
    if account == UPBIT_LIVE_ACCOUNT:
        return _UPBIT_SCOPE
    if account == ALPACA_PAPER_ACCOUNT:
        return _ALPACA_SCOPE
    if account == TOSS_LIVE_ACCOUNT:
        return _TOSS_SCOPE
    if account == LIVE_ACCOUNT and market == NXT_MARKET:
        return _NXT_SCOPE
    return _KR_SCOPE


def check_row(
    row: LevelPlanRow, *, now: datetime, account: str = "kis_mock"
) -> ParsedRow:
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
    if row.scoring_link_error is not None:
        # hk 9129: the batch does not prove this run (closed reason in detail).
        raise LevelPlanRefused(
            "scoring_run_missing", {"batch_link": row.scoring_link_error}
        )
    _check_account_type(row, account)
    scope = scope_for(account, row.market)
    if row.market != scope.market:
        raise LevelPlanRefused("market_not_supported")
    if row.venue != scope.plan_venue:
        raise LevelPlanRefused("venue_not_supported")
    if row.session not in scope.plan_sessions:
        raise LevelPlanRefused("session_not_supported")
    if row.side != SIDE:
        raise LevelPlanRefused("side_not_supported")
    if row.horizon != HORIZON:
        raise LevelPlanRefused("horizon_not_supported")
    if row.trigger_kind != TRIGGER_KIND:
        raise LevelPlanRefused("trigger_not_supported")
    if row.price_method != PRICE_METHOD:
        raise LevelPlanRefused("price_method_not_supported")
    if not scope.symbol.fullmatch(row.symbol):
        raise LevelPlanRefused("symbol_invalid")

    limit = _whole(row.price_lower, scope.price_code, scale=scope.scale)
    ceiling = _whole(row.price_upper, scope.price_code, scale=scope.scale)
    invalidation = _whole(row.invalidation_price, scope.price_code, scale=scope.scale)
    if ceiling < limit:
        raise LevelPlanRefused("price_zone_invalid")
    if invalidation >= limit:
        raise LevelPlanRefused("invalidation_not_below_limit")
    approved = _plan_quantity(row.quantity, account)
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
    position: int | Decimal,
    prior_filled_quantity: int | Decimal,
    issue_day: date,
    session_close: datetime,
    account: str = "kis_mock",
    upbit_price: int | None = None,
) -> (
    LevelPlanIntentV3
    | LiveKisLevelPlanIntentV3
    | AlpacaPaperLevelPlanIntentV3
    | TossLiveLevelPlanIntentV3
    | UpbitLevelPlanIntentV3
):
    """Pure: the intent for a checked row. Nothing here reads a clock."""
    if prior_filled_quantity < 0:
        raise LevelPlanRefused("prior_fills_invalid")
    quantity = parsed.approved - prior_filled_quantity
    if quantity <= 0 or (account != UPBIT_LIVE_ACCOUNT and quantity < 1):
        raise LevelPlanRefused("no_remaining_quantity")
    scope = scope_for(account, row.market)
    if scope.p2_pilot:
        quantity = _p2_quantity(parsed.limit, remaining=quantity)
    if (
        account == TOSS_LIVE_ACCOUNT
        and quantity * parsed.limit > TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS
    ):
        # hk 8217/8354: one Toss order is floor(1,500 USD / limit) whole shares.
        # The schema and the DB CHECK carry the same bound; refusing here names it.
        raise LevelPlanRefused(
            "stage_one_cap_exceeded",
            {"notional_cents": quantity * parsed.limit},
        )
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
    if account == UPBIT_LIVE_ACCOUNT:
        if upbit_price is None or not 0 < upbit_price <= parsed.limit:
            raise LevelPlanRefused("quote_unavailable")
        if parsed.invalidation >= upbit_price:
            raise LevelPlanRefused("invalidation_not_below_limit")
        exact_quantity = Decimal(quantity)
        exact_position = Decimal(position)
        notional = int(
            (exact_quantity * upbit_price).to_integral_value(rounding=ROUND_CEILING)
        )
        try:
            return UpbitLevelPlanIntentV3.model_validate(
                {
                    "schema_version": 3,
                    "intent_id": level_plan_intent_id(
                        row.market, row.symbol, row.plan_version, issue_day
                    ),
                    "strategy": strategy_for_account(account, rule_version),
                    "account": account,
                    "venue": "upbit",
                    "execution_mode": "live",
                    "symbol": row.symbol,
                    "side": "buy",
                    "max_quantity_decimal": format(exact_quantity, "f"),
                    "max_notional_krw": notional,
                    "limit_price_krw": upbit_price,
                    "max_slippage_bps": 0,
                    "expires_at": expires_at,
                    "inventory": {
                        "position_at_authorization": format(exact_position, "f"),
                        "min_position_after": format(exact_position, "f"),
                        "max_position_after": format(
                            exact_position + exact_quantity, "f"
                        ),
                    },
                    "policy_version": rule_version,
                    "authorization_ref": f"level-plan:{parsed.scoring_run_id}:{row.batch_id}:{row.plan_id}",
                    "decision_ref": f"level-plan:{parsed.scoring_run_id}:{row.batch_id}:{row.plan_id}",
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
    if account == ALPACA_PAPER_ACCOUNT:
        model: Any = AlpacaPaperLevelPlanIntentV3
    elif account == TOSS_LIVE_ACCOUNT:
        model = TossLiveLevelPlanIntentV3
    elif account == LIVE_ACCOUNT:
        model = LiveKisLevelPlanIntentV3
    else:
        model = LevelPlanIntentV3
    try:
        return model.model_validate(
            {
                "schema_version": 3,
                "intent_id": level_plan_intent_id(
                    row.market, row.symbol, row.plan_version, issue_day
                ),
                "strategy": strategy_for_account(account, rule_version),
                "account": account,
                "venue": scope.intent_venue,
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


# --- the P2 envelope of an NXT row (hk 8459) ------------------------------------


def _p2_quantity(limit: int, *, remaining: int) -> int:
    """Exactly ``p2_order_quantity(limit)`` shares, never more than is left.

    The journal admits an NXT buy of that quantity only (and the E1 forwarder sends
    the intent's whole quantity), so a plan with fewer shares left cannot be sent at
    all and is refused rather than rounded either way.
    """
    from app.services.kis_live_p2_limits import p2_order_quantity

    try:
        quantity = p2_order_quantity(limit)
    except ValueError as exc:
        raise LevelPlanRefused("pilot_order_terms_refused", {"price": limit}) from exc
    if remaining < quantity:
        raise LevelPlanRefused(
            "pilot_order_terms_refused",
            {"quantity": quantity, "remaining": remaining},
        )
    return quantity


def nxt_session_end(session: str, day: date) -> datetime:
    """The end (UTC) of the NXT session on KST ``day``: the P2 window's close."""
    from app.services.kis_live_p2_evidence import session_deadlines

    noon = datetime.combine(day, time(12), _KST)
    return session_deadlines(session, noon).closes.astimezone(UTC)


async def _check_nxt_sendable(live: LiveFacts | None, *, now: datetime) -> None:
    """No NXT intent while no path could send it (it would only hold live cash).

    Both default-off NXT send switches must be on (the forwarder refuses every NXT
    send otherwise), and the P2 pilot must not be killed: a kill is permanent, so no
    claim could pass again. An unreadable journal is not an open one.
    """
    if live is None or live.nxt_send_enabled() is not True:
        raise LevelPlanRefused("kis_live_nxt_disabled")
    try:
        killed = await live.pilot_killed(now=now)
    except Exception as exc:  # noqa: BLE001 - unreadable is not open
        logger.warning("p2 journal read failed: %s", type(exc).__name__)
        raise LevelPlanRefused(
            "pilot_envelope_refused", {"reason": "pilot_journal_unreadable"}
        ) from exc
    if killed is not False:
        raise LevelPlanRefused("pilot_killed")


def check_p2_envelope(
    row: LevelPlanRow, *, now: datetime, expires_at: datetime
) -> None:
    """The shared journal's envelope, asked before the intent is stored.

    ``kis_live_p2_journal.check_envelope`` is what a claim passes at the send edge:
    the fixed symbols, the end date and, for a buy, the session's new-order window
    (its open up to 15 minutes before its end). The earliest instant this intent
    could be claimed is the later of ``now`` and the session's open; when the journal
    would refuse it there, or the intent expires first, no claim of it can pass.
    """
    from app.services.kis_live_p2_evidence import session_deadlines
    from app.services.kis_live_p2_journal import PilotJournalBlocked, check_envelope

    session = row.session or ""
    claim_at = max(now, session_deadlines(session, now).opens)
    if claim_at >= expires_at:
        raise LevelPlanRefused(
            "pilot_envelope_refused", {"reason": "expires_before_order_window"}
        )
    try:
        check_envelope(
            claim_at,
            {"symbol": row.symbol, "session": session, "side": SIDE, "origin": "e1"},
        )
    except PilotJournalBlocked as exc:
        raise LevelPlanRefused("pilot_envelope_refused", {"reason": str(exc)}) from exc


async def _check_nxt_eligible(
    live: LiveFacts | None, symbol: str, *, now: datetime
) -> None:
    """The P2 runner's eligibility rule. Unreadable is not eligible."""
    if live is None:
        raise LevelPlanRefused(
            "pilot_envelope_refused", {"reason": "nxt_eligibility_unreadable"}
        )
    try:
        eligible = await live.nxt_eligible(symbol, now=now)
    except Exception as exc:  # noqa: BLE001 - unreadable is not eligible
        logger.warning("nxt eligibility read failed: %s", type(exc).__name__)
        raise LevelPlanRefused(
            "pilot_envelope_refused", {"reason": "nxt_eligibility_unreadable"}
        ) from exc
    if eligible is not True:
        raise LevelPlanRefused("pilot_envelope_refused", {"reason": "nxt_ineligible"})


# --- the reduce row (hk 8063) ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedReduce:
    """A checked reduce row: its two price legs, all whole won."""

    #: The bounded protective floor: no order of the row is ever priced below it.
    floor: int
    stop: int
    target: int
    approved: int | Decimal
    valid_until: datetime
    scoring_run_id: UUID


_TRIGGER_KEYS: Final = (
    "quote_field",
    "target_price",
    "stop_price",
    "min_bid_depth",
    "session",
    "venue",
    "max_quote_age_seconds",
)


def _decimal_param(params: Mapping[str, Any], key: str) -> Decimal:
    try:
        value = Decimal(str(params[key]))
    except (KeyError, InvalidOperation, ValueError) as exc:
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": key}) from exc
    if not value.is_finite():
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": key})
    return value


def check_reduce_row(
    row: LevelPlanRow, *, now: datetime, account: str = "kis_mock"
) -> ParsedReduce:
    """Pure: refuse a reduce row the issuer must not trade, in a fixed order.

    The same order as :func:`check_row`: what the row is, what it asks for, its
    numbers. A ``hold`` or ``watch`` row is not active, so it stops at the first check
    and issues nothing. The Toss live path buys only (hk 8354): a reduce row is not
    a shape it issues, and nothing of it is read.
    """
    if account == TOSS_LIVE_ACCOUNT:
        raise LevelPlanRefused("side_not_supported", {"side": row.side})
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
    if row.scoring_link_error is not None:
        # hk 9129: the batch does not prove this run (closed reason in detail).
        raise LevelPlanRefused(
            "scoring_run_missing", {"batch_link": row.scoring_link_error}
        )
    _check_account_type(row, account)
    scope = scope_for(account, row.market)
    if row.market != scope.market or scope.p2_pilot:
        raise LevelPlanRefused("market_not_supported")
    if row.venue != scope.plan_venue:
        raise LevelPlanRefused("venue_not_supported")
    if row.session not in scope.plan_sessions:
        raise LevelPlanRefused("session_not_supported")
    if row.side != REDUCE_SIDE:
        raise LevelPlanRefused("side_not_supported")
    if row.horizon != HORIZON:
        raise LevelPlanRefused("horizon_not_supported")
    if row.trigger_kind != REDUCE_TRIGGER_KIND:
        raise LevelPlanRefused("trigger_not_supported")
    if row.price_method != REDUCE_PRICE_METHOD:
        raise LevelPlanRefused("price_method_not_supported")
    if not scope.symbol.fullmatch(row.symbol):
        raise LevelPlanRefused("symbol_invalid")

    floor = _whole(row.price_lower, scope.price_code, scale=scope.scale)
    target = _whole(row.price_upper, scope.price_code, scale=scope.scale)
    stop = _whole(row.stop_price, scope.price_code, scale=scope.scale)
    if not floor <= stop < target:
        raise LevelPlanRefused("price_zone_invalid")

    # The row's own record of its legs must agree: the trigger's target and stop, the
    # stored target, and the stop and slippage the floor was built from. A floor looser
    # than the declared slippage would let a protective order go below the bound.
    params = row.trigger_params or {}
    if any(key not in params for key in _TRIGGER_KEYS):
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "trigger_params"})
    if _decimal_param(params, "target_price") * scope.scale != target:
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "target_price"})
    if _decimal_param(params, "stop_price") * scope.scale != stop:
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "stop_price"})
    _decimal_param(params, "min_bid_depth")
    if row.sell_target_price is None or row.sell_target_price * scope.scale != target:
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "sell_target_price"})
    method = row.price_params or {}
    if _decimal_param(method, "stop_price") * scope.scale != stop:
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "price_params"})
    slippage = _decimal_param(method, "max_slippage_bps")
    if not 0 <= slippage < 10_000 or slippage != slippage.to_integral_value():
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "max_slippage_bps"})
    if floor * 10_000 < stop * (10_000 - int(slippage)):
        raise LevelPlanRefused("reduce_bounds_invalid", {"field": "floor"})

    approved = _plan_quantity(row.quantity, account)
    if row.valid_until is None or row.valid_until.utcoffset() is None:
        raise LevelPlanRefused("row_expired")
    if row.valid_until <= now:
        raise LevelPlanRefused("row_expired")
    return ParsedReduce(
        floor=floor,
        stop=stop,
        target=target,
        approved=approved,
        valid_until=row.valid_until,
        scoring_run_id=row.scoring_run_id,
    )


def check_delivery(request: IssueRequest) -> tuple[str, str]:
    """The request's delivery mode and leg, or the refusal that names what is missing."""
    delivery, leg = request.delivery, request.leg
    if delivery is None or delivery not in DELIVERY_MODES:
        raise LevelPlanRefused("delivery_mode_required", {"delivery": delivery})
    if leg is None or leg not in LEGS:
        raise LevelPlanRefused("leg_required", {"leg": leg})
    return delivery, leg


def check_sellable(
    position: int | Decimal,
    sellable: int | Decimal | None,
    *,
    account: str = "kis_mock",
) -> int | Decimal:
    """The broker-proven sellable quantity: a whole number between 0 and the position."""
    if account == UPBIT_LIVE_ACCOUNT:
        if (
            not isinstance(sellable, Decimal)
            or not sellable.is_finite()
            or not 0 <= sellable <= position
        ):
            raise LevelPlanRefused("sellable_unproven")
        return sellable
    if (
        isinstance(sellable, bool)
        or not isinstance(sellable, int)
        or sellable < 0
        or sellable > position
    ):
        raise LevelPlanRefused(
            "sellable_unproven", {"sellable": sellable, "position": position}
        )
    return sellable


def decide_order_price(
    row: LevelPlanRow,
    parsed: ParsedReduce,
    *,
    delivery: str,
    leg: str,
    quote: trigger_rules.Quote | None,
    now: datetime,
) -> int:
    """The price a leg's order is sent at; refuses a leg that did not fire.

    A resting take-profit (``pre_submit``) needs no quote: it waits at the target.
    Every other leg is a trigger, and the issuer re-reads the book quote with the
    plan's own trigger rule (``trigger_rules.evaluate``): the quote must be from the
    plan's session and venue and fresh, and it must fire *this* leg. The order price
    is the best bid clamped into ``[floor, target]``, so a protective order is never
    priced below the bounded floor.
    """
    if delivery == "pre_submit" and leg == "target":
        return parsed.target
    if quote is None:
        raise LevelPlanRefused("trigger_required", {"delivery": delivery, "leg": leg})
    scope = scope_for(ALPACA_PAPER_ACCOUNT if row.market == "us" else "kis_mock")
    decision = trigger_rules.evaluate(
        trigger_kind=REDUCE_TRIGGER_KIND,
        trigger_params={k: str(v) for k, v in (row.trigger_params or {}).items()},
        price_lower=Decimal(parsed.floor) / scope.scale,
        price_upper=Decimal(parsed.target) / scope.scale,
        quote=quote,
        now=now,
    )
    if decision.action != "fire":
        raise LevelPlanRefused(
            "trigger_not_fired", {"action": decision.action, "reason": decision.reason}
        )
    if decision.leg != leg or decision.order_price is None:
        raise LevelPlanRefused(
            "trigger_not_fired", {"reason": "leg_mismatch", "fired": decision.leg}
        )
    return _whole(decision.order_price, scope.price_code, scale=scope.scale)


def build_reduce_intent(
    *,
    row: LevelPlanRow,
    parsed: ParsedReduce,
    account_ref: str,
    position: int | Decimal,
    sellable: int | Decimal,
    prior_filled_quantity: int | Decimal,
    issue_day: date,
    session_close: datetime,
    delivery: str,
    leg: str,
    account: str = "kis_mock",
    order_price: int | None = None,
) -> (
    LevelPlanReduceIntentV3
    | LiveKisLevelPlanIntentV3
    | AlpacaPaperLevelPlanIntentV3
    | UpbitLevelPlanIntentV3
):
    """Pure: the sell intent of one leg of a checked reduce row. Reads no clock.

    The quantity is the plan's planned quantity less what the same lineage already
    sold, and no more than the broker-proven sellable quantity, which is itself no
    more than the position.
    """
    if prior_filled_quantity < 0:
        raise LevelPlanRefused("prior_fills_invalid")
    if (
        position <= 0
        or (account != UPBIT_LIVE_ACCOUNT and position < 1)
        or not 0 <= sellable <= position
    ):
        raise LevelPlanRefused("position_invalid")
    quantity = min(parsed.approved - prior_filled_quantity, sellable)
    if quantity <= 0 or (account != UPBIT_LIVE_ACCOUNT and quantity < 1):
        raise LevelPlanRefused("no_remaining_quantity")
    floor_price, ceiling = (
        (parsed.target, parsed.target)
        if leg == "target"
        else (parsed.floor, parsed.stop)
    )
    cap_remaining = Decimal(0)
    if account == UPBIT_LIVE_ACCOUNT:
        cap = min(MAX_INTENT_NOTIONAL_KRW, LOCKED_ENVELOPE.max_single_notional_krw)
        cap_quantity = (Decimal(cap) / Decimal(ceiling)).quantize(
            Decimal("0.00000001"), rounding=ROUND_FLOOR
        )
        original_quantity = Decimal(quantity)
        quantity = min(original_quantity, cap_quantity)
        cap_remaining = original_quantity - quantity
        if quantity <= 0:
            raise LevelPlanRefused("no_remaining_quantity")
    if quantity * ceiling > MAX_INTENT_NOTIONAL_KRW:
        raise LevelPlanRefused("notional_cap_exceeded")
    expires_at = min(parsed.valid_until, session_close)
    rule_version = row.rule_version or ""
    if account == UPBIT_LIVE_ACCOUNT:
        if order_price is None or not floor_price <= order_price <= ceiling:
            raise LevelPlanRefused("trigger_not_fired", {"reason": "invalid_price"})
        exact_quantity = Decimal(quantity)
        exact_position = Decimal(position)
        notional = int(
            (exact_quantity * ceiling).to_integral_value(rounding=ROUND_CEILING)
        )
        try:
            return UpbitLevelPlanIntentV3.model_validate(
                {
                    "schema_version": 3,
                    "intent_id": reduce_intent_id(
                        row.market, row.symbol, row.plan_version, issue_day, leg
                    ),
                    "strategy": strategy_for_account(account, rule_version),
                    "account": account,
                    "venue": "upbit",
                    "execution_mode": "live",
                    "symbol": row.symbol,
                    "side": "sell",
                    "max_quantity_decimal": format(exact_quantity, "f"),
                    "cap_remaining_quantity_decimal": (
                        format(cap_remaining, "f") if cap_remaining else None
                    ),
                    "max_notional_krw": notional,
                    "limit_price_krw": order_price,
                    "max_slippage_bps": 0,
                    "expires_at": expires_at,
                    "inventory": {
                        "position_at_authorization": format(exact_position, "f"),
                        "min_position_after": format(
                            exact_position - exact_quantity, "f"
                        ),
                        "max_position_after": format(exact_position, "f"),
                    },
                    "policy_version": rule_version,
                    "authorization_ref": f"level-plan-reduce:{parsed.scoring_run_id}:{row.batch_id}:{row.plan_id}:{leg}",
                    "decision_ref": f"level-plan-reduce:{parsed.scoring_run_id}:{row.batch_id}:{row.plan_id}:{leg}",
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
                        "leg": leg,
                        "delivery": delivery,
                    },
                }
            )
        except ValidationError as exc:
            raise LevelPlanRefused("intent_invalid") from exc
    scope = scope_for(account, row.market)
    if account == ALPACA_PAPER_ACCOUNT:
        model: Any = AlpacaPaperLevelPlanIntentV3
        if order_price is not None:
            if not floor_price <= order_price <= ceiling:
                raise LevelPlanRefused("trigger_not_fired", {"reason": "invalid_price"})
            floor_price = ceiling = order_price
    elif account == LIVE_ACCOUNT:
        model = LiveKisLevelPlanIntentV3
    else:
        model = LevelPlanReduceIntentV3
    try:
        return model.model_validate(
            {
                "schema_version": 3,
                "intent_id": reduce_intent_id(
                    row.market, row.symbol, row.plan_version, issue_day, leg
                ),
                "strategy": strategy_for_account(account, rule_version),
                "account": account,
                "venue": scope.intent_venue,
                "symbol": row.symbol,
                "side": "sell",
                "max_quantity": quantity,
                "max_notional_krw": quantity * ceiling,
                "limit_price_krw": floor_price,
                "max_slippage_bps": 0,
                "expires_at": expires_at,
                "inventory": {
                    "position_at_authorization": position,
                    "min_position_after": position - quantity,
                    "max_position_after": position,
                },
                "policy_version": rule_version,
                "authorization_ref": (
                    f"level-plan-reduce:{parsed.scoring_run_id}:{row.batch_id}:"
                    f"{row.plan_id}:{leg}"
                ),
                "level_plan": {
                    "scoring_run_id": parsed.scoring_run_id,
                    "batch_id": row.batch_id,
                    "plan_id": row.plan_id,
                    "plan_version": row.plan_version,
                    "market": row.market,
                    "side": row.side,
                    "leg": leg,
                    "delivery": delivery,
                    "account_ref": account_ref,
                    "venue": row.venue,
                    "session": row.session,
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
    #: The same plan lineage: a level plan intent of the same batch session date (a
    #: buy), or of the same plan version (a reduce, hk 8063).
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
    #: hk 8063: the earlier intent's side. Only fills of the same side reduce the
    #: remainder of a new intent: a buy that filled is already in the position a sell
    #: is issued against, and a sell that filled is already out of it.
    side: str = "buy"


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


def assess_prior(
    statuses: list[PriorStatus], *, side: str | None = None
) -> PriorAssessment:
    """Pure: sort earlier intents into unknown, working, blocked, unsettled, fills.

    ``side`` names the side of the intent being issued: only earlier intents of that
    side count toward its remainder (``None`` counts every side).
    """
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
    filled = sum(
        s.reconciliation.filled_qty or 0
        for s in statuses
        if s.same_lineage and (side is None or s.side == side)
    )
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

    async def account_buy_intents(
        self, *, since: datetime, account: str = "kis_mock"
    ) -> list[PriorIntent]:
        """Every buy intent of ``account``, any symbol, that can still hold cash."""
        ...


class LiveFacts(Protocol):
    """hk 8274: what a ``kis_live`` issue reads besides the plan and the journal."""

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        """Whether the registry shows ``strategy`` at stage ``live`` for ``market``."""
        ...

    async def settled(self, roots: Sequence[str]) -> Mapping[str, LiveSettled]:
        """The order roots settled by a recorded final fill that still equals the
        ledger (:func:`kis_live_final_fill.read_live_settlement`)."""
        ...

    async def nxt_eligible(self, symbol: str, *, now: datetime) -> bool:
        """hk 8459: the stored universe marks ``symbol`` NXT eligible, not
        suspended, with a fresh flag (the P2 runner's rule)."""
        ...

    def nxt_send_enabled(self) -> bool:
        """hk 8459: both default-off NXT send switches are on."""
        ...

    async def pilot_killed(self, *, now: datetime) -> bool:
        """hk 8459: the P2 journal holds its ``kill`` event."""
        ...


class TossFacts(Protocol):
    """hk 8354: what a ``toss_live`` issue reads besides the plan and the journal."""

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        """Whether the registry shows ``strategy`` at stage ``live`` for ``market``."""
        ...

    async def settled(self, orders: Mapping[str, str]) -> Mapping[str, object]:
        """The order roots settled by terminal Toss order detail that still equals
        the ledger (:func:`toss_live_final_fill.read_toss_settlement`), by the
        Toss ``orderId`` each root recorded."""
        ...


def session_close_for(
    account: str,
    day: date,
    given: Callable[[date], tuple[str, datetime | None]],
    *,
    nxt_session: str | None = None,
) -> tuple[str, datetime | None]:
    """The account's own session close for ``day``.

    A live Toss intent is bounded by the XNYS regular session, not by the KRX one
    the route's default reads: the two calendars disagree about holidays and about
    the daily close. A caller that passed its own ``session_close`` (the tests, the
    CLI) keeps it for every account, so the parameter stays the single seam.

    hk 8459: an NXT intent takes only the trading day from that calendar; on an open
    day its close is the end of its own NXT session (:func:`nxt_session_end`).
    """
    if account == UPBIT_LIVE_ACCOUNT:
        return "open", datetime.combine(day + timedelta(days=1), time.min, _KST)
    if account == TOSS_LIVE_ACCOUNT and given is krx_session_close:
        return toss_live_session_close(day)
    status, close = given(day)
    if nxt_session is not None and status == "open":
        return status, nxt_session_end(nxt_session, day)
    return status, close


#: hk 8463: how long after the XNYS regular close a ``post``-enabled Toss intent may
#: still be sent: the XNYS after-hours end (16:00 -> 20:00 ET). The forwarder sends
#: only inside the Toss calendar's own after-market window, so this is an outer bound.
US_POST_SESSION_SPAN: Final = timedelta(hours=4)


def toss_live_session_close(
    day: date, environment: Mapping[str, str] | None = None
) -> tuple[str, datetime | None]:
    """The close bounding a live Toss US intent issued on ``day`` (hk 8354, 8463).

    The XNYS regular close, or, when the operator listed ``post`` in
    ``EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_SESSIONS``, that close plus
    :data:`US_POST_SESSION_SPAN`. ``pre`` needs nothing here: a pre-market issue is
    already before the regular close of the same ET day.
    """
    import os

    from app.services.execution_intent_gateway.live_authority import (
        toss_live_us_extended_sessions,
    )

    status, close = us_session_close(day)
    env = os.environ if environment is None else environment
    if close is not None and "post" in toss_live_us_extended_sessions(env):
        return status, close + US_POST_SESSION_SPAN
    return status, close


class EvidenceReader(Protocol):
    async def read(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> LedgerEvidence: ...


class IntentWriter(Protocol):
    async def store_intent(
        self,
        intent: (
            LevelPlanIntentV3
            | LevelPlanReduceIntentV3
            | LiveKisLevelPlanIntentV3
            | AlpacaPaperLevelPlanIntentV3
            | TossLiveLevelPlanIntentV3
            | UpbitLevelPlanIntentV3
        ),
        *,
        now: datetime,
        quote_observed_at: datetime | None = None,
        quote_max_age_seconds: int | None = None,
    ) -> None: ...


class CancelOutcome(Protocol):
    status: str
    reason: str | None


CancelSender = Callable[[CancelChild], Awaitable[CancelOutcome]]
ReduceQuantityReader = Callable[
    [str, int | None, int | None], Awaitable[tuple[int, int]]
]


@dataclass(frozen=True, slots=True)
class IssueRequest:
    plan_id: int
    #: The broker-confirmed holding the intent assumes (inventory bound).
    position: int
    #: ``derive_account_ref("kis_mock", ...)``; ``None`` is refused, never guessed.
    account_ref: str | None
    #: A reduce row only (hk 8063); a buy row takes none of these four.
    #: How the plan version is delivered, ``pre_submit`` or ``trigger``.
    delivery: str | None = None
    #: Which price leg this request is for, ``target`` or ``stop``.
    leg: str | None = None
    #: The broker-proven sellable quantity: the position less every open sell order.
    sellable: int | None = None
    #: The book quote that fired the leg (every leg but a resting take-profit).
    quote: trigger_rules.Quote | None = None
    #: hk 8274: ``kis_mock`` (default) or ``kis_live``. ``account_ref`` must be the
    #: reference of this account (``derive_account_ref(account, ...)``).
    account: str = "kis_mock"
    #: The mock reduce HTTP caller omitted position rather than asserting zero.
    resolve_position: bool = False


@dataclass(frozen=True, slots=True)
class IssueResult:
    intent_id: UUID
    #: ``False`` when an intent for this plan and day already existed.
    created: bool
    #: What was built (``None`` when an existing intent was returned as stored).
    intent: (
        LevelPlanIntentV3
        | LevelPlanReduceIntentV3
        | LiveKisLevelPlanIntentV3
        | UpbitLevelPlanIntentV3
        | None
    )
    #: The intent as the journal reads it; the entry order is built from this.
    snapshot: IntentSnapshot
    prior_filled_quantity: int | Decimal = 0
    #: How the account funded it (``None`` when an existing intent was returned: it
    #: was funded when it was issued, and holds its reservation already).
    funding: FundingEntry | None = None
    #: A reduce intent built now: the price its order is sent at (the target for a
    #: resting take-profit, the clamped best bid for a triggered leg). ``None`` for a
    #: buy and for an existing intent, whose order was priced when it first fired.
    order_price: int | None = None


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


def kis_live_account_ref() -> str | None:
    """The reference the live forwarder compares an intent's account with (hk 8352).

    ``kis_live_p2_adapter.configured_account_reference`` is the function
    ``KisLiveForwarder`` calls at reservation and again at the send edge, so an
    intent issued with this reference is the only kind that forwarder accepts. An
    account that cannot be resolved is ``None`` (refused as ``account_unassigned``),
    never a guess.
    """
    from app.services.kis_live_p2_adapter import configured_account_reference

    try:
        return configured_account_reference()
    except Exception as exc:  # noqa: BLE001 - an unreadable account is unassigned
        logger.warning(
            "kis_live account reference unavailable: error_class=%s",
            type(exc).__name__,
        )
        return None


def toss_live_account_ref() -> str | None:
    """The account reference a live Toss intent is issued with (hk 8354).

    ``toss_live_us_forwarder.configured_account_reference`` is the function the
    forwarder compares an order's account with at the send edge, so an intent
    issued with this reference is the only kind that forwarder accepts. It is the
    forwarder's own HMAC (:func:`toss_live_us_forwarder.account_reference`) of the
    Toss client identity and the pinned account sequence. An account that cannot be
    resolved is ``None`` (refused as ``account_unassigned``), never a guess.
    """
    from app.services.execution_intent_gateway.toss_live_us_forwarder import (
        configured_account_reference,
    )

    try:
        return configured_account_reference()
    except Exception as exc:  # noqa: BLE001 - an unreadable account is unassigned
        logger.warning(
            "toss_live account reference unavailable: error_class=%s",
            type(exc).__name__,
        )
        return None


def session_close(market: str, day: date) -> tuple[str, datetime | None]:
    """``("open", close)`` for a regular session, else ``("closed"|"unknown", None)``.

    ``market`` is the calendar's: ``kr`` (XKRX) or ``us`` (XNYS, early closes
    honored). The close is UTC.
    """
    from app.services.market_events.session_calendar import (
        regular_session_bounds,
        trading_session_status,
    )

    status = trading_session_status(market, day)
    if status != "open":
        return status, None
    bounds = regular_session_bounds(market, day)
    return ("open", None) if bounds is None else ("open", bounds[1])


def session_open(market: str, day: date) -> datetime | None:
    """The regular session's open on ``day`` (UTC); ``None`` when it is not a session."""
    from app.services.market_events.session_calendar import (
        regular_session_bounds,
        trading_session_status,
    )

    if trading_session_status(market, day) != "open":
        return None
    bounds = regular_session_bounds(market, day)
    return None if bounds is None else bounds[0]


def krx_session_close(day: date) -> tuple[str, datetime | None]:
    """``("open", close)`` for an XKRX session, else ``("closed"|"unknown", None)``."""
    return session_close("kr", day)


def krx_session_open(day: date) -> datetime | None:
    """The regular session's open on ``day``; ``None`` when it is not a session day."""
    return session_open("kr", day)


def us_session_close(day: date) -> tuple[str, datetime | None]:
    """``("open", close)`` for an XNYS regular session (hk 8354)."""
    return session_close("us", day)


def us_session_open(day: date) -> datetime | None:
    """The XNYS regular session's open on ``day`` (hk 8354)."""
    return session_open("us", day)


@dataclass(frozen=True, slots=True)
class Prepared:
    """A plan version that passed every check except the account's cash."""

    request: IssueRequest
    row: LevelPlanRow
    account_ref: str
    intent: (
        LevelPlanIntentV3
        | LevelPlanReduceIntentV3
        | LiveKisLevelPlanIntentV3
        | AlpacaPaperLevelPlanIntentV3
        | TossLiveLevelPlanIntentV3
        | UpbitLevelPlanIntentV3
    )
    prior_filled_quantity: int | Decimal
    #: A reduce only: the price its order is sent at.
    order_price: int | None = None
    quote_observed_at: datetime | None = None
    quote_max_age_seconds: int | None = None


async def _upbit_buy_quote(
    symbol: str, *, limit: int, clock: Callable[[], datetime]
) -> tuple[int, datetime]:
    """One server-read best ask, validated and rounded down at issue time."""
    from app.core.upbit_tick import upbit_krw_tick
    from app.services.upbit_orderbook import fetch_orderbook

    try:
        async with asyncio.timeout(5):
            book = await fetch_orderbook(symbol)
        if not isinstance(book, dict) or book.get("market") != symbol:
            raise ValueError("market mismatch")
        timestamp = book.get("timestamp")
        units = book.get("orderbook_units")
        if type(timestamp) is not int or not isinstance(units, list) or not units:
            raise ValueError("missing orderbook")
        if not isinstance(units[0], dict):
            raise ValueError("missing best ask")
        raw_ask = units[0].get("ask_price")
        if raw_ask is None or isinstance(raw_ask, bool):
            raise ValueError("missing best ask")
        ask = Decimal(str(raw_ask))
        if not ask.is_finite() or ask <= 0:
            raise ValueError("invalid best ask")
        seconds, millis = divmod(timestamp, 1000)
        observed = datetime.fromtimestamp(seconds, tz=UTC) + timedelta(
            milliseconds=millis
        )
        current = clock()
        if current.utcoffset() is None:
            raise ValueError("clock has no timezone")
        age = current.astimezone(UTC) - observed
        if age < timedelta(0) or age > timedelta(seconds=5):
            raise LevelPlanRefused("quote_stale")
        price = min(Decimal(limit), ask)
        tick = upbit_krw_tick(price)
        price = (price / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        if price < 1 or price != price.to_integral_value():
            raise ValueError("unrepresentable price")
        return int(price), observed
    except LevelPlanRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing quote cannot issue
        raise LevelPlanRefused("quote_unavailable") from exc


async def _upbit_buy_fee(symbol: str) -> Decimal:
    """The conservative current taker/maker buy fee for this account and market."""
    from app.services.brokers.upbit.client import order_chance

    try:
        async with asyncio.timeout(5):
            chance = await order_chance(symbol)
        if not isinstance(chance, dict) or not isinstance(chance.get("market"), dict):
            raise ValueError("missing chance")
        if chance["market"].get("id") != symbol:
            raise ValueError("market mismatch")
        rates = []
        for key in ("bid_fee", "maker_bid_fee"):
            value = chance.get(key)
            if value is None or isinstance(value, bool):
                raise ValueError("missing fee")
            rate = Decimal(str(value))
            if not rate.is_finite() or not 0 <= rate <= 1:
                raise ValueError("invalid fee")
            rates.append(rate)
        return max(rates)
    except Exception as exc:  # noqa: BLE001 - a fee that cannot be read is unknown cash
        raise CashUnknown("cash_read_failed") from exc


def _with_buy_fee(principal: int, rate: Decimal) -> int:
    return int(
        (Decimal(principal) * (1 + rate)).to_integral_value(rounding=ROUND_CEILING)
    )


async def _prepare(
    source: PlanSource,
    evidence: EvidenceReader,
    *,
    request: IssueRequest,
    now: datetime,
    cancel: CancelSender | None,
    session_close: Callable[[date], tuple[str, datetime | None]],
    session_open: Callable[[date], datetime | None] = krx_session_open,
    live: LiveFacts | None = None,
    toss: TossFacts | None = None,
    reduce_quantities: ReduceQuantityReader | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Prepared | IssueResult:
    """Everything an issue checks before it needs the account's cash.

    The plan row, its version, the account, the session, an existing intent for the
    plan and day (returned as it is: one trigger, one intent), and the earlier orders
    on the symbol (read before any is cancelled). Raises :class:`LevelPlanRefused`.
    A reduce row (hk 8063) takes the same path with a sell's own checks.
    """
    if request.account not in ACCOUNTS:
        raise LevelPlanRefused("account_not_supported", {"account": request.account})
    account = request.account
    position = request.position
    if position < 0:
        raise LevelPlanRefused("position_invalid")
    row = await source.plan(request.plan_id)
    if row is None:
        raise LevelPlanRefused("plan_not_found")
    reduce = row.side == REDUCE_SIDE
    parsed_buy: ParsedRow | None = None
    parsed_reduce: ParsedReduce | None = None
    if reduce:
        parsed_reduce = check_reduce_row(row, now=now, account=account)
    else:
        parsed_buy = check_row(row, now=now, account=account)
        if (
            request.delivery is not None
            or request.leg is not None
            or request.sellable is not None
            or request.quote is not None
        ):
            raise LevelPlanRefused("delivery_not_applicable")

    latest = await source.latest_version(market=row.market, symbol=row.symbol)
    if latest is None or latest > row.plan_version:
        raise LevelPlanRefused(
            "plan_version_stale",
            {"plan_version": row.plan_version, "latest_version": latest},
        )

    account_ref = request.account_ref
    if not _account_ref_valid(account, account_ref):
        raise LevelPlanRefused("account_unassigned")

    facts: LiveFacts | TossFacts | None = None
    if account in LIVE_ACCOUNTS or account == ALPACA_PAPER_ACCOUNT:
        # hk 8274/8354: only a strategy the registry shows ``live`` for the
        # account's market (``kr`` for KIS, ``us`` for Toss). Read here, under the
        # account lock, before anything is read or cancelled; the gateway reads it
        # again at reservation and holds it through the send.
        facts = toss if account in (TOSS_LIVE_ACCOUNT, ALPACA_PAPER_ACCOUNT) else live
        if facts is None:
            raise LevelPlanRefused("strategy_unavailable")
        market = REGISTRY_MARKET[account]
        strategy = strategy_for_account(account, row.rule_version or "")
        try:
            is_live = await facts.strategy_live(strategy, market=market)
        except Exception as exc:  # noqa: BLE001 - unreadable authority fails closed
            logger.warning("strategy read failed: error_class=%s", type(exc).__name__)
            raise LevelPlanRefused("strategy_unavailable") from exc
        if not is_live:
            raise LevelPlanRefused(
                "strategy_not_live", {"strategy": strategy, "market": market}
            )

    delivery: str | None = None
    leg: str | None = None
    sellable = 0
    resolve = reduce_quantities is not None and (
        account == UPBIT_LIVE_ACCOUNT
        or (reduce and account == ALPACA_PAPER_ACCOUNT)
        or (
            reduce
            and account == "kis_mock"
            and (request.resolve_position or request.sellable is None)
        )
    )
    if reduce:
        if position < 1 and not (
            resolve
            and (
                request.resolve_position
                or account in (UPBIT_LIVE_ACCOUNT, ALPACA_PAPER_ACCOUNT)
            )
        ):
            raise LevelPlanRefused("position_invalid")
        delivery, leg = check_delivery(request)
        if account == UPBIT_LIVE_ACCOUNT and delivery != "trigger":
            raise LevelPlanRefused("delivery_mode_unsupported", {"delivery": delivery})
        if not resolve:
            sellable = check_sellable(position, request.sellable, account=account)

    scope = scope_for(account, row.market)
    issue_day = now.astimezone(ZoneInfo(scope.day_zone)).date()
    status, close = session_close_for(
        account,
        issue_day,
        session_close,
        nxt_session=row.session if scope.p2_pilot else None,
    )
    if account == ALPACA_PAPER_ACCOUNT:
        from app.services.level_plan_mock_executor.alpaca_adapter import (
            ET,
            POST_CLOSE,
            us_session,
        )

        if us_session(now) != row.session:
            raise LevelPlanRefused("session_closed")
        status, close = us_session_close(issue_day)
        if row.session == "us_pre":
            close = us_session_open(issue_day)
        elif row.session == "us_post":
            close = datetime.combine(issue_day, POST_CLOSE, ET)
    if status == "unknown":
        raise LevelPlanRefused("calendar_unknown")
    if close is None or now >= close:
        raise LevelPlanRefused("session_closed")
    if (
        reduce
        and delivery == "pre_submit"
        and leg == "target"
        and account != ALPACA_PAPER_ACCOUNT
    ):
        # A resting take-profit is placed only when the regular session is open.
        opened = (
            datetime.combine(issue_day, time.min, _KST)
            if account == UPBIT_LIVE_ACCOUNT
            else session_open(issue_day)
        )
        if opened is None:
            raise LevelPlanRefused("calendar_unknown")
        if now < opened:
            raise LevelPlanRefused("session_not_open", {"opens_at": opened.isoformat()})

    if reduce:
        assert leg is not None and delivery is not None and parsed_reduce is not None
        intent_id = reduce_intent_id(
            row.market, row.symbol, row.plan_version, issue_day, leg
        )
    else:
        intent_id = level_plan_intent_id(
            row.market, row.symbol, row.plan_version, issue_day
        )
    existing = await source.intent(intent_id)
    if existing is not None:
        # The intent binds the first row of this version that was issued; a row
        # that restates the same version is the same plan and the same intent.
        if existing.plan_version != row.plan_version or existing.symbol != row.symbol:
            raise LevelPlanRefused("intent_conflict")
        # hk 9129: the reused intent binds its own first row; that row's batch
        # must prove its scoring run too, not only the row asked for now.
        if (
            existing.level_plan_id is not None
            and existing.level_plan_id != row.plan_id
        ):
            bound = await source.plan(existing.level_plan_id)
            if bound is None or bound.scoring_run_id is None:
                raise LevelPlanRefused("scoring_run_missing")
            if bound.scoring_link_error is not None:
                raise LevelPlanRefused(
                    "scoring_run_missing", {"batch_link": bound.scoring_link_error}
                )
        if reduce and existing.level_plan_delivery != delivery:
            # The version was delivered the other way first: not this way too.
            raise LevelPlanRefused(
                "delivery_mode_conflict",
                {
                    "delivery": delivery,
                    "version_delivery": existing.level_plan_delivery,
                },
            )
        return IssueResult(
            intent_id=intent_id,
            created=False,
            intent=None,
            snapshot=existing,
            order_price=(
                existing.limit_price_krw
                if reduce and account == UPBIT_LIVE_ACCOUNT
                else None
            ),
        )

    if scope.p2_pilot:
        # hk 8459: an intent the shared P2 journal could never admit is refused
        # before anything else is read and before it is stored.
        assert parsed_buy is not None
        await _check_nxt_sendable(live, now=now)
        check_p2_envelope(row, now=now, expires_at=min(parsed_buy.valid_until, close))
        await _check_nxt_eligible(live, row.symbol, now=now)

    order_price: int | None = None
    if reduce:
        assert leg is not None and delivery is not None and parsed_reduce is not None
        # The leg must fire (the resting take-profit needs no quote) before anything
        # else is touched: a leg that did not fire must not cost a working order.
        order_price = decide_order_price(
            row,
            parsed_reduce,
            delivery=delivery,
            leg=leg,
            quote=request.quote,
            now=clock() if account in LIVE_ACCOUNTS else now,
        )

    others: Sequence[PriorIntent] | None = None
    prior_evidence: dict[UUID, LedgerEvidence] = {}
    if account == ALPACA_PAPER_ACCOUNT and reduce and resolve:
        # The paper journal backs strategy-owned inventory. Refresh the prior
        # orders before sizing the reduce leg. Cancellation is decided below.
        others = await source.other_intents(
            account_ref=account_ref,
            symbol=row.symbol,
            venue=row.venue or scope.plan_venue,
            exclude=intent_id,
        )
        for other in others:
            if other.intent.account == ALPACA_PAPER_ACCOUNT:
                prior_evidence[other.intent.intent_id] = await evidence.read(
                    other.intent, other.children
                )

    if resolve:
        assert reduce_quantities is not None
        position, sellable = await reduce_quantities(
            row.symbol,
            None if request.resolve_position else position,
            request.sellable,
        )
        if reduce and (
            position <= 0 or (account != UPBIT_LIVE_ACCOUNT and position < 1)
        ):
            raise LevelPlanRefused("position_invalid")
        if reduce:
            sellable = check_sellable(position, sellable, account=account)

    if (
        account == UPBIT_LIVE_ACCOUNT or (account == ALPACA_PAPER_ACCOUNT and reduce)
    ) and reduce_quantities is None:
        raise LevelPlanRefused("sellable_unproven")

    # Everything that does not depend on the remainder is decided before any order
    # can be cancelled: an intent that cannot be issued must not cost a working
    # order. Fills of the earlier order can only shrink the quantity, never below
    # one share, so a build at one share proves the rest of the intent (the schema,
    # the rule version, the price) and leaves out only the notional cap of the real
    # remainder, which the final build decides. A limit price above the cap fails
    # here: not even one share fits, so no remainder can cure it.
    if reduce and account != UPBIT_LIVE_ACCOUNT:
        assert leg is not None and delivery is not None and parsed_reduce is not None
        build_reduce_intent(
            row=row,
            parsed=parsed_reduce,
            account_ref=account_ref,
            position=position,
            sellable=1,
            prior_filled_quantity=parsed_reduce.approved - 1,
            issue_day=issue_day,
            session_close=close,
            delivery=delivery,
            leg=leg,
            account=account,
        )
    elif not reduce and account != UPBIT_LIVE_ACCOUNT:
        assert parsed_buy is not None
        build_level_plan_intent(
            row=row,
            parsed=parsed_buy,
            account_ref=account_ref,
            position=position,
            # A P2 order is exactly p2_order_quantity(limit), so its smallest
            # buildable remainder is the whole plan, not one share.
            prior_filled_quantity=0 if scope.p2_pilot else parsed_buy.approved - 1,
            issue_day=issue_day,
            session_close=close,
            account=account,
        )

    if others is None:
        others = await source.other_intents(
            account_ref=account_ref,
            symbol=row.symbol,
            venue=row.venue or scope.plan_venue,
            exclude=intent_id,
        )
    if reduce:
        for other in others:
            # A version is delivered one way, whatever the day or the leg.
            if (
                other.intent.level_plan_side == REDUCE_SIDE
                and other.intent.plan_version == row.plan_version
                and other.intent.level_plan_delivery != delivery
            ):
                raise LevelPlanRefused(
                    "delivery_mode_conflict",
                    {
                        "delivery": delivery,
                        "version_delivery": other.intent.level_plan_delivery,
                        "intent_id": str(other.intent.intent_id),
                    },
                )
    if request.account == UPBIT_LIVE_ACCOUNT:
        prior_filled = await _upbit_prior_filled(live, others, row=row, reduce=reduce)
        if reduce and resolve:
            # Read holdings again after the prior fills: a sibling that filled
            # between the two reads lowered the balance after the first read.
            assert reduce_quantities is not None
            position, again = await reduce_quantities(
                row.symbol,
                None if request.resolve_position else position,
                request.sellable,
            )
            if position <= 0:
                raise LevelPlanRefused("position_invalid")
            sellable = min(sellable, check_sellable(position, again, account=account))
    elif request.account == TOSS_LIVE_ACCOUNT:
        prior_filled = await _toss_prior_filled(toss, others, row=row, reduce=reduce)
    elif request.account == LIVE_ACCOUNT:
        prior_filled = await _live_prior_filled(live, others, row=row, reduce=reduce)
    else:
        prior_filled = await _mock_prior_filled(
            evidence,
            others,
            row=row,
            reduce=reduce,
            cancel=cancel,
            prior_evidence=prior_evidence,
        )
    if reduce:
        assert leg is not None and delivery is not None and parsed_reduce is not None
        quote_observed_at = None
        quote_max_age_seconds = None
        if (account in LIVE_ACCOUNTS or account == ALPACA_PAPER_ACCOUNT) and not (
            delivery == "pre_submit" and leg == "target"
        ):
            # Account, holdings and prior-order reads may all wait after the
            # first trigger check. Recheck at the time the result is prepared.
            order_price = decide_order_price(
                row,
                parsed_reduce,
                delivery=delivery,
                leg=leg,
                quote=request.quote,
                now=clock(),
            )
            assert request.quote is not None
            quote_observed_at = request.quote.observed_at
            quote_max_age_seconds = int(row.trigger_params["max_quote_age_seconds"])
        reduce_intent = build_reduce_intent(
            row=row,
            parsed=parsed_reduce,
            account_ref=account_ref,
            position=position,
            sellable=sellable,
            prior_filled_quantity=prior_filled,
            issue_day=issue_day,
            session_close=close,
            delivery=delivery,
            leg=leg,
            account=account,
            order_price=order_price,
        )
        return Prepared(
            request=request,
            row=row,
            account_ref=account_ref,
            intent=reduce_intent,
            prior_filled_quantity=prior_filled,
            order_price=order_price,
            quote_observed_at=quote_observed_at,
            quote_max_age_seconds=quote_max_age_seconds,
        )
    assert parsed_buy is not None
    upbit_price: int | None = None
    quote_observed_at: datetime | None = None
    if account == UPBIT_LIVE_ACCOUNT:
        upbit_price, quote_observed_at = await _upbit_buy_quote(
            row.symbol, limit=parsed_buy.limit, clock=clock
        )
    intent = build_level_plan_intent(
        row=row,
        parsed=parsed_buy,
        account_ref=account_ref,
        position=position,
        prior_filled_quantity=prior_filled,
        issue_day=issue_day,
        session_close=close,
        account=account,
        upbit_price=upbit_price,
    )
    return Prepared(
        request=request,
        row=row,
        account_ref=account_ref,
        intent=intent,
        prior_filled_quantity=prior_filled,
        quote_observed_at=quote_observed_at,
    )


async def _mock_prior_filled(
    evidence: EvidenceReader,
    others: Sequence[PriorIntent],
    *,
    row: LevelPlanRow,
    reduce: bool,
    cancel: CancelSender | None,
    prior_evidence: dict[UUID, LedgerEvidence] | None = None,
) -> int:
    """The earlier kis_mock orders on the symbol: refuse, cancel, or their fills."""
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
        reading = (
            prior_evidence.get(other.intent.intent_id)
            if prior_evidence is not None
            else None
        )
        if reading is None:
            reading = await evidence.read(other.intent, children)
        reconciliation = build_reconciliation(children, reading)
        ours = other.intent.level_plan_id is not None
        blocker: str | None = None
        terminal = terminal_roots(children, reading)
        paper = other.intent.account == ALPACA_PAPER_ACCOUNT
        if reconciliation.reconciled and reconciliation.order is not None and ours:
            if paper:
                from app.services.execution_intent_gateway.alpaca_paper_forwarder import (
                    with_paper_order_id,
                )

                order = reconciliation.order
                rows = reading.orders_by_root.get(order.key, ())
                if len(rows) == 1:
                    children = tuple(
                        with_paper_order_id(child, rows[0].order_no)
                        if child.idempotency_key == order.key
                        else child
                        for child in children
                    )
            blocker = cancel_blocker(children, reading, reconciliation.order)
        unsettled = (
            not terminal or not all(terminal.values())
            if paper
            else intent_unsettled(children, terminal)
        )
        statuses.append(
            PriorStatus(
                intent_id=other.intent.intent_id,
                reconciliation=reconciliation,
                same_lineage=(
                    ours
                    and (
                        # A reduce row's quantity is held less reserved at its own
                        # build, so a re-plan after a fill already starts from the
                        # smaller holding: only fills under the *same version* are
                        # still to be taken off. A buy re-plan restores its budget,
                        # so its remainder is counted per batch day.
                        other.intent.plan_version == row.plan_version
                        if reduce
                        else other.batch_session_date == row.session_date
                    )
                ),
                unsettled=unsettled,
                ours=ours,
                cancel_blocker=blocker,
                side=other.intent.side,
            )
        )
    assessment = assess_prior(statuses, side="sell" if reduce else "buy")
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
    return prior_filled


async def _upbit_prior_filled(
    facts: Any,
    others: Sequence[PriorIntent],
    *,
    row: LevelPlanRow,
    reduce: bool,
) -> Decimal:
    """A prior Upbit order stays unsettled until its own final broker evidence."""
    filled = Decimal(0)
    side = "sell" if reduce else "buy"
    for prior in others:
        submits = [
            child
            for child in prior.children
            if child.action == "submit" and child.state not in NEVER_SENT_STATES
        ]
        if not submits:
            continue
        try:
            settled = await facts.upbit_settled(prior.intent, submits)
        except Exception as exc:  # noqa: BLE001 - missing evidence is not settlement
            raise LevelPlanRefused(
                "prior_order_status_unknown", {"reason": "settlement_unreadable"}
            ) from exc
        if any(child.idempotency_key not in settled for child in submits):
            raise LevelPlanRefused(
                "prior_intent_unsettled", {"intent_id": str(prior.intent.intent_id)}
            )
        same_lineage = prior.intent.level_plan_id is not None and (
            prior.intent.plan_version == row.plan_version
            if reduce
            else prior.batch_session_date == row.session_date
        )
        if same_lineage and prior.intent.side == side:
            filled += sum(
                (settled[child.idempotency_key] for child in submits), Decimal(0)
            )
    return filled


async def _live_prior_filled(
    live: LiveFacts | None,
    others: Sequence[PriorIntent],
    *,
    row: LevelPlanRow,
    reduce: bool,
) -> int:
    """hk 8274: the earlier kis_live orders on the symbol, by rule A only.

    Every order root of every earlier live intent must be settled by a recorded
    final fill that still equals the ledger; a ``sending``/``uncertain`` child is
    resolved only through its root's fact. Anything else refuses the issue
    (``prior_intent_unsettled``). This issuer never cancels a live order. The fills
    of the same lineage and side, as the facts give them, reduce the new quantity.
    """
    from app.services.execution_intent_gateway.kis_live_final_fill import (
        live_intent_unsettled,
        live_order_roots,
    )

    side = "sell" if reduce else "buy"
    unsettled: list[str] = []
    filled = 0
    for other in others:
        children = tuple(
            child for child in other.children if child.state not in NEVER_SENT_STATES
        )
        if not children:
            continue
        roots = sorted(live_order_roots(children))
        if live is None:
            raise LevelPlanRefused(
                "prior_order_status_unknown", {"reason": "live_facts_unavailable"}
            )
        try:
            settled = await live.settled(roots)
        except Exception as exc:  # noqa: BLE001 - unreadable is not settled
            logger.warning("live settlement read failed: %s", type(exc).__name__)
            raise LevelPlanRefused(
                "prior_order_status_unknown", {"reason": "settlement_unreadable"}
            ) from exc
        if live_intent_unsettled(children, settled):
            unsettled.append(str(other.intent.intent_id))
            continue
        same_lineage = other.intent.level_plan_id is not None and (
            other.intent.plan_version == row.plan_version
            if reduce
            else other.batch_session_date == row.session_date
        )
        if same_lineage and other.intent.side == side:
            filled += sum(settled[root].final_filled_qty for root in roots)
    if unsettled:
        raise LevelPlanRefused("prior_intent_unsettled", {"intents": unsettled})
    return filled


async def _toss_prior_filled(
    toss: TossFacts | None,
    others: Sequence[PriorIntent],
    *,
    row: LevelPlanRow,
    reduce: bool,
) -> int:
    """hk 8354: the earlier toss_live orders on the symbol, by terminal detail only.

    Every order root of every earlier live intent must be settled: terminal Toss
    order detail (``FILLED``/``CANCELED``/``REJECTED`` with ``filledQuantity``)
    agreeing with ``execution_ledger_in_effect``. An ACK with an empty ledger is an
    order that may still fill, so it refuses the issue (``prior_intent_unsettled``)
    and is never read as zero. This issuer never cancels a live order. The fills of
    the same lineage and side, as the facts give them, reduce the new quantity.
    """
    from app.services.execution_intent_gateway.kis_live_final_fill import (
        live_intent_unsettled,
        live_order_roots,
    )
    from app.services.execution_intent_gateway.toss_live_final_fill import (
        toss_order_ids_of,
    )

    side = "sell" if reduce else "buy"
    unsettled: list[str] = []
    filled = 0
    for other in others:
        children = tuple(
            child for child in other.children if child.state not in NEVER_SENT_STATES
        )
        if not children:
            continue
        roots = sorted(live_order_roots(children))
        if toss is None:
            raise LevelPlanRefused(
                "prior_order_status_unknown", {"reason": "toss_facts_unavailable"}
            )
        try:
            settled = await toss.settled(toss_order_ids_of(children, roots))
        except Exception as exc:  # noqa: BLE001 - unreadable is not settled
            logger.warning("toss settlement read failed: %s", type(exc).__name__)
            raise LevelPlanRefused(
                "prior_order_status_unknown", {"reason": "settlement_unreadable"}
            ) from exc
        if live_intent_unsettled(children, settled):
            unsettled.append(str(other.intent.intent_id))
            continue
        same_lineage = other.intent.level_plan_id is not None and (
            other.intent.plan_version == row.plan_version
            if reduce
            else other.batch_session_date == row.session_date
        )
        if same_lineage and other.intent.side == side:
            filled += sum(settled[root].final_filled_qty for root in roots)
    if unsettled:
        raise LevelPlanRefused("prior_intent_unsettled", {"intents": unsettled})
    return filled


@dataclass(frozen=True, slots=True)
class BatchEntry:
    """The outcome of one request of a round: an issue, or the refusal."""

    request: IssueRequest
    result: IssueResult | None = None
    refusal: LevelPlanRefused | None = None


async def reserved_for_account(
    source: PlanSource,
    evidence: EvidenceReader,
    *,
    now: datetime,
    account: str = "kis_mock",
    live: LiveFacts | None = None,
    toss: TossFacts | None = None,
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
        # The gateway's own mapping (``SqlPlanFacts.latest_change_seq``): a live
        # NXT intent is versioned under market ``kr_nxt`` (hk 8459).
        market = (
            NXT_MARKET
            if intent.account == LIVE_ACCOUNT and intent.plan_venue == NXT_VENUE
            else MARKET_OF_VENUE.get(intent.plan_venue or "")
        )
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
    if account == UPBIT_LIVE_ACCOUNT:
        if live is None:
            raise LevelPlanRefused("prior_order_status_unknown")
        for prior in await source.account_buy_intents(
            since=datetime.min.replace(tzinfo=UTC), account=account
        ):
            if prior.intent.execution_mode == "shadow":
                continue
            if prior.intent.execution_mode != "live":
                raise LevelPlanRefused("prior_order_status_unknown")
            held.append(
                await _held_upbit(
                    prior,
                    now=now,
                    superseded=await superseded(prior.intent),
                    facts=live,
                )
            )
        return reserved_book(held)
    if account in LIVE_ACCOUNTS:
        settle = _settler(account, "live_facts_unavailable", live=live, toss=toss)
        for prior in await source.account_buy_intents(
            since=now - RESERVATION_LOOKBACK, account=account
        ):
            held.append(
                await _held_live(
                    prior,
                    now=now,
                    superseded=await superseded(prior.intent),
                    settle=settle,
                )
            )
        return reserved_book(held)
    since = now - RESERVATION_LOOKBACK
    priors = (
        await source.account_buy_intents(since=since)
        if account == "kis_mock"
        else await source.account_buy_intents(since=since, account=account)
    )
    for prior in priors:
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


async def _held_upbit(
    prior: PriorIntent, *, now: datetime, superseded: bool, facts: Any
) -> Held:
    """Keep unsent and unproven Upbit buy amounts, regardless of their age."""
    submits = [
        child
        for child in prior.children
        if child.action == "submit" and child.state not in NEVER_SENT_STATES
    ]
    amounts: dict[str, int] = {}
    for child in submits:
        if child.quantity_decimal is None or child.limit_price_krw is None:
            raise LevelPlanRefused("prior_order_status_unknown")
        amount = child.quantity_decimal * child.limit_price_krw
        if not amount.is_finite() or amount <= 0:
            raise LevelPlanRefused("prior_order_status_unknown")
        amounts[child.idempotency_key] = int(
            amount.to_integral_value(rounding=ROUND_CEILING)
        )
    try:
        settled = await facts.upbit_settled(prior.intent, submits) if submits else {}
    except Exception as exc:  # noqa: BLE001 - a failed read cannot release cash
        raise LevelPlanRefused("prior_order_status_unknown") from exc
    unsent = 0
    if prior.intent.max_quantity_decimal is None:
        raise LevelPlanRefused("prior_order_status_unknown")
    sent_quantity = sum((child.quantity_decimal for child in submits), Decimal(0))
    if (
        not superseded
        and prior.intent.expires_at > now
        and sent_quantity < prior.intent.max_quantity_decimal
    ):
        unsent = max(0, prior.intent.max_notional_krw - sum(amounts.values()))
    open_amount = sum(amount for key, amount in amounts.items() if key not in settled)
    return Held(
        prior.intent.intent_id,
        unsent + open_amount,
        "open" if open_amount else ("unsent" if unsent else "released"),
        prior.intent.symbol,
        unsent_krw=unsent,
        open_krw=open_amount,
        superseded=superseded,
    )


def _settler(
    account: str,
    unavailable: str,
    *,
    live: LiveFacts | None,
    toss: TossFacts | None,
) -> Callable[[Sequence[ChildSnapshot]], Awaitable[Mapping[str, Any]]]:
    """One live account's settled-roots read, by that account's own rule.

    A KIS order settles on its recorded final fill, a Toss order on terminal Toss
    order detail; both must still equal ``execution_ledger_in_effect``.
    """
    from app.services.execution_intent_gateway.kis_live_final_fill import (
        live_order_roots,
    )

    if account == TOSS_LIVE_ACCOUNT:
        from app.services.execution_intent_gateway.toss_live_final_fill import (
            toss_order_ids_of,
        )

        if toss is None:
            raise LevelPlanRefused(
                "prior_order_status_unknown", {"reason": unavailable}
            )

        async def settle(children: Sequence[ChildSnapshot]) -> Mapping[str, Any]:
            return await toss.settled(
                toss_order_ids_of(children, live_order_roots(children))
            )

        return settle
    if live is None:
        raise LevelPlanRefused("prior_order_status_unknown", {"reason": unavailable})

    async def settle(children: Sequence[ChildSnapshot]) -> Mapping[str, Any]:
        return await live.settled(sorted(live_order_roots(children)))

    return settle


async def _held_live(
    prior: PriorIntent,
    *,
    now: datetime,
    superseded: bool,
    settle: Callable[[Sequence[ChildSnapshot]], Awaitable[Mapping[str, Any]]],
) -> Held:
    """What an earlier live buy intent still holds (hk 8274/8354). Unknown holds.

    The unsent remainder is the mock rule's (``held_notional`` with no orders). An
    order counts at its full notional until its root is settled; a fill is not
    consumed (the broker's orderable cash may already net it, so this can only hold
    more, never less).
    """
    base = held_notional(
        prior.intent,
        prior.children,
        LedgerEvidence(),
        now=now,
        superseded=superseded,
    )
    if prior.intent.side != "buy":
        return base
    sent = tuple(c for c in prior.children if c.state not in NEVER_SENT_STATES)
    from app.services.execution_intent_gateway.kis_live_final_fill import (
        live_order_roots,
    )

    roots = sorted(live_order_roots(sent))
    if not roots:
        return base
    try:
        settled = await settle(sent)
    except LevelPlanRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - unreadable is not zero
        raise LevelPlanRefused(
            "prior_order_status_unknown", {"reason": "settlement_unreadable"}
        ) from exc
    exposure = _exposure_by_order(prior.children)
    open_krw = sum(exposure.get(r, (0, 0))[1] for r in roots if r not in settled)
    return Held(
        prior.intent.intent_id,
        base.unsent_krw + open_krw,
        "open" if open_krw else ("unsent" if base.unsent_krw else "released"),
        prior.intent.symbol,
        unsent_krw=base.unsent_krw,
        open_krw=open_krw,
        superseded=superseded,
    )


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
    requested: int | None = None,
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
        requested_krw=prepared.intent.max_notional_krw
        if requested is None
        else requested,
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
    live: LiveFacts | None = None,
    toss: TossFacts | None = None,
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
    account = pending[0][1].request.account
    before: dict[UUID, Held] = {}
    holds: list[tuple[str, int]] = []
    reserved = 0
    if account == UPBIT_LIVE_ACCOUNT:
        # An existing order can settle while cash is being read. Keep the earlier
        # hold even if a later evidence read releases it, otherwise an older cash
        # balance could fund money already spent by that order.
        try:
            book = await reserved_for_account(
                source, evidence, now=now, account=account, live=live, toss=toss
            )
            before = {item.intent_id: item for item in book.held}
        except LevelPlanRefused:
            cash_error = CashUnknown("cash_read_failed")
    if cash_error is None:
        try:
            cash = check_fresh(await funding.cash.read(), now=now)
        except CashUnknown as unknown:
            cash_error = unknown
    if cash is not None:
        try:
            book = await reserved_for_account(
                source, evidence, now=now, account=account, live=live, toss=toss
            )
            if account == UPBIT_LIVE_ACCOUNT:
                # Also include an intent first seen after the cash read; preserve
                # each earlier hold separately when other intents appear or settle.
                after = {item.intent_id: item for item in book.held}
                for key in before.keys() | after.keys():
                    one, two = before.get(key), after.get(key)
                    if one is not None and two is not None and one.symbol != two.symbol:
                        raise LevelPlanRefused("prior_order_status_unknown")
                    item = one or two
                    assert item is not None
                    holds.append(
                        (
                            item.symbol,
                            max(
                                0 if one is None else one.amount_krw,
                                0 if two is None else two.amount_krw,
                            ),
                        )
                    )
            else:
                reserved = book.total_krw
        except LevelPlanRefused:
            # A live hold that cannot be read is not zero: fund nobody.
            cash, cash_error = None, CashUnknown("cash_read_failed")
    fees: dict[str, Decimal] = {}
    if cash is not None and account == UPBIT_LIVE_ACCOUNT:
        try:
            symbols = {item.row.symbol for _, item in pending}
            symbols.update(symbol for symbol, amount in holds if amount > 0)
            for symbol in sorted(symbols):
                fees[symbol] = await _upbit_buy_fee(symbol)
            reserved = sum(
                _with_buy_fee(amount, fees[symbol])
                for symbol, amount in holds
                if amount > 0
            )
        except CashUnknown as unknown:
            cash, cash_error = None, unknown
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
                        order_price=first.result.order_price,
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
        if account == UPBIT_LIVE_ACCOUNT and cash is not None:
            need = _with_buy_fee(need, fees[prepared.row.symbol])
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
                    requested=need,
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
                        requested=need,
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
                    # The store commits only while the lock's backend still holds
                    # it (hk 8500): a lease lost after this check stores nothing.
                    lock_proof = getattr(lease, "proof", None)
                    proof = lock_proof() if callable(lock_proof) else None
                    extra: dict[str, Any] = (
                        {} if proof is None else {"account_lock": proof}
                    )
                    if isinstance(prepared.intent, UpbitLevelPlanIntentV3):
                        await writer.store_intent(
                            prepared.intent,
                            now=now,
                            quote_observed_at=prepared.quote_observed_at,
                            **extra,
                        )
                    else:
                        await writer.store_intent(prepared.intent, now=now, **extra)
                except IntentNotStorable as exc:
                    if str(exc) != "account_lock_lost":
                        entry = BatchEntry(prepared.request, refusal=_not_storable(exc))
                    else:
                        lost = True
                        entry = BatchEntry(
                            prepared.request,
                            refusal=LevelPlanRefused(
                                "account_busy", {"reason": "lock_lost"}
                            ),
                        )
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
                        requested=need,
                    )
                    records.append(record)
                    entry = BatchEntry(
                        prepared.request,
                        result=IssueResult(
                            intent_id=intent_id,
                            created=True,
                            intent=prepared.intent,
                            snapshot=(
                                snapshot_of_upbit_level_plan(prepared.intent)
                                if isinstance(prepared.intent, UpbitLevelPlanIntentV3)
                                else snapshot_of_level_plan(prepared.intent)
                            ),
                            prior_filled_quantity=prepared.prior_filled_quantity,
                            funding=record,
                        ),
                    )
        decided[intent_id] = entry
        results[index] = entry
    return results, records


async def _store_reduces(
    writer: IntentWriter,
    pending: Sequence[tuple[int, Prepared]],
    *,
    now: datetime,
    lease: HeldLock,
) -> dict[int, BatchEntry]:
    """Store the prepared sell intents of one account (hk 8063). No cash, no funding.

    The caller holds the account lock. One trigger delivered twice in one round is one
    leg and one intent, exactly as in the funding round.
    """
    results: dict[int, BatchEntry] = {}
    decided: dict[UUID, BatchEntry] = {}
    for index, prepared in pending:
        intent = prepared.intent
        intent_id = intent.intent_id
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
                        order_price=first.result.order_price,
                    )
                ),
                refusal=first.refusal,
            )
            continue
        try:
            if isinstance(intent, UpbitLevelPlanIntentV3):
                await lease.check()
            if prepared.quote_observed_at is not None:
                await writer.store_intent(
                    intent,
                    now=now,
                    quote_observed_at=prepared.quote_observed_at,
                    quote_max_age_seconds=prepared.quote_max_age_seconds,
                )
            else:
                await writer.store_intent(intent, now=now)
        except AccountLockLost:
            entry = BatchEntry(
                prepared.request,
                refusal=LevelPlanRefused("account_busy", {"reason": "lock_lost"}),
            )
        except IntentConflict:
            entry = BatchEntry(
                prepared.request, refusal=LevelPlanRefused("intent_conflict")
            )
        except IntentNotStorable as exc:
            refusal = (
                LevelPlanRefused("trigger_not_fired", {"reason": "quote_stale"})
                if str(exc) == "quote_stale"
                else _not_storable(exc)
            )
            entry = BatchEntry(prepared.request, refusal=refusal)
        else:
            if isinstance(intent, UpbitLevelPlanIntentV3):
                snapshot = snapshot_of_upbit_level_plan(intent)
            elif isinstance(
                intent, (LiveKisLevelPlanIntentV3, AlpacaPaperLevelPlanIntentV3)
            ):
                snapshot = snapshot_of_level_plan(intent)
            elif isinstance(intent, LevelPlanReduceIntentV3):
                snapshot = snapshot_of_level_plan_reduce(intent)
            else:  # pragma: no cover
                raise RuntimeError("a reduce row prepared a buy intent")
            entry = BatchEntry(
                prepared.request,
                result=IssueResult(
                    intent_id=intent_id,
                    created=True,
                    intent=intent,
                    snapshot=snapshot,
                    prior_filled_quantity=prepared.prior_filled_quantity,
                    order_price=prepared.order_price,
                ),
            )
        decided[intent_id] = entry
        results[index] = entry
    return results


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
    session_open: Callable[[date], datetime | None] = krx_session_open,
    live: LiveFacts | None = None,
    toss: TossFacts | None = None,
    reduce_quantities: ReduceQuantityReader | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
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
    # hk 8353 (r4789722452): one call funds one account. The cash reader and the
    # lock identity belong to ``funding.account``; a request for another account is
    # never funded from them, and a call that names more than one usable account
    # reference is refused whole (which reference is the account's is not ours to
    # pick), so a live intent cannot be funded from another account's cash.
    usable_refs = {
        request.account_ref
        for request in requests
        if request.account == funding.account
        and _account_ref_valid(request.account, request.account_ref)
    }
    mixed_refs = len(usable_refs) > 1
    for index, request in enumerate(requests):
        if request.account != funding.account:
            entries[index] = BatchEntry(
                request,
                refusal=LevelPlanRefused(
                    "account_not_supported",
                    {"account": request.account, "funded_account": funding.account},
                ),
            )
            continue
        if mixed_refs:
            entries[index] = BatchEntry(
                request,
                refusal=LevelPlanRefused(
                    "account_unassigned", {"reason": "multiple_account_refs"}
                ),
            )
            continue
        ref = request.account_ref
        # An unusable account reference never reaches funding: ``_prepare`` refuses
        # it in its usual place, with no lock taken.
        groups[ref if _account_ref_valid(request.account, ref) else ""].append(index)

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
                    session_open=session_open,
                    live=live,
                    toss=toss,
                    reduce_quantities=reduce_quantities,
                    clock=clock,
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
            prepared_all = await prepare(indexes)
            # A sell needs no cash: it is stored under the account lock (so a duplicate
            # trigger still serializes) but never enters the funding round, which
            # reads the cash and holds a buy's notional.
            reduces = [
                (index, item)
                for index, item in prepared_all
                if item.row.side == REDUCE_SIDE
            ]
            pending = [
                (index, item)
                for index, item in prepared_all
                if item.row.side != REDUCE_SIDE
            ]
            if reduces:
                entries.update(
                    await _store_reduces(writer, reduces, now=now, lease=lease)
                )
            if not pending:
                continue
            results, records = await _fund_round(
                source,
                evidence,
                writer,
                funding,
                lease,
                pending,
                now=now,
                live=live,
                toss=toss,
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
    session_open: Callable[[date], datetime | None] = krx_session_open,
    live: LiveFacts | None = None,
    toss: TossFacts | None = None,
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
        session_open=session_open,
        live=live,
        toss=toss,
    )
    if entry.refusal is not None:
        raise entry.refusal
    if entry.result is None:  # pragma: no cover - a BatchEntry has one of the two
        raise RuntimeError("batch entry has neither a result nor a refusal")
    return entry.result


__all__ = [
    "ACCOUNT_TYPE",
    "DELIVERY_MODES",
    "LEGS",
    "NXT_SESSIONS",
    "REDUCE_SIDE",
    "REFUSAL_CODES",
    "BatchEntry",
    "IssueRequest",
    "IssueResult",
    "LevelPlanRefused",
    "OTHER_BINDING",
    "ParsedReduce",
    "PriorAssessment",
    "PriorStatus",
    "assess_prior",
    "build_level_plan_intent",
    "build_reduce_intent",
    "cancel_blocker",
    "cancel_key",
    "check_delivery",
    "check_p2_envelope",
    "check_reduce_row",
    "check_row",
    "check_sellable",
    "decide_order_price",
    "issue_level_plan_intent",
    "issue_level_plan_intents",
    "kis_live_account_ref",
    "kis_mock_account_ref",
    "krx_session_close",
    "krx_session_open",
    "session_close",
    "session_open",
    "level_plan_intent_id",
    "nxt_session_end",
    "reduce_intent_id",
    "reserved_for_account",
    "submit_key",
    "trigger_child",
    "us_session_close",
    "us_session_open",
]
