"""P7 GET-only recovery and cancellation of journal-owned orders."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .client import (
    ClientError,
    ExchangeRejected,
    PreWireRefused,
    SpotClient,
    _confirmed,
)
from .evidence import (
    EvidenceError,
    ExpectedOrder,
    OrderEvidence,
    effective_limit_price,
    validate_observation_progress,
    validate_order_and_trades,
)
from .journal import Journal, claim_key
from .rejections import valid_proof


class OperationRefused(ValueError):
    """Stable service refusal, without raw broker or database messages."""


@dataclass(frozen=True, slots=True)
class Confirmation:
    request_id: str
    confirm: str

    def check(self) -> None:
        if os.environ.get(
            "BINANCE_SPOT_LIVE_PILOT_ENABLED"
        ) != "true" or not _confirmed(self.request_id, self.confirm):
            raise OperationRefused("order_gate_closed")


def _claim(events: Sequence[Mapping[str, Any]], key: str) -> Mapping[str, Any]:
    matches = [
        row
        for row in events
        if row.get("kind") == "claim" and row.get("event_key") == key
    ]
    if len(matches) != 1:
        raise OperationRefused("pilot_order_not_found")
    return matches[0]


def _expected(
    events: Sequence[Mapping[str, Any]], claim: Mapping[str, Any]
) -> ExpectedOrder:
    key = claim["event_key"]
    dispatches = [
        row
        for row in events
        if row.get("kind") == "dispatch" and row.get("event_key") == key
    ]
    if len(dispatches) != 1:
        raise OperationRefused("order_not_dispatched")
    observations = [
        row
        for row in events
        if row.get("kind") == "observation" and row.get("event_key") == key
    ]
    known_id = None
    accepted = [
        row
        for row in events
        if row.get("kind") == "outcome"
        and row.get("event_key") == key
        and isinstance(row.get("details"), Mapping)
        and row["details"].get("status") == "accepted"
    ]
    if len(accepted) > 1:
        raise OperationRefused("journal_evidence_invalid")
    if accepted and "order_id" in accepted[0]["details"]:
        order_id = accepted[0]["details"]["order_id"]
        if type(order_id) is not int or order_id < 0:
            raise OperationRefused("journal_evidence_invalid")
        known_id = order_id
    if observations:
        details = observations[-1].get("details")
        if (
            not isinstance(details, Mapping)
            or type(details.get("order_id")) is not int
            or details["order_id"] < 0
            or (known_id is not None and details["order_id"] != known_id)
        ):
            raise OperationRefused("journal_evidence_invalid")
        known_id = details["order_id"]
    cancel_dispatches = {
        row.get("event_key") for row in events if row.get("kind") == "cancel_dispatch"
    }
    cancel_ids = []
    for row in events:
        if (
            row.get("kind") != "cancel_claim"
            or row.get("event_key") not in cancel_dispatches
        ):
            continue
        details = row.get("details")
        if (
            isinstance(details, Mapping)
            and details.get("order_key") == key
            and details.get("order_id") == known_id
        ):
            cancel_ids.append(row["event_key"])
    if (
        not isinstance(key, str)
        or not isinstance(claim.get("symbol"), str)
        or claim.get("side") not in {"BUY", "SELL"}
        or claim.get("time_in_force") not in {"GTC", "IOC"}
        or type(claim.get("limit_price")) is not Decimal
        or type(claim.get("quantity")) is not Decimal
    ):
        raise OperationRefused("journal_claim_invalid")
    try:
        effective_price = effective_limit_price(claim, dispatches[0])
    except EvidenceError:
        raise OperationRefused("journal_claim_invalid") from None
    return ExpectedOrder(
        key,
        claim["symbol"],
        claim["side"],
        claim["time_in_force"],
        effective_price,
        claim["quantity"],
        known_order_id=known_id,
        cancel_client_ids=tuple(cancel_ids),
    )


def _pending_cancel(events: Sequence[Mapping[str, Any]], order_key: str) -> bool:
    for row in events:
        details = row.get("details")
        if (
            row.get("kind") != "cancel_claim"
            or not isinstance(details, Mapping)
            or details.get("order_key") != order_key
        ):
            continue
        cancel_key = row.get("event_key")
        outcome = next(
            (
                event
                for event in events
                if event.get("kind") == "cancel_outcome"
                and event.get("event_key") == cancel_key
            ),
            None,
        )
        if (
            outcome is not None
            and isinstance(outcome.get("details"), Mapping)
            and outcome["details"].get("status") == "not_sent"
        ):
            dispatched = any(
                event.get("kind") == "cancel_dispatch"
                and event.get("event_key") == cancel_key
                for event in events
            )
            if dispatched and outcome["details"].get("proof") != "client_pre_wire":
                raise OperationRefused("journal_evidence_invalid")
            continue
        if (
            outcome is not None
            and isinstance(outcome.get("details"), Mapping)
            and outcome["details"].get("status") == "rejected"
        ):
            if not valid_proof(outcome["details"], "DELETE") or not any(
                event.get("kind") == "cancel_dispatch"
                and event.get("event_key") == cancel_key
                for event in events
            ):
                raise OperationRefused("journal_evidence_invalid")
            continue
        dispatch = next(
            (
                event
                for event in events
                if event.get("kind") == "cancel_dispatch"
                and event.get("event_key") == cancel_key
            ),
            None,
        )
        if dispatch is None:
            return True
        terminal = [
            event
            for event in events
            if event.get("kind") == "observation"
            and event.get("event_key") == order_key
            and event.get("id", 0) > dispatch.get("id", 0)
            and isinstance(event.get("details"), Mapping)
            and event["details"].get("status")
            in {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
        ]
        if not terminal:
            return True
    return False


class PilotOperations:
    def __init__(self, journal: Journal, client: SpotClient) -> None:
        self.journal = journal
        self.client = client

    async def _close_unsent_cancel_claims(
        self, events: Sequence[Mapping[str, Any]], order_key: str
    ) -> list[Mapping[str, Any]]:
        """The exclusive journal lease proves a markerless claim never sent."""
        changed = False
        for row in events:
            details = row.get("details")
            if (
                row.get("kind") != "cancel_claim"
                or not isinstance(details, Mapping)
                or details.get("order_key") != order_key
            ):
                continue
            key = row.get("event_key")
            if not isinstance(key, str):
                raise OperationRefused("journal_evidence_invalid")
            if any(
                event.get("event_key") == key
                and event.get("kind") in {"cancel_dispatch", "cancel_outcome"}
                for event in events
            ):
                continue
            if not await self.journal.not_sent(
                key, reason="pre_send_orphan", cancel=True
            ):
                raise OperationRefused("cancel_unresolved")
            changed = True
        return await self.journal.events() if changed else list(events)

    async def _settle(
        self,
        claim: Mapping[str, Any],
        events: Sequence[Mapping[str, Any]],
        confirmation: Confirmation,
    ) -> OrderEvidence:
        expected = _expected(events, claim)
        if expected.known_order_id is None:
            response = await self.client.get_order(
                expected.symbol,
                request_id=confirmation.request_id,
                confirm=confirmation.confirm,
                client_order_id=expected.client_order_id,
            )
        else:
            response = await self.client.get_order(
                expected.symbol,
                request_id=confirmation.request_id,
                confirm=confirmation.confirm,
                order_id=expected.known_order_id,
            )
        if (
            not isinstance(response, Mapping)
            or type(response.get("orderId")) is not int
        ):
            raise OperationRefused("order_evidence_incomplete")
        trades = await self.client.trades(expected.symbol, response["orderId"])
        try:
            evidence = validate_order_and_trades(
                expected, response, trades, trades_complete=True
            )
        except EvidenceError:
            raise OperationRefused("order_evidence_incomplete") from None
        observation = {
            "order_id": evidence.order_id,
            "status": evidence.status,
            "executed_quantity": str(evidence.executed_quantity),
            "quote_quantity": str(evidence.quote_quantity),
            "order_time_ms": evidence.order_time_ms,
        }
        previous = [
            row
            for row in events
            if row.get("kind") == "observation"
            and row.get("event_key") == expected.client_order_id
        ]
        if previous:
            details = previous[-1].get("details")
            try:
                if not isinstance(details, Mapping):
                    raise EvidenceError("order_observation_regressed")
                validate_observation_progress(details, observation)
            except EvidenceError:
                raise OperationRefused("order_observation_regressed") from None
        await self.journal.record_evidence(
            expected.client_order_id,
            expected.symbol,
            observation,
            evidence.fills,
        )
        return evidence

    async def reconcile(
        self, order_key: str, confirmation: Confirmation
    ) -> dict[str, Any]:
        """Resolve one owned order by GET only; it can never resend a claim."""
        confirmation.check()
        await self.client.readiness()
        events = await self.journal.events()
        claim = _claim(events, order_key)
        # A reconcile confirmation authorizes this claim, not an arbitrary key.
        if claim.get("request_id") != confirmation.request_id:
            raise OperationRefused("confirm_order_mismatch")
        events = await self._close_unsent_cancel_claims(events, order_key)
        outcomes = [
            row
            for row in events
            if row.get("kind") == "outcome" and row.get("event_key") == order_key
        ]
        if len(outcomes) == 1:
            details = outcomes[0].get("details")
            if isinstance(details, Mapping) and details.get("status") == "rejected":
                if not valid_proof(details, "POST"):
                    raise OperationRefused("journal_evidence_invalid")
                return {"client_order_id": order_key, "status": "rejected", "fills": []}
            if isinstance(details, Mapping) and details.get("status") == "not_sent":
                dispatched = any(
                    row.get("kind") == "dispatch" and row.get("event_key") == order_key
                    for row in events
                )
                if dispatched and details.get("proof") != "client_pre_wire":
                    raise OperationRefused("order_unresolved")
                return {"client_order_id": order_key, "status": "not_sent", "fills": []}
        if not any(
            row.get("kind") == "dispatch" and row.get("event_key") == order_key
            for row in events
        ):
            outcome = outcomes[0] if len(outcomes) == 1 else None
            if outcome is None:
                if not await self.journal.not_sent(order_key, reason="pre_send_orphan"):
                    raise OperationRefused("order_unresolved")
            elif (
                not isinstance(outcome.get("details"), Mapping)
                or outcome["details"].get("status") != "not_sent"
            ):
                raise OperationRefused("order_unresolved")
            return {"client_order_id": order_key, "status": "not_sent", "fills": []}
        evidence = await self._settle(claim, events, confirmation)
        return {
            "client_order_id": order_key,
            "status": evidence.status,
            "fills": list(evidence.fills),
        }

    async def cancel(
        self, order_key: str, confirmation: Confirmation
    ) -> dict[str, Any]:
        """Send at most one DELETE for a new cancel claim, including when killed."""
        confirmation.check()
        await self.client.readiness()
        events = await self.journal.events()
        events = await self._close_unsent_cancel_claims(events, order_key)
        prior = [
            row
            for row in events
            if row.get("kind") in {"claim", "cancel_claim"}
            and row.get("request_id") == confirmation.request_id
        ]
        if prior:
            row = prior[0]
            details = row.get("details")
            if (
                row.get("kind") != "cancel_claim"
                or not isinstance(details, Mapping)
                or details.get("order_key") != order_key
            ):
                raise OperationRefused("request_id_conflict")
            result = next(
                (
                    entry
                    for entry in events
                    if entry.get("kind") == "cancel_outcome"
                    and entry.get("event_key") == row["event_key"]
                ),
                None,
            )
            if result and result["details"].get("status") == "accepted":
                try:
                    await self._settle(_claim(events, order_key), events, confirmation)
                except (ClientError, OperationRefused, EvidenceError):
                    pass
            return {
                "cancel_id": row["event_key"],
                "status": result["details"].get("status", "uncertain")
                if result
                else "uncertain",
            }
        claim = _claim(events, order_key)
        if _pending_cancel(events, order_key):
            raise OperationRefused("cancel_unresolved")
        evidence = await self._settle(claim, events, confirmation)
        if evidence.status not in {"NEW", "PARTIALLY_FILLED"}:
            raise OperationRefused("order_not_open")
        symbol = claim["symbol"]
        key = claim_key(confirmation.request_id, cancel=True)
        created = await self.journal.claim_cancel(
            confirmation.request_id,
            order_key=order_key,
            symbol=symbol,
            order_id=evidence.order_id,
        )
        if not created:
            raise OperationRefused("cancel_claim_conflict")

        async def before_send() -> bool:
            confirmation.check()
            current = await self.journal.events()
            current_claim = _claim(current, order_key)
            latest = await self._settle(current_claim, current, confirmation)
            if latest.order_id != evidence.order_id or latest.status not in {
                "NEW",
                "PARTIALLY_FILLED",
            }:
                return False
            return await self.journal.dispatch(key, cancel=True)

        try:
            response = await self.client.cancel(
                request_id=confirmation.request_id,
                confirm=confirmation.confirm,
                symbol=symbol,
                order_id=evidence.order_id,
                before_send=before_send,
            )
        except ExchangeRejected as exc:
            if not valid_proof(exc.proof, "DELETE") or not await self.journal.outcome(
                key, exc.proof, cancel=True
            ):
                raise OperationRefused("cancel_outcome_conflict") from None
            return {"cancel_id": key, "status": "rejected"}
        except PreWireRefused:
            if not await self.journal.outcome(
                key, {"status": "not_sent", "proof": "client_pre_wire"}, cancel=True
            ):
                raise OperationRefused("cancel_outcome_conflict")
            return {"cancel_id": key, "status": "not_sent"}
        except (ClientError, OperationRefused):
            if await self.journal.not_sent(key, reason="pre_send_refused", cancel=True):
                return {"cancel_id": key, "status": "not_sent"}
            await self.journal.outcome(key, {"status": "uncertain"}, cancel=True)
            return {"cancel_id": key, "status": "uncertain"}
        valid_ack = (
            isinstance(response, Mapping)
            and response.get("symbol") == symbol
            and type(response.get("orderId")) is int
            and response.get("orderId") == evidence.order_id
            and response.get("origClientOrderId") == order_key
            and response.get("clientOrderId") == key
            and response.get("status") == "CANCELED"
        )
        status = "accepted" if valid_ack else "uncertain"
        if not await self.journal.outcome(key, {"status": status}, cancel=True):
            raise OperationRefused("cancel_outcome_conflict")
        if status == "accepted":
            try:
                events = await self.journal.events()
                await self._settle(_claim(events, order_key), events, confirmation)
            except (ClientError, OperationRefused, EvidenceError):
                pass
        return {"cancel_id": key, "status": status}
