"""Closed send-field report for the mock order previews (hk 7514).

A mock order is sent only when the caller supplies the fields named here: a
non-blank ``strategy`` (the attribution the order is booked to) and, for an
actual send, ``confirm=True``. A preview (``dry_run=True``) answers with the
fields a send would still need, each with the closed reason the send path
would raise for it, so a caller can fix the call before sending.

This module is the one place those names and reasons are spelled. It is pure:
no database, no broker, no clock. The send paths keep their own gates and are
not changed by it; it only reports them.
"""

from __future__ import annotations

from typing import Any

from app.services.kis_mock_attribution import InvalidStrategy, validate_strategy

MISSING_SEND_FIELDS_KEY = "missing_send_fields"

FIELD_STRATEGY = "strategy"
FIELD_CONFIRM = "confirm"

# The same codes the send paths raise: resolve_attribution's MissingAttribution
# (attribution_required) and its InvalidStrategy (placeholder_strategy), and
# the confirm check both mock tools apply when dry_run is False.
REASON_ATTRIBUTION_REQUIRED = "attribution_required"
REASON_PLACEHOLDER_STRATEGY = "placeholder_strategy"
REASON_CONFIRM_REQUIRED = "confirm_required"


def strategy_reason(strategy: object) -> str | None:
    """Closed reason the send path raises for ``strategy``, or None when usable.

    An absent strategy is ``attribution_required``. A blank or placeholder one is
    ``placeholder_strategy``, the same refusal ``validate_strategy`` makes on the
    send path.
    """
    if strategy is None:
        return REASON_ATTRIBUTION_REQUIRED
    try:
        validate_strategy(strategy)
    except InvalidStrategy:
        return REASON_PLACEHOLDER_STRATEGY
    return None


def missing_send_fields(*, strategy: object, confirm: object) -> list[dict[str, str]]:
    """Fields a send still needs, in the order the send path checks them.

    Each entry is ``{"field": <name>, "reason": <closed code>}``. An empty list
    means the call is complete: a send with ``dry_run=False`` would pass the
    attribution and confirm checks.
    """
    fields: list[dict[str, str]] = []
    reason = strategy_reason(strategy)
    if reason is not None:
        fields.append({"field": FIELD_STRATEGY, "reason": reason})
    if confirm is not True:
        fields.append({"field": FIELD_CONFIRM, "reason": REASON_CONFIRM_REQUIRED})
    return fields


def attach_missing_send_fields(
    response: dict[str, Any], *, strategy: object, confirm: object
) -> dict[str, Any]:
    """Add ``missing_send_fields`` to a preview response, in place, and return it."""
    response[MISSING_SEND_FIELDS_KEY] = missing_send_fields(
        strategy=strategy, confirm=confirm
    )
    return response
