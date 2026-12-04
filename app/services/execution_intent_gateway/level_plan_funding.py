"""hk 8027 — cash reservation and budget priority for level plan buys.

A level plan buy intent reserves its notional against the account's broker
orderable cash. Nothing here sends an order, reads a clock or touches a database:
the rules are pure, and the I/O (the cash read, the account lock, the decision
record) sits behind the small ports below, so the same rules run in the SQL issuer,
the dry replay and the unit tests.

* **The reservation is the intent.** What an earlier intent still holds is derived,
  on every read, from the E1 journal and the kis_mock ledger evidence
  (:func:`held_notional`); there is no second table to drift. An intent holds its
  remaining notional from the moment it is stored until the ledger proves its order
  finished: a confirmed cancel or an expiry releases it, a fill consumes it (the
  filled quantity leaves the hold, the broker's orderable cash has already paid for
  it). Anything not proven stays held, so an unknown status never frees cash.
  Two parts, never both for one order: the *unsent* remainder (what the intent may
  still send) and the *open* orders (sent, not proven finished). A **superseded**
  plan version (hk 8061) can never send again — the gateway refuses it as
  ``plan_version_stale`` at reservation and before every send — so its unsent
  remainder is released; an order it already sent keeps its hold until the ledger
  settles it.
* **The lock is held for the whole round.** :class:`AccountLock` yields a
  :class:`HeldLock`; the issuer asks it (:meth:`HeldLock.check`) before each intent
  is stored, and a lock that is no longer provably the round's own ends the round
  with nothing further stored (:class:`AccountLockLost`).
* **Cash is read, never assumed.** :func:`parse_orderable_cash` reads the broker
  row field by field. A missing, blank, negative or unparseable field is *unknown*
  (:class:`CashUnknown`), never 0, and an unknown read issues nothing.
* **Whether the broker's own orderable figure already nets an accepted buy is not
  verified for the mock host.** The hold is subtracted from it regardless, so a
  buy the broker has already debited is counted twice. That can only under-fund,
  never over-fund; the decision record carries both numbers so the double count is
  visible.
* **Priority.** Candidates that pass every issuer check are ordered by scoring rank
  (:func:`order_candidates`) and funded from the account's available cash in that
  order. The first one that does not fit stops the round: a lower rank never
  overtakes a higher one, and every later candidate is recorded as not funded
  behind it. A plan's own budget (hk 7464, the watchlist) is the plan's; this module
  only decides whether the account can pay for it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol
from uuid import UUID

from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
    _exposure_by_order,
)
from app.services.execution_intent_gateway.plan_binding import (
    ledger_row_settled,
    order_roots,
)
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    build_reconciliation,
)

#: The cash read must be newer than this when the round uses it.
CASH_MAX_AGE: Final = timedelta(seconds=30)

#: How far back an earlier intent can still hold cash. The broker's own orderable
#: figure covers an old accepted order; the hold exists for the window between
#: "issued" and "the broker's cash reflects it". KRX orders are DAY orders, so an
#: intent that expired three days ago can hold nothing.
RESERVATION_LOOKBACK: Final = timedelta(days=3)

#: The orderable-cash fields of ``inquire-balance`` output2, in order of trust.
#: ``dnca_tot_amt`` (the deposit) is deliberately absent: it ignores cash that
#: pending buys already hold, so using it would over-fund.
CASH_FIELDS: Final[tuple[str, ...]] = ("stck_cash_ord_psbl_amt", "ord_psbl_cash")

#: Why the cash is not known. Closed; the migration repeats it and a test pins both.
#: ``cash_currency_mismatch`` is hk 8354: the Toss broker answered with a currency
#: other than the one asked for, so the amount cannot be read in the account's unit.
CASH_REASONS: Final[tuple[str, ...]] = (
    "cash_read_failed",
    "cash_field_missing",
    "cash_value_invalid",
    "cash_stale",
    "cash_currency_mismatch",
)
#: Funding outcomes and their closed reasons, as recorded.
OUTCOMES: Final[tuple[str, ...]] = ("funded", "not_funded", "cash_unknown")
FUNDED_REASON: Final = "reserved"
NOT_FUNDED_REASONS: Final[tuple[str, ...]] = (
    "insufficient_cash",
    "behind_unfunded_higher_rank",
)


class CashUnknown(Exception):  # noqa: N818 - a refusal, not an error
    """The account's orderable cash could not be read as a number. ``reason`` is
    one of :data:`CASH_REASONS`.
    """

    def __init__(self, reason: str) -> None:
        if reason not in CASH_REASONS:
            raise ValueError(f"unknown cash reason {reason!r}")
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CashRead:
    """The account's orderable cash in whole KRW and when it was read."""

    orderable_krw: int
    read_at: datetime


def parse_orderable_cash(raw: Mapping[str, Any] | None) -> int:
    """Whole KRW from a broker balance row; :class:`CashUnknown` when it is not there.

    The first field of :data:`CASH_FIELDS` that is present decides. A present value
    that is not a finite, non-negative number is invalid, and it is *not* skipped for
    the next field: a malformed figure is not evidence that the next one is right.
    Cents are floored, never rounded up.
    """
    if not isinstance(raw, Mapping):
        raise CashUnknown("cash_field_missing")
    for name in CASH_FIELDS:
        value = raw.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, bool):
            raise CashUnknown("cash_value_invalid")
        try:
            number = Decimal(str(value).strip().replace(",", ""))
        except (InvalidOperation, ValueError) as exc:
            raise CashUnknown("cash_value_invalid") from exc
        if not number.is_finite() or number < 0:
            raise CashUnknown("cash_value_invalid")
        return int(number.to_integral_value(rounding="ROUND_FLOOR"))
    raise CashUnknown("cash_field_missing")


def check_fresh(cash: CashRead, *, now: datetime) -> CashRead:
    """The read itself, or :class:`CashUnknown` when it is too old to fund from."""
    if now - cash.read_at > CASH_MAX_AGE:
        raise CashUnknown("cash_stale")
    return cash


class CashReader(Protocol):
    async def read(self) -> CashRead:
        """The account's orderable cash. Raises :class:`CashUnknown`, never returns 0
        for a read that failed.
        """
        ...


class AccountLockBusy(Exception):  # noqa: N818 - a refusal, not an error
    """Another round held the account's lock for the whole wait. Nothing was read or
    issued; the caller may try again.
    """


class AccountLockLost(Exception):  # noqa: N818 - a refusal, not an error
    """The round's lock is no longer provably held: the backend that took it is gone
    (the server killed it, or the connection was replaced). Another round may be
    funding from the same cash, so nothing more is stored by this one.
    """


class HeldLock(Protocol):
    async def check(self) -> None:
        """Return only if the lock is still this round's own.

        Raises :class:`AccountLockLost` when it is not, and when that cannot be
        proven: an unknown lock is a lost lock.
        """
        ...


class _AlwaysHeld:
    """For a lock with nothing to lose (one process, no database)."""

    async def check(self) -> None:
        return None


ALWAYS_HELD: Final[HeldLock] = _AlwaysHeld()


class AccountLock(Protocol):
    def hold(self, account_ref: str) -> AbstractAsyncContextManager[HeldLock]:
        """Serialize one funding round per account across processes.

        Raises :class:`AccountLockBusy` from ``__aenter__`` when the lock cannot be
        had in the lock's own wait; the body never starts.
        """
        ...


@dataclass(frozen=True, slots=True)
class FundingEntry:
    """One funding decision, as recorded. Evidence only: never an authority."""

    round_id: UUID
    account_ref: str
    plan_id: int
    plan_version: int
    symbol: str
    scoring_run_id: UUID | None
    scoring_rank: int | None
    scoring_score: str | None
    requested_krw: int
    outcome: str
    reason: str
    cash_krw: int | None
    cash_read_at: datetime | None
    reserved_krw: int | None
    available_krw: int | None
    intent_id: UUID | None
    decided_at: datetime


class FundingRecorder(Protocol):
    async def record(self, entries: Sequence[FundingEntry]) -> None: ...


@dataclass(frozen=True, slots=True)
class Funding:
    """What a funded issue needs besides the plan and the journal."""

    cash: CashReader
    lock: AccountLock
    recorder: FundingRecorder | None = None
    #: hk 8353: the account whose orderable cash ``cash`` reads and whose reference
    #: ``lock`` is keyed by. A request for another account is refused, never funded
    #: from this cash (``account_not_supported``).
    account: str = "kis_mock"


# --- what an earlier intent still holds ---------------------------------------------


def terminal_roots(
    children: Sequence[ChildSnapshot], evidence: LedgerEvidence
) -> dict[str, bool]:
    """Which order roots the kis_mock ledger proves finished.

    The same rule as ``plan_binding.KisMockLedgerSettlement`` (every ledger row
    of the root settled, and at least one), read from the evidence already in
    hand. A root with no ledger row is not proven.
    """
    terminal: dict[str, bool] = {}
    for root in order_roots(children):
        rows = evidence.orders_by_root.get(root, ())
        terminal[root] = bool(rows) and all(
            ledger_row_settled(
                row.lifecycle_state,
                {"broker_cancel_confirmed": row.broker_cancel_confirmed},
            )
            for row in rows
        )
    return terminal


@dataclass(frozen=True, slots=True)
class Held:
    """What one earlier intent still holds, and why."""

    intent_id: UUID
    amount_krw: int
    #: ``unsent`` (nothing sent yet), ``open`` (an order not proven finished),
    #: ``released`` (finished or expired).
    basis: str
    symbol: str = ""
    #: ``amount_krw`` is exactly ``unsent_krw + open_krw``: what the intent may still
    #: send, and what it sent that the ledger has not finished. Never the same cash twice.
    unsent_krw: int = 0
    open_krw: int = 0
    #: A newer plan version exists (hk 8061), so ``unsent_krw`` was released.
    superseded: bool = False


def held_notional(
    intent: IntentSnapshot,
    children: Sequence[ChildSnapshot],
    evidence: LedgerEvidence,
    *,
    now: datetime,
    superseded: bool = False,
) -> Held:
    """The cash an earlier buy intent still holds. Pure; unknown stays held.

    Two parts. The unsent remainder: what the intent may still send, which is the
    gateway's own cap arithmetic (every order it ever sent counts at its high-water
    mark, a cancel never frees it; the notional cap bounds it whatever price a later
    child is sent at), and it lapses when the authorization expires.
    The open orders: each order not proven finished holds its notional minus what the
    execution ledger proves was filled. A fill is consumed, a confirmed cancel or an
    expiry releases, and an order the evidence cannot place stays fully held. With more
    than one order the fills are not shared out between them: nothing is subtracted.

    ``superseded`` (hk 8061): a newer plan version exists, so this intent can never
    send another child. Only the unsent part is released; an order it already sent
    is still the broker's and holds until the ledger finishes it.
    """
    if intent.side != "buy":
        return Held(intent.intent_id, 0, "released", intent.symbol)
    exposure = _exposure_by_order(children)
    exposed_quantity = sum(quantity for quantity, _ in exposure.values())
    exposed_notional = sum(notional for _, notional in exposure.values())
    unsent = 0
    if (
        not superseded
        and intent.expires_at > now
        and exposed_quantity < intent.max_quantity
    ):
        # What the gateway's two caps still allow: never more than the notional cap
        # leaves, whatever price a later child is sent at within the slippage bound.
        unsent = max(0, intent.max_notional_krw - exposed_notional)

    roots = order_roots(children)
    if not roots:
        return Held(
            intent.intent_id,
            unsent,
            "unsent" if unsent else "released",
            intent.symbol,
            unsent_krw=unsent,
            superseded=superseded,
        )

    terminal = terminal_roots(children, evidence)
    open_roots = [root for root in roots if terminal.get(root) is not True]
    open_notional = sum(exposure.get(root, (0, 0))[1] for root in open_roots)
    filled = 0
    if open_roots:
        reconciliation = build_reconciliation(
            tuple(c for c in children if c.state not in NEVER_SENT_STATES), evidence
        )
        if reconciliation.reconciled and len(roots) == 1:
            # The order's own price, rounded down: consuming less keeps more held.
            (root,) = roots
            quantity, notional = exposure.get(root, (0, 0))
            if quantity > 0:
                filled = min(
                    notional, (reconciliation.filled_qty or 0) * (notional // quantity)
                )
    open_hold = max(0, open_notional - filled)
    basis = "open" if open_hold else ("unsent" if unsent else "released")
    return Held(
        intent.intent_id,
        unsent + open_hold,
        basis,
        intent.symbol,
        unsent_krw=unsent,
        open_krw=open_hold,
        superseded=superseded,
    )


@dataclass(frozen=True, slots=True)
class ReservedBook:
    """Everything the account's earlier buy intents hold."""

    total_krw: int
    held: tuple[Held, ...] = ()


def reserved_book(held: Sequence[Held]) -> ReservedBook:
    return ReservedBook(sum(item.amount_krw for item in held), tuple(held))


# --- priority -------------------------------------------------------------------------


def _score(score: str | None) -> Decimal | None:
    if score is None:
        return None
    try:
        value = Decimal(score)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def rank_key(
    rank: int | None, score: str | None, plan_id: int
) -> tuple[int, int, Decimal, int]:
    """Sort key: a ranked plan before an unranked one, the lower rank first, the
    higher score first, then the plan id so the order is a pure function of the plans.
    """
    value = _score(score)
    return (
        0 if rank is not None else 1,
        rank if rank is not None else 0,
        -value if value is not None else Decimal(0),
        plan_id,
    )


def order_candidates[T](
    candidates: Sequence[T],
    *,
    rank: Callable[[T], int | None],
    score: Callable[[T], str | None],
    plan_id: Callable[[T], int],
) -> list[T]:
    """``candidates`` in funding order. ``rank``/``score``/``plan_id`` read one."""
    return sorted(
        candidates,
        key=lambda item: rank_key(rank(item), score(item), plan_id(item)),
    )


@dataclass(frozen=True, slots=True)
class Fit:
    funded: bool
    reason: str
    #: Cash left after this candidate (unchanged when it did not fit).
    available_krw: int
    #: ``True`` once a candidate did not fit: the rest of the round is not funded.
    stopped: bool


def fit(*, requested_krw: int, available_krw: int, stopped: bool) -> Fit:
    """One step of the round: strict priority, the first that does not fit stops it."""
    if stopped:
        return Fit(False, "behind_unfunded_higher_rank", available_krw, True)
    if requested_krw > available_krw:
        return Fit(False, "insufficient_cash", available_krw, True)
    return Fit(True, FUNDED_REASON, available_krw - requested_krw, False)


__all__ = [
    "ALWAYS_HELD",
    "CASH_FIELDS",
    "CASH_MAX_AGE",
    "CASH_REASONS",
    "FUNDED_REASON",
    "NOT_FUNDED_REASONS",
    "OUTCOMES",
    "RESERVATION_LOOKBACK",
    "AccountLock",
    "AccountLockBusy",
    "AccountLockLost",
    "CashRead",
    "CashReader",
    "CashUnknown",
    "Fit",
    "Funding",
    "FundingEntry",
    "FundingRecorder",
    "Held",
    "HeldLock",
    "ReservedBook",
    "check_fresh",
    "fit",
    "held_notional",
    "order_candidates",
    "parse_orderable_cash",
    "rank_key",
    "reserved_book",
    "terminal_roots",
]
