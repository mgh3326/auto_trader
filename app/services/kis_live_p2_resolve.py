"""Operator-attested terminalization of one unresolved P2 NXT pilot claim.

hk 7444, hk doc ``decision/2026-11-30/at-p2-000270-not-accepted``: the operator
accepted broker non-acceptance evidence (two complete KIS daily-order reads and
the app's unfilled list) for exactly one claim. This lever closes that claim as
``rejected`` with zero fill and the decision doc as the audit reference.

It is a closed allowlist of one claim id and one decision doc key. It creates no
general absence rule, resends nothing and changes no recovery or dispatch path.
"""

import os
from typing import Any

from app.services.kis_live_p2_dispatch import GATE

ATTESTED_TERMINAL_SOURCE = "operator_attested_non_acceptance"
DEFAULT_ACTOR = "operator"
DEFAULT_REASON = "operator_attested_broker_non_acceptance"

# Closed allowlist: claim id -> the exact hk decision doc key it may cite.
ALLOWED_DECISION_REFS: dict[str, str] = {
    "p2-20261130-nxt_pre-000270-buy": ("decision/2026-11-30/at-p2-000270-not-accepted"),
}

# Closed refusal vocabulary. Every refusal is a refusal, never a partial write.
REFUSALS = (
    "claim_not_allowlisted",
    "decision_ref_not_allowed",
    "claim_not_found",
    "claim_not_unresolved",
    "claim_has_broker_evidence",
    "claim_events_unexpected",
    "claim_terminal",
)

RESOLVED = "resolved"
ALREADY_RESOLVED = "already_resolved"

_TERMINAL_KINDS = frozenset({"filled", "cancelled", "rejected"})
_BROKER_EVIDENCE_KINDS = frozenset({"ack", "cancel_claim", "cancel_ack", "cost_update"})
_IGNORED_KINDS = frozenset({"kill", "buy_ceiling"})
_ALLOWED_KINDS = frozenset({"claim", "unresolved"})


class AttestedResolveRefused(RuntimeError):
    """The allowlisted claim cannot be terminalized from the given evidence."""

    def __init__(self, reason: str) -> None:
        if reason not in REFUSALS:
            raise ValueError(f"unknown attested resolve refusal {reason!r}")
        super().__init__(f"P2 attested resolve refused: {reason}")
        self.reason = reason


def _refuse(reason: str) -> None:
    raise AttestedResolveRefused(reason)


def evaluate_resolve(events: Any, *, signal_id: str, decision_ref: str) -> str:
    """Judge one claim from its journal events. Pure; no DB and no clock.

    Returns ``resolved`` when the second commit is legal, ``already_resolved``
    when this lever already closed the claim (a no-op), and raises
    :class:`AttestedResolveRefused` otherwise.
    """
    expected = ALLOWED_DECISION_REFS.get(signal_id)
    if expected is None:
        _refuse("claim_not_allowlisted")
    if decision_ref != expected:
        _refuse("decision_ref_not_allowed")
    group = [
        event
        for event in events
        if event.signal_id == signal_id and event.kind not in _IGNORED_KINDS
    ]
    if not group or group[0].kind != "claim":
        _refuse("claim_not_found")
    kinds = {event.kind for event in group}
    if kinds & _TERMINAL_KINDS:
        if any(
            event.kind == "rejected"
            and event.payload.get("decision_ref") == decision_ref
            and event.payload.get("terminal_source") == ATTESTED_TERMINAL_SOURCE
            for event in group
        ):
            return ALREADY_RESOLVED
        _refuse("claim_terminal")
    if kinds & _BROKER_EVIDENCE_KINDS:
        _refuse("claim_has_broker_evidence")
    if "unresolved" not in kinds or group[-1].kind != "unresolved":
        _refuse("claim_not_unresolved")
    if kinds - _ALLOWED_KINDS:
        _refuse("claim_events_unexpected")
    return RESOLVED


def _require_label(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"P2 attested resolve requires a non-empty {name}")
    return value


async def resolve_claim(
    journal: Any,
    *,
    claim: str,
    decision_ref: str,
    actor: str = DEFAULT_ACTOR,
    reason: str = DEFAULT_REASON,
    commit: bool = False,
    now: Any,
) -> dict[str, Any]:
    """Preview (default) or append the attested terminal event.

    ``commit`` is the explicit confirmation, as ``--confirm`` is for the order
    paths; it also requires the live pilot gate to be exactly ``true``.
    """
    _require_label(claim, "claim id")
    _require_label(decision_ref, "decision reference")
    _require_label(actor, "actor")
    _require_label(reason, "reason")
    if not commit:
        outcome = evaluate_resolve(
            (await journal.snapshot(now)).events,
            signal_id=claim,
            decision_ref=decision_ref,
        )
        return {
            "mode": "dry_run",
            "claim": claim,
            "decision_ref": decision_ref,
            "status": outcome,
        }
    if os.environ.get(GATE) != "true":
        raise PermissionError("P2 live gate must be exactly true")
    result = await journal.resolve_unaccepted_claim(
        claim,
        now,
        decision_ref=decision_ref,
        actor=actor,
        reason=reason,
    )
    return {"mode": "commit", "claim": claim} | result
