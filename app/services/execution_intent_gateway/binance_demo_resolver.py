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
* on a ``sending`` child older than ten minutes, recovery locks the child, rechecks
  the lower claim and records ``not_sent`` only if the claim is still absent;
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

from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
from app.services.brokers.binance.spot_demo.lifecycle import LedgerEvidence, classify
from app.services.execution_intent_gateway.binance_demo_ids import (
    client_order_id_sql,
    credential_fingerprint,
    e1_client_order_id,
)
from app.services.execution_intent_gateway.binance_demo_store import BinanceDemoStore
from app.services.execution_intent_gateway.decisions import ChildState

#: Minimum age for considering a ``sending`` child for unclaimed recovery.
STALE_UNCLAIMED_AGE: Final = timedelta(minutes=10)

ReconcileFn = Callable[..., Awaitable[dict[str, Any]]]
AccountRefFn = Callable[[], Awaitable[str | None]]

_CANDIDATES = text(
    f"""
    SELECT c.id, c.intent_id, c.state, c.idempotency_key, c.created_at, i.plan_account_ref
      FROM review.execution_child_requests c
      JOIN review.execution_intents i ON i.id = c.intent_id
      LEFT JOIN public.binance_demo_order_ledger l
        ON l.client_order_id = {client_order_id_sql("c")}
     WHERE i.account = 'binance_spot_demo' AND c.action = 'submit'
       AND c.state IN ('sending', 'uncertain') AND c.id > :after_id
       AND NOT (c.state = 'uncertain'
                AND COALESCE(l.lifecycle_state IN ('filled', 'closed', 'reconciled',
                                                  'cancelled'), FALSE)
                AND NOT (l.lifecycle_state = 'cancelled'
                         AND l.broker_order_id IS NULL
                         AND l.metadata -> 'cancel_evidence' ->> 'broker_order_id' IS NOT NULL))
     ORDER BY c.id
     LIMIT :limit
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
    session_factory: Callable[[], AsyncSession], cid: str, row: Any
) -> LedgerEvidence | None:
    async with session_factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        evidence = await BinanceDemoLedgerService(session).e1_evidence(
            cid,
            intent_id=row.intent_id,
            child_id=int(row.id),
            child_key=row.idempotency_key,
            fingerprint=credential_fingerprint(row.plan_account_ref or ""),
        )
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

    evidence = await _read(session_factory, cid, row)
    if evidence is None:
        # The snapshot selects candidates. A sender may commit while we wait.
        if row.state == "sending" and moment - row.created_at >= STALE_UNCLAIMED_AGE:
            if apply and not await store.finish_unclaimed(
                int(row.id),
                intent_id=row.intent_id,
                child_key=row.idempotency_key,
                now=moment,
            ):
                return done("unresolved", reason="child_or_claim_changed")
            return done("not_sent_no_ledger_row")
        return done("unresolved", reason="not_in_ledger")
    if evidence.state == "account_mismatch":
        return done("unresolved", reason="account_mismatch")
    if classify(evidence)[0] != "open" and not evidence.legacy_cancel_id:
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
    after = await _read(session_factory, cid, row)
    if after is None:
        return done("unresolved", reason="ledger_row_vanished")
    return await _settle(row, cid, after, store=store, moment=moment, apply=apply)
