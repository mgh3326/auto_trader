"""hk 8793 — resolve unknown ``binance_spot_demo`` children from durable evidence.

A child that is ``sending`` or ``uncertain`` may or may not be an order at Binance. The
only evidence is hk 8701's: its ledger row for the order (written before the POST and
booked from order lookup + ``myTrades``) and, for a row that is not yet settled, the
broker lookup that ``SpotDemoOrderService.reconcile`` performs. This module never
sends, cancels or amends and never resends a key.

The order's identity is the E1 child key alone (``binance_demo_ids``): the resolver
needs no creation date, no reconstructed quantity string and no stored answer.

The decision is read from the ledger, after the reconcile when one is needed, so the
two commits (the lower ledger's and the E1 journal's) can be crossed by a crash in
either order and recovery still converges:

* a settled row that carries a fill, or a broker order id, is an order the broker
  accepted: ``accepted`` with that id, even for a zero-fill terminal order (an IOC
  that expired); it is never released as unsent;
* a cancelled row is ``not_sent`` only when it proves it: absence at the broker with
  no symbol trade since the send, a definite broker rejection, or a refusal before the
  POST (``/order/test`` or the pre-send guard);
* no ledger row, on a ``sending`` child older than ten minutes, is ``not_sent``: the
  lower claim commits before the POST, and a sender that is still alive re-reads its
  own E1 row immediately before the POST (the guard), so a released child cannot send;
* a ledger row from another demo account than the one configured now is left
  unresolved and never read through the wrong credentials;
* ``uncertain`` is never rewritten (the journal is immutable once it left ``sending``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.execution_intent_gateway.binance_demo_ids import (
    client_order_id_sql,
    credential_fingerprint,
    e1_client_order_id,
)
from app.services.execution_intent_gateway.binance_demo_store import BinanceDemoStore
from app.services.execution_intent_gateway.decisions import ChildState

#: A ``sending`` child older than this with no ledger row cannot still be mid-claim.
STALE_UNCLAIMED_AGE: Final = timedelta(minutes=10)

ReconcileFn = Callable[..., Awaitable[dict[str, Any]]]
AccountRefFn = Callable[[], Awaitable[str | None]]

SETTLED_STATES: Final = ("filled", "closed", "reconciled", "cancelled")
FILLED_STATES: Final = ("filled", "closed", "reconciled")
#: ``send_state`` values of a cancelled row that prove nothing was ever placed.
UNSENT_SEND_STATES: Final = frozenset(
    {"absent_at_broker", "rejected", "rejected_pre_send"}
)

_CANDIDATES = text(
    f"""
    SELECT c.id, c.state, c.idempotency_key, c.created_at, i.plan_account_ref
      FROM review.execution_child_requests c
      JOIN review.execution_intents i ON i.id = c.intent_id
      LEFT JOIN public.binance_demo_order_ledger l
        ON l.client_order_id = {client_order_id_sql("c")}
     WHERE i.account = 'binance_spot_demo' AND c.action = 'submit'
       AND c.state IN ('sending', 'uncertain') AND c.id > :after_id
       AND NOT (c.state = 'uncertain'
                AND l.lifecycle_state IN ('filled', 'closed', 'reconciled',
                                          'cancelled'))
     ORDER BY c.id
     LIMIT :limit
    """
)

_LEDGER = text(
    """
    SELECT lifecycle_state, broker_order_id,
           metadata ->> 'send_state' AS send_state,
           metadata ->> 'credential_fingerprint' AS fingerprint
      FROM public.binance_demo_order_ledger
     WHERE client_order_id = :cid
    """
)


@dataclass(frozen=True, slots=True)
class Resolution:
    child_id: int
    key: str
    state_before: str
    client_order_id: str
    outcome: str
    detail: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LedgerEvidence:
    state: str
    broker_order_id: str | None
    send_state: str | None
    fingerprint: str | None


async def read_ledger(session: AsyncSession, cid: str) -> LedgerEvidence | None:
    row = (await session.execute(_LEDGER, {"cid": cid})).first()
    if row is None:
        return None
    return LedgerEvidence(
        state=row.lifecycle_state,
        broker_order_id=row.broker_order_id,
        send_state=row.send_state,
        fingerprint=row.fingerprint,
    )


def classify(evidence: LedgerEvidence) -> tuple[str, str | None]:
    """What a ledger row proves: ``(accepted|existed|not_sent|open|unproven, id)``.

    ``existed``: the broker held and ended the order without a fill, but its id was
    never recorded; the order was sent, so it is never released as unsent.
    """
    if evidence.state in FILLED_STATES:
        return (
            ("accepted", evidence.broker_order_id)
            if evidence.broker_order_id
            else (
                "unproven",
                None,
            )
        )
    if evidence.state == "cancelled":
        if evidence.send_state in UNSENT_SEND_STATES:
            return "not_sent", None
        # Terminal at the broker with no fill (an IOC that expired): the order existed.
        if evidence.broker_order_id:
            return "accepted", evidence.broker_order_id
        if evidence.send_state == "cancelled":
            return "existed", None
        return "unproven", None
    return "open", None


async def resolve_unknown_children(
    session_factory: Callable[[], AsyncSession],
    reconcile: ReconcileFn,
    account_ref: AccountRefFn,
    *,
    now: datetime | None = None,
    apply: bool = False,
    limit: int = 50,
    after_id: int = 0,
) -> tuple[list[Resolution], int]:
    """Resolve each unknown submit child once; returns the rows and the next cursor.

    ``apply=False`` writes nothing. Pass the returned cursor as ``after_id`` to move
    past children that stay unresolved.
    """
    moment = now or datetime.now(UTC)
    store = BinanceDemoStore(session_factory)
    async with session_factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        rows = (
            await session.execute(_CANDIDATES, {"limit": limit, "after_id": after_id})
        ).all()
        await session.rollback()
    current = await account_ref()
    out: list[Resolution] = []
    cursor = after_id
    for row in rows:
        cursor = max(cursor, int(row.id))
        out.append(
            await _resolve_one(
                row,
                store=store,
                session_factory=session_factory,
                reconcile=reconcile,
                current=current,
                moment=moment,
                apply=apply,
            )
        )
    return out, cursor


async def _read(
    session_factory: Callable[[], AsyncSession], cid: str
) -> LedgerEvidence | None:
    async with session_factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        evidence = await read_ledger(session, cid)
        await session.rollback()
    return evidence


async def _settle(
    row: Any,
    cid: str,
    evidence: LedgerEvidence,
    *,
    store: BinanceDemoStore,
    moment: datetime,
    apply: bool,
) -> Resolution:
    def done(outcome: str, **detail: Any) -> Resolution:
        return Resolution(
            int(row.id), row.idempotency_key, row.state, cid, outcome, detail
        )

    verdict, broker_id = classify(evidence)
    if verdict in ("open", "unproven"):
        return done("unresolved", ledger_state=evidence.state)
    result = {"client_order_id": cid, "resolver": evidence.state}
    if row.state == "sending" and apply:
        if verdict == "existed":
            await store.finish(
                int(row.id),
                state=ChildState.UNCERTAIN,
                broker_order_id=None,
                result={**result, "status": "uncertain", "broker": "terminal_no_fill"},
                now=moment,
            )
        elif verdict == "accepted":
            await store.finish(
                int(row.id),
                state=ChildState.ACCEPTED,
                broker_order_id=broker_id,
                result={**result, "status": "accepted"},
                now=moment,
            )
        else:
            await store.finish(
                int(row.id),
                state=ChildState.NOT_SENT,
                broker_order_id=None,
                result={**result, "status": "not_sent"},
                now=moment,
                refusal_reason="lower_guard_refused",
            )
    return done(
        {"accepted": "accepted_by_ledger", "existed": "sent_no_fill"}.get(
            verdict, "not_sent_by_ledger"
        ),
        ledger_state=evidence.state,
        send_state=evidence.send_state,
    )


async def _resolve_one(
    row: Any,
    *,
    store: BinanceDemoStore,
    session_factory: Callable[[], AsyncSession],
    reconcile: ReconcileFn,
    current: str | None,
    moment: datetime,
    apply: bool,
) -> Resolution:
    cid = e1_client_order_id(row.idempotency_key)

    def done(outcome: str, **detail: Any) -> Resolution:
        return Resolution(
            int(row.id), row.idempotency_key, row.state, cid, outcome, detail
        )

    evidence = await _read(session_factory, cid)
    if evidence is None:
        # No claim was ever committed. Only an old ``sending`` row proves no send.
        if row.state == "sending" and moment - row.created_at >= STALE_UNCLAIMED_AGE:
            if apply:
                await store.finish(
                    int(row.id),
                    state=ChildState.NOT_SENT,
                    broker_order_id=None,
                    result={
                        "status": "not_sent",
                        "client_order_id": cid,
                        "resolver": "no_ledger_row",
                    },
                    now=moment,
                    refusal_reason="lower_guard_refused",
                )
            return done("not_sent_no_ledger_row")
        return done("unresolved", reason="not_in_ledger")
    if classify(evidence)[0] != "open":
        return await _settle(
            row, cid, evidence, store=store, moment=moment, apply=apply
        )
    # An open row needs the broker: with the credentials the order was sent with.
    if (
        current is None
        or row.plan_account_ref != current
        or (
            evidence.fingerprint is not None
            and evidence.fingerprint != credential_fingerprint(current)
        )
    ):
        return done("unresolved", reason="account_mismatch")
    answer = await reconcile(client_order_id=cid, dry_run=not apply, confirm=apply)
    if not answer.get("success"):
        return done("unresolved", reason=str(answer.get("error_code") or "read_failed"))
    if not apply:
        first = (answer.get("results") or [{}])[0]
        return done(
            "preview", **{k: first[k] for k in ("action", "reason") if k in first}
        )
    after = await _read(session_factory, cid)
    if after is None:
        return done("unresolved", reason="ledger_row_vanished")
    return await _settle(row, cid, after, store=store, moment=moment, apply=apply)
