"""P7 GET-only recovery of journal-owned orders."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .client import SpotClient, _confirmed
from .evidence import (
    EvidenceError,
    ExpectedOrder,
    OrderEvidence,
    effective_limit_price,
    validate_observation_progress,
    validate_order_and_trades,
    validate_prior_fills,
)
from .journal import Journal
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
            "executed_quantity": format(evidence.executed_quantity, "f"),
            "quote_quantity": format(evidence.quote_quantity, "f"),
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
        previous_fills = [
            row
            for row in events
            if row.get("kind") == "fill"
            and row.get("event_key") == expected.client_order_id
        ]
        try:
            validate_prior_fills(previous_fills, evidence.fills)
        except EvidenceError:
            raise OperationRefused("trade_history_conflict") from None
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
