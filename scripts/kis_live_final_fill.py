#!/usr/bin/env python3
"""Record the final cumulative fill of open live E1 orders (hk 8352, rule A of hk 8274).

A live KIS order of an E1 level plan intent counts as settled only when a complete
exact-order/day broker inquiry shows nothing left open and gives its final cumulative
executed quantity, and the execution ledger books exactly that. The recorder
(``kis_live_final_fill.record_final_fill``) writes that fact once; until this CLI
nothing called it, so no live order could ever settle.

Preview by default: it reads the journal, asks KIS and reads the ledger, prints what
``--commit`` would record, and writes nothing. ``--commit`` appends the facts, one
transaction per order, each only when the inquiry and the ledger agree.

What it never does:

* It sends, cancels and amends nothing. The only broker call is the read-only daily
  order inquiry, through a view that exposes that one method.
* It never treats a failed, partial or ambiguous inquiry as a fact. Such an order is
  listed with its closed reason and nothing is written for it.
* It never asks for an order of another account. An intent whose ``plan_account_ref``
  is not the configured live account is skipped (``account_mismatch``), and the
  inquiry itself is bound to the intent's account (``p2_account_ref``).
* It changes no journal row, no ledger row and no gate. It reads no E1 gate.

Exit codes:
    0  every open order was recorded (or would be), is still open at the broker, or
       there was nothing to do
    1  at least one order could not be proven (incomplete or failed inquiry, a
       disagreeing ledger, no order number, ...) or the run itself failed
    2  bad arguments

Usage:
    uv run python -m scripts.kis_live_final_fill              # preview
    uv run python -m scripts.kis_live_final_fill --commit     # record
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select, text

from app.core.timezone import trade_day_kst
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    IntentSnapshot,
    _root_of,
)
from app.services.execution_intent_gateway.kis_live_final_fill import (
    InquiryReader,
    NoFinalFill,
    OrderKey,
    kis_inquiry_reader,
    live_order_roots,
    read_live_settlement,
    record_final_fill,
)

logger = logging.getLogger("kis_live_final_fill")

EXIT_OK: Final = 0
EXIT_UNPROVEN: Final = 1
EXIT_USAGE: Final = 2

DEFAULT_LOOKBACK_DAYS: Final = 7
MAX_LOOKBACK_DAYS: Final = 30

#: An order the broker still shows as working is not a failure: there is no final
#: fill yet, and the next run asks again.
NOT_YET_REASONS: Final = frozenset({"order_still_open"})

#: ``(intent, its children)`` of one live intent, as the journal holds it.
LiveIntent = tuple[IntentSnapshot, tuple[ChildSnapshot, ...]]


@dataclass(frozen=True, slots=True)
class Candidate:
    """One live order whose final fill is not yet recorded."""

    key: OrderKey
    intent_id: str


@dataclass(frozen=True, slots=True)
class Skipped:
    """A root that cannot be asked for: no order number, an amend, no evidence path."""

    root_key: str
    intent_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class OrderResult:
    root_key: str
    intent_id: str
    symbol: str | None
    side: str | None
    order_day: str | None
    ordered_qty: int | None
    #: ``recorded`` / ``would_record`` / ``not_yet`` / ``unproven`` / ``skipped``.
    status: str
    reason: str | None = None
    final_filled_qty: int | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "root_key": self.root_key,
            "intent_id": self.intent_id,
            "symbol": self.symbol,
            "side": self.side,
            "order_day": self.order_day,
            "ordered_qty": self.ordered_qty,
            "status": self.status,
            "reason": self.reason,
            "final_filled_qty": self.final_filled_qty,
        }


# --- the one broker surface: a read-only daily order inquiry --------------------


class InquiryOnlyClient:
    """The KIS live client, narrowed to the daily order inquiry.

    ``kis_inquiry_reader`` calls this one method. Nothing else of the client is
    reachable through the view, so no order, cancel or amend can be made with it.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def inquire_daily_order_domestic(self, *args: Any, **kwargs: Any) -> Any:
        return await self._client.inquire_daily_order_domestic(*args, **kwargs)


def live_inquiry_reader() -> InquiryReader:
    from app.services.brokers.kis.client import KISClient

    return kis_inquiry_reader(InquiryOnlyClient(KISClient(is_mock=False)))


# --- selecting the orders --------------------------------------------------------


def _order_day(child: ChildSnapshot) -> date:
    """The KST day the child was sent: its row commits before the send."""
    return datetime.strptime(trade_day_kst(child.created_at), "%Y%m%d").date()


def _same_account(expected: str | None, actual: str | None) -> bool:
    return bool(expected and actual and hmac.compare_digest(expected, actual))


def select_orders(
    intents: Sequence[LiveIntent],
    *,
    settled: Collection[str],
    evidenced: Collection[str],
    account_ref: str | None,
) -> tuple[list[Candidate], list[Skipped]]:
    """Pure: which live orders need a final fill, and which cannot be asked for.

    A root already settled (a recorded fill the ledger still agrees with) is left
    alone. A root that has an evidence row but is not settled has a fact the ledger
    no longer agrees with; the table is append-only, so a second row cannot replace
    it and the recorder would silently write nothing: it is reported, not retried.

    ``account_ref`` is the reference of the account this process reads from (the one
    ``KisLiveForwarder`` compares at reservation and at the send edge). An intent
    issued for another account is never asked for: a broker order number means
    something only inside its own account, and the fact written here is permanent.
    """
    candidates: list[Candidate] = []
    skipped: list[Skipped] = []
    for intent, children in intents:
        intent_id = str(intent.intent_id)
        by_key = {child.idempotency_key: child for child in children}
        for root in sorted(live_order_roots(children)):
            if root in settled:
                continue
            if root in evidenced:
                skipped.append(Skipped(root, intent_id, "evidence_exists_unsettled"))
                continue
            if account_ref is None:
                skipped.append(Skipped(root, intent_id, "account_unassigned"))
                continue
            if not _same_account(intent.plan_account_ref, account_ref):
                skipped.append(Skipped(root, intent_id, "account_mismatch"))
                continue
            senders = [
                child
                for child in children
                if child.action in ("submit", "amend")
                and child.state not in NEVER_SENT_STATES
                and _root_of(child.idempotency_key, by_key) == root
            ]
            first = by_key.get(root)
            if len(senders) != 1 or first is None or first not in senders:
                skipped.append(Skipped(root, intent_id, "lineage_has_amend"))
                continue
            order_no = (first.broker_order_id or "").strip()
            if not order_no:
                skipped.append(Skipped(root, intent_id, "no_order_number"))
                continue
            if first.quantity is None or first.quantity <= 0:
                skipped.append(Skipped(root, intent_id, "quantity_missing"))
                continue
            candidates.append(
                Candidate(
                    key=OrderKey(
                        root_key=root,
                        order_no=order_no,
                        order_day=_order_day(first),
                        symbol=intent.symbol,
                        side=intent.side,
                        ordered_qty=first.quantity,
                        account_ref=intent.plan_account_ref,
                    ),
                    intent_id=intent_id,
                )
            )
    return candidates, skipped


async def read_live_intents(session: Any, *, since: datetime) -> list[LiveIntent]:
    """The live KRX intents sent since ``since``, each with its journal children."""
    from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
    from app.services.execution_intent_gateway.store import (
        _child_snapshot,
        _intent_snapshot,
    )

    rows = list(
        await session.scalars(
            select(ExecutionIntent)
            .where(
                ExecutionIntent.account == "kis_live",
                ExecutionIntent.venue == "krx",
                ExecutionIntent.created_at >= since,
            )
            .order_by(ExecutionIntent.created_at, ExecutionIntent.id)
        )
    )
    intents: list[LiveIntent] = []
    for row in rows:
        children = tuple(
            _child_snapshot(child)
            for child in await session.scalars(
                select(ExecutionChildRequest)
                .where(ExecutionChildRequest.intent_id == row.id)
                .order_by(ExecutionChildRequest.id)
            )
        )
        intents.append((_intent_snapshot(row), children))
    return intents


async def read_evidenced_roots(session: Any, roots: Collection[str]) -> set[str]:
    """The roots that already have a final-fill evidence row (settled or not)."""
    wanted = sorted(set(roots))
    if not wanted:
        return set()
    found = await session.execute(
        text(
            "SELECT DISTINCT root_key FROM review.kis_live_final_fill_evidence "
            "WHERE root_key = ANY(:roots)"
        ),
        {"roots": wanted},
    )
    return {str(row[0]) for row in found.all()}


@dataclass(frozen=True, slots=True)
class JournalState:
    """What one read of the journal and the evidence table showed."""

    intents: Sequence[LiveIntent]
    settled: Collection[str]
    evidenced: Collection[str]


async def load_state(session: Any, *, since: datetime) -> JournalState:
    """The live intents since ``since`` and which of their roots already have a fact."""
    intents = await read_live_intents(session, since=since)
    roots: set[str] = set()
    for _, children in intents:
        roots |= live_order_roots(children)
    return JournalState(
        intents=intents,
        settled=set(await read_live_settlement(session, roots)),
        evidenced=await read_evidenced_roots(session, roots),
    )


StateLoader = Callable[..., Awaitable[JournalState]]


# --- the run ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Report:
    mode: str
    since: datetime
    intents: int
    results: tuple[OrderResult, ...]
    failure: str | None = None

    @property
    def exit_code(self) -> int:
        if self.failure is not None:
            return EXIT_UNPROVEN
        bad = {"unproven", "skipped"}
        return EXIT_UNPROVEN if any(r.status in bad for r in self.results) else EXIT_OK

    def as_json(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for result in self.results:
            counts[result.status] = counts.get(result.status, 0) + 1
        return {
            "mode": self.mode,
            "since": self.since.isoformat(),
            "intents": self.intents,
            "counts": counts,
            "failure": self.failure,
            "results": [result.as_json() for result in self.results],
        }


def _result(
    candidate: Candidate,
    status: str,
    *,
    reason: str | None = None,
    final: int | None = None,
) -> OrderResult:
    key = candidate.key
    return OrderResult(
        root_key=key.root_key,
        intent_id=candidate.intent_id,
        symbol=key.symbol,
        side=key.side,
        order_day=key.order_day.isoformat(),
        ordered_qty=key.ordered_qty,
        status=status,
        reason=reason,
        final_filled_qty=final,
    )


async def _handle(
    candidate: Candidate,
    *,
    commit: bool,
    session_factory: Callable[[], Any],
    inquiry: InquiryReader,
    now: datetime,
    ledger: Any,
) -> OrderResult:
    """Prove one order and, with ``commit``, record it in its own transaction."""
    kwargs: dict[str, Any] = {} if ledger is None else {"ledger": ledger}
    try:
        async with session_factory() as session:
            try:
                if not commit:
                    await session.execute(text("SET TRANSACTION READ ONLY"))
                final = await record_final_fill(
                    session,
                    candidate.key,
                    inquiry=inquiry,
                    now=now,
                    dry_run=not commit,
                    **kwargs,
                )
                if commit:
                    await session.commit()
            finally:
                if not commit:
                    await session.rollback()
    except NoFinalFill as refusal:
        status = "not_yet" if refusal.reason in NOT_YET_REASONS else "unproven"
        return _result(candidate, status, reason=refusal.reason)
    except Exception as exc:  # noqa: BLE001 - an unreadable proof records nothing
        logger.warning(
            "final fill not recorded: root=%s error_class=%s",
            candidate.key.root_key,
            type(exc).__name__,
        )
        return _result(candidate, "unproven", reason=f"error:{type(exc).__name__}")
    return _result(
        candidate,
        "recorded" if commit else "would_record",
        final=final.final_filled_qty,
    )


async def run(
    *,
    commit: bool,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    session_factory: Callable[[], Any] | None = None,
    inquiry: InquiryReader | None = None,
    now: datetime | None = None,
    ledger: Any = None,
    load: StateLoader = load_state,
    account_ref: Callable[[], str | None] | None = None,
) -> Report:
    """One pass over the open live orders. Never raises for an unproven order."""
    if session_factory is None:
        from app.core.db import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    factory = session_factory
    moment = now or datetime.now(UTC)
    since = moment - timedelta(days=lookback_days)
    mode = "commit" if commit else "dry-run"
    try:
        async with factory() as session:
            try:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                state = await load(session, since=since)
            finally:
                await session.rollback()
    except Exception as exc:  # noqa: BLE001 - nothing was proven, nothing is written
        return Report(
            mode, since, 0, (), failure=f"journal_read_failed:{type(exc).__name__}"
        )
    if account_ref is None:
        from app.services.execution_intent_gateway.level_plan_issuer import (
            kis_live_account_ref,
        )

        account_ref = kis_live_account_ref
    intents = state.intents
    candidates, skipped = select_orders(
        intents,
        settled=state.settled,
        evidenced=state.evidenced,
        account_ref=account_ref(),
    )
    results: list[OrderResult] = [
        OrderResult(
            s.root_key, s.intent_id, None, None, None, None, "skipped", s.reason
        )
        for s in skipped
    ]
    if candidates:
        try:
            reader = inquiry or live_inquiry_reader()
        except Exception as exc:  # noqa: BLE001 - no client: every order is unproven
            return Report(
                mode,
                since,
                len(intents),
                tuple(results),
                failure=f"broker_client_unavailable:{type(exc).__name__}",
            )
        for candidate in candidates:
            results.append(
                await _handle(
                    candidate,
                    commit=commit,
                    session_factory=factory,
                    inquiry=reader,
                    now=moment,
                    ledger=ledger,
                )
            )
    return Report(mode, since, len(intents), tuple(results))


def _summary(report: Report) -> str:
    counts = report.as_json()["counts"]
    parts = ", ".join(f"{name}={number}" for name, number in sorted(counts.items()))
    verb = "기록함" if report.mode == "commit" else "미리보기(기록 없음)"
    if report.failure is not None:
        return f"실패: {report.failure} — 아무것도 기록하지 않았다"
    return f"live 주문 최종 체결 증거 {verb}: {parts or '대상 없음'}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record the rule-A final fill of open live E1 orders (hk 8352)"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run",
        action="store_true",
        help="read and print what would be recorded; write nothing (the default)",
    )
    group.add_argument(
        "--commit",
        action="store_true",
        help="append the proven facts, one transaction per order",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
        help=f"intents sent in the last N days (1..{MAX_LOOKBACK_DAYS}, "
        f"default {DEFAULT_LOOKBACK_DAYS})",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.lookback_days <= MAX_LOOKBACK_DAYS:
        parser.error(f"--lookback-days must be 1..{MAX_LOOKBACK_DAYS}")
    report = asyncio.run(
        run(commit=bool(args.commit), lookback_days=args.lookback_days)
    )
    print(json.dumps(report.as_json(), ensure_ascii=False, default=str, indent=2))
    print(_summary(report))
    return report.exit_code


__all__ = [
    "Candidate",
    "InquiryOnlyClient",
    "JournalState",
    "OrderResult",
    "Report",
    "Skipped",
    "live_inquiry_reader",
    "load_state",
    "main",
    "read_evidenced_roots",
    "read_live_intents",
    "run",
    "select_orders",
]

if __name__ == "__main__":
    sys.exit(main())
