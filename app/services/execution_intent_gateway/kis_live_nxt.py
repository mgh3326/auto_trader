"""KIS live NXT submit through the P2 shared journal (hk 8288).

An E1 kis_live v3 intent whose plan venue is NXT is sent only by the existing P2
transport (:func:`app.services.kis_live_p2_adapter.submit`, which opens the one
``PilotDispatch``) and only after ``PilotJournal.claim`` admits it with origin
``e1``. The claim runs at the send edge, so P2 and E1 share the one-order,
one-position, daily and kill limits atomically (decision
``decision/2026-12-05/at-8288-nxt-shared-journal`` D2, D4, D6).

Outcomes:

- every refusal before the claim, and every claim refusal, is ``not_sent`` with a
  closed reason (no broker call happened);
- ``accepted`` only when the broker returned order and branch numbers and the
  journal ACK was written;
- anything else after the claim is uncertain and is never resent (recovery is
  hk 8458).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from typing import TYPE_CHECKING, Any

from app.schemas.execution_intent import SubmitChild
from app.services.execution_intent_gateway.decisions import IntentSnapshot, Refusal
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.live_authority import (
    SqlStrategyReader,
    check_live_strategy,
    kis_live_enabled,
    kis_live_nxt_enabled,
)
from app.services.kis_mock_runner.control import KillMode

if TYPE_CHECKING:
    from app.services.execution_intent_gateway.kis_live_forwarder import (
        KisLiveForwarder,
    )

logger = logging.getLogger(__name__)

NXT_SESSIONS = ("nxt_pre", "nxt_after")
#: ``app.services.kis_live_p2_dispatch.GATE``; the package keeps P2 modules out of
#: its module-level imports, so the name is repeated (a test keeps them equal).
P2_GATE = "KIS_LIVE_P2_NXT_ENABLED"
E1_ORIGIN = "e1"
#: Pilot claim codes that prove the claim (and so the send) never happened. A
#: duplicate claim of the same signal is deliberately absent: its first send may
#: have happened, so it is never a proof of "not sent".
CLAIM_REFUSALS = frozenset(
    {
        Refusal.PILOT_KILLED.value,
        Refusal.PILOT_ORDER_PENDING.value,
        Refusal.PILOT_DAILY_ORDER_LIMIT.value,
        Refusal.PILOT_DAILY_LOSS_LIMIT.value,
        Refusal.PILOT_GLOBAL_KILL.value,
        Refusal.PILOT_ACCOUNT_BINDING.value,
        Refusal.PILOT_POSITION_OPEN.value,
        Refusal.PILOT_ENVELOPE_REFUSED.value,
        Refusal.PILOT_SELL_ENTRY_MISMATCH.value,
    }
)
_DIGITS = re.compile(r"[0-9]+")


def is_nxt_intent(intent: IntentSnapshot) -> bool:
    return (
        intent.account == "kis_live"
        and intent.venue == "nxt"
        and intent.plan_venue == "NXT"
        and intent.plan_session in NXT_SESSIONS
    )


def signal_id_for(idempotency_key: str) -> str:
    """The P2 signal id of an E1 child: a pure function of its journal key."""
    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()[:32]
    return f"e1-{digest}"


def _not_sent(reason: str, signal_id: str | None = None) -> ForwardResult:
    result: dict[str, Any] = {"success": False}
    if signal_id is not None:
        result["p2_signal_id"] = signal_id
    return ForwardResult(False, None, result, not_sent_reason=reason)


def _gates_on(environment: Any) -> str | None:
    if not kis_live_enabled(environment):
        return Refusal.KIS_LIVE_DISABLED.value
    if not kis_live_nxt_enabled(environment) or os.environ.get(P2_GATE) != "true":
        return Refusal.KIS_LIVE_NXT_DISABLED.value
    return None


def e1_open_entry(
    events: tuple[Any, ...], *, symbol: str, strategy: str
) -> tuple[str, int, int] | None:
    """The one open e1-origin entry of this strategy and symbol, if exactly one."""
    from app.services.kis_live_p2_journal import (
        claim_origin,
        group_order_events,
        payload_quantity,
    )

    entries: dict[str, tuple[str, int, int]] = {}
    exited: set[str] = set()
    for signal_id, group in group_order_events(events).items():
        order = group[0].payload
        fill = next((event for event in group if event.kind == "filled"), None)
        if order.get("side") == "sell":
            # Only a filled sell closes its entry (the journal admission rule).
            if fill is not None:
                exited.add(order.get("entry_signal_id"))
            continue
        if (
            fill is not None
            and claim_origin(order) == E1_ORIGIN
            and order.get("strategy") == strategy
            and order.get("symbol") == symbol
        ):
            entries[signal_id] = (
                signal_id,
                fill.payload["fill_price"],
                payload_quantity(fill.payload),
            )
    open_entries = [entry for key, entry in entries.items() if key not in exited]
    return open_entries[0] if len(open_entries) == 1 else None


async def submit_nxt(
    owner: KisLiveForwarder, intent: IntentSnapshot, request: SubmitChild
) -> ForwardResult:
    from app.services.kis_live_p2_journal import PilotJournalBlocked, check_envelope
    from app.services.kis_live_p2_limits import P2_PRICE_CAP, p2_order_quantity

    signal = signal_id_for(request.idempotency_key)
    refusal = _gates_on(owner.environment)
    if refusal:
        return _not_sent(refusal)
    session = intent.plan_session
    price, quantity = request.limit_price_krw, request.quantity
    if type(price) is not int or not 0 < price <= P2_PRICE_CAP:
        return _not_sent(Refusal.PILOT_ORDER_TERMS_REFUSED.value)
    if intent.side == "buy" and quantity != p2_order_quantity(price):
        return _not_sent(Refusal.PILOT_ORDER_TERMS_REFUSED.value)
    refusal = await owner._initial_refusal(intent, cancel=False)
    if refusal:
        return _not_sent(refusal)
    journal = owner.p2_journal()
    payload: dict[str, Any] = {
        "symbol": intent.symbol,
        "account_ref": intent.plan_account_ref,
        "side": intent.side,
        "price": price,
        "quantity": quantity,
        "session": session,
        "venue": "NXT",
        "entry_signal_id": None,
        "entry_price": None,
        "origin": E1_ORIGIN,
        "strategy": intent.strategy,
        "intent_id": str(intent.intent_id),
        "e1_child_key": request.idempotency_key,
    }
    if intent.side == "sell":
        try:
            snapshot = await journal.snapshot(owner.clock())
        except Exception as exc:  # noqa: BLE001 - unreadable journal is not approval
            logger.error("p2 journal read failed: error_class=%s", type(exc).__name__)
            return _not_sent(Refusal.STRATEGY_UNAVAILABLE.value)
        entry = e1_open_entry(
            snapshot.events, symbol=intent.symbol, strategy=intent.strategy
        )
        if entry is None or entry[2] != quantity:
            return _not_sent(Refusal.PILOT_SELL_ENTRY_MISMATCH.value)
        payload["entry_signal_id"], payload["entry_price"] = entry[0], entry[1]
    elif intent.side != "buy":
        return _not_sent(Refusal.LOWER_GUARD_REFUSED.value)
    try:
        check_envelope(owner.clock(), payload)
    except PilotJournalBlocked as exc:
        return _not_sent(exc.code)
    except ValueError:
        return _not_sent(Refusal.PILOT_ORDER_TERMS_REFUSED.value)

    state: dict[str, Any] = {"claimed": False, "refusal": None, "duplicate": False}

    async def claim_send() -> None:
        state["refusal"] = await _edge_refusal(owner, intent, edge)
        if state["refusal"] is not None:
            raise PermissionError("E1 NXT authority refused before claim")
        try:
            await journal.claim(signal, owner.clock(), payload)
        except PilotJournalBlocked as exc:
            if exc.code in CLAIM_REFUSALS:
                state["refusal"] = exc.code
            elif exc.code == "pilot_signal_claimed":
                # The first claim of this key may have reached the broker.
                state["duplicate"] = True
            raise
        except ValueError:
            state["refusal"] = Refusal.PILOT_ORDER_TERMS_REFUSED.value
            raise
        state["claimed"] = True

    from app.services.execution_intent_gateway.kis_live_forwarder import _EdgeGate

    edge = _EdgeGate(owner, intent, cancel=False)
    result: dict[str, Any] = {}
    try:
        result = await owner.p2_submit(
            signal_id=signal,
            symbol=intent.symbol,
            side=intent.side,
            account_ref=intent.plan_account_ref,
            price=price,
            confirm=True,
            before_send=claim_send,
            quantity=quantity,
        )
    except asyncio.CancelledError:
        if state["claimed"]:
            await asyncio.shield(_settle_cancelled_claim(owner, journal, signal))
        raise
    except Exception as exc:  # noqa: BLE001 - classified below
        logger.error("kis live nxt send failed: error_class=%s", type(exc).__name__)
        result = {"error_class": type(exc).__name__}
    finally:
        await edge.close()
    if state["duplicate"]:
        return ForwardResult(False, None, {"success": False, "p2_signal_id": signal})
    if not state["claimed"]:
        # No claim was written, so the P2 transport never reached the wire.
        return _not_sent(state["refusal"] or Refusal.LOWER_GUARD_REFUSED.value, signal)
    return await _after_claim(owner, journal, signal, result)


async def _edge_refusal(
    owner: KisLiveForwarder, intent: IntentSnapshot, edge: Any
) -> str | None:
    """Every gate re-read at the send edge, just before the claim.

    Like the KRX edge, one transaction holds the registry send lock, the
    level-plan publisher lock (with the plan version re-read) and the
    ``kis_live_kr`` kill row FOR SHARE until the HTTP attempt returns: a pause, a
    newer plan or a freeze committed meanwhile waits for the send (``edge`` is
    the caller's :class:`_EdgeGate`, which closes the session afterwards).
    """
    from sqlalchemy import text

    from app.services.execution_intent_gateway.kis_live_forwarder import (
        _arm_transaction_timeouts,
        _same_ref,
        _wire_account_ref,
    )
    from app.services.execution_intent_gateway.level_plan_source import (
        latest_level_plan_version,
    )

    refusal = _gates_on(owner.environment)
    if refusal:
        return refusal
    try:
        edge._session_cm = owner.session_factory()
        edge._session = session = await edge._session_cm.__aenter__()
        if not await _arm_transaction_timeouts(session):
            return Refusal.STRATEGY_UNAVAILABLE.value
        reader = SqlStrategyReader(session, prove_send_lock=True)
        if not await check_live_strategy(reader, strategy=intent.strategy, market="kr"):
            return Refusal.STRATEGY_NOT_LIVE.value
        if intent.level_plan_id is None or intent.plan_version is None:
            return Refusal.PLAN_VERSION_STALE.value
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))"),
            {"key": f"level-plan:kr_nxt:{intent.symbol}"},
        )
        latest = await latest_level_plan_version(
            session, market="kr_nxt", symbol=intent.symbol
        )
        if latest != intent.plan_version:
            return Refusal.PLAN_VERSION_STALE.value
        kill = await owner.kill_switch.read_for_send(session, account="kis_live_kr")
        if kill.mode is not KillMode.ACTIVE:
            return Refusal.SUBMISSIONS_KILLED.value
        if not await reader.send_lock_still_owned(intent.strategy):
            return Refusal.STRATEGY_UNAVAILABLE.value
    except Exception as exc:  # noqa: BLE001 - unreadable authority is not approval
        logger.error("kis live nxt edge failed: error_class=%s", type(exc).__name__)
        return Refusal.STRATEGY_UNAVAILABLE.value
    # The checks below are synchronous and follow the last database wait.
    actual, _route = _wire_account_ref()
    if not _same_ref(intent.plan_account_ref, actual):
        return Refusal.ACCOUNT_MISMATCH.value
    if owner.clock() >= intent.expires_at:
        return Refusal.AUTHORIZATION_EXPIRED.value
    if not owner._clock_in_session(intent):
        return Refusal.SESSION_CLOSED.value
    return _gates_on(owner.environment)


async def _settle_cancelled_claim(
    owner: KisLiveForwarder, journal: Any, signal: str
) -> None:
    """A claim whose send was cancelled must not stay pending in the journal.

    Revoking the attempt succeeds only before the wire was crossed; then the
    claim provably sent nothing and is closed ``rejected``. Otherwise it is
    ``unresolved`` (recovery hk 8458).
    """
    from app.services.brokers.kis.domestic_attempt import current_attempt

    attempt = current_attempt()
    unsent = attempt is not None and attempt.revoke()
    try:
        if unsent:
            await journal.append(
                signal, "rejected", owner.clock(), {"reason": "revoked_before_send"}
            )
        else:
            await journal.append(
                signal, "unresolved", owner.clock(), {"source": "e1_cancelled"}
            )
    except Exception as exc:  # noqa: BLE001 - nothing more can be proven here
        logger.error("p2 cancel settle failed: error_class=%s", type(exc).__name__)


async def _after_claim(
    owner: KisLiveForwarder, journal: Any, signal: str, result: dict[str, Any]
) -> ForwardResult:
    safe: dict[str, Any] = {"p2_signal_id": signal, "requested_venue": "NXT"}
    if result.get("proven_not_created") is True:
        try:
            await journal.append(
                signal, "rejected", owner.clock(), {"reason": "broker_proved_no_order"}
            )
        except Exception as exc:  # noqa: BLE001 - the broker proof still holds
            logger.error("p2 reject append failed: error_class=%s", type(exc).__name__)
        return ForwardResult(
            False, None, safe | {"success": False}, not_sent_reason="broker_rejected"
        )
    odno, branch = result.get("order_id"), result.get("krx_fwdg_ord_orgno")
    if (
        result.get("confirmed_accepted") is True
        and result.get("broker_status") == "accepted"
        and isinstance(odno, str)
        and _DIGITS.fullmatch(odno)
        and odno.strip("0")
        and isinstance(branch, str)
        and _DIGITS.fullmatch(branch)
    ):
        try:
            await journal.append(
                signal,
                "ack",
                owner.clock(),
                {
                    "order_no": odno,
                    "branch_no": branch,
                    "source": "e1_submit_ack",
                    "order_time": result.get("order_time"),
                    "ledger_id": result.get("ledger_id"),
                },
            )
        except Exception as exc:  # noqa: BLE001 - unwritten ACK stays uncertain
            logger.error("p2 ack append failed: error_class=%s", type(exc).__name__)
            return ForwardResult(False, None, safe | {"success": False})
        return ForwardResult(
            True,
            odno,
            safe
            | {
                "success": True,
                "krx_fwdg_ord_orgno": branch,
                "ledger_id": result.get("ledger_id"),
            },
        )
    try:
        await journal.append(signal, "unresolved", owner.clock(), {"source": "e1"})
    except Exception as exc:  # noqa: BLE001 - the pending claim already blocks
        logger.error("p2 unresolved append failed: error_class=%s", type(exc).__name__)
    return ForwardResult(False, None, safe | {"success": False})
