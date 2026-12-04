"""Safe, durable audit projections for auto-approve demotions.

The auto-approve classifier works with proposal free text so it can fail
closed.  That text must never become a reason payload: operators need the
reason code and a reproducible match location, not a copied thesis or other
unbounded proposal input.  This module owns the narrow JSONB shape shared by
the writer, Telegram card, and read-only MCP projection.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any

from app.services.mechanical_loss_cut.gate import MECHANICAL_REFUSAL_REASONS
from app.services.order_proposals.auto_approve_price_fallback import (
    PRICE_FALLBACK_FAILURE_REASONS,
    PRICE_SOURCES,
)
from app.services.order_proposals.cash_funding_exemption import (
    CASH_FUNDING_REJECT_REASONS,
)
from app.services.order_proposals.parking_allowlist import (
    PARKING_EXPOSURE_UNAVAILABLE_REASONS,
)
from app.services.strategy_sleeves.vocabulary import SleeveGateReason, SleeveState

AUTO_APPROVE_REJECTIONS_KEY = "auto_approve_rejections"
AUTO_APPROVE_CAP_OBSERVATIONS_KEY = "cap_observations"
AUTO_APPROVE_NOT_EVALUATED_KEY = "auto_approve_not_evaluated"


class AutoApproveNotEvaluatedReason(StrEnum):
    """Closed, text-free causes for a manual path that skipped eligibility."""

    MASTER_GATE_DISABLED = "master_gate_disabled"
    PREVIEW_EXCEPTION = "preview_exception"
    PREVIEW_FAILED = "preview_failed"
    PREVIEW_INVALID = "preview_invalid"
    DIRECT_MANUAL_DISPATCH = "direct_manual_dispatch"


_MAX_ATTEMPTS = 8
_MAX_RUNGS_PER_ATTEMPT = 16
_MAX_TAG_MATCHES_PER_RUNG = 12
_MAX_CAP_OBSERVATIONS = 16
# #1053: the Toss preview's ``price_context_message`` is the one bounded
# diagnostic string this projection stores -- whitespace-collapsed and
# truncated, so a runaway broker error body cannot bloat the JSONB row or
# smuggle a payload past this boundary.
_MAX_PRICE_CONTEXT_MESSAGE_LEN = 200
# This is an audit retention vocabulary, intentionally not the classifier's
# approval-blocking set. §156차 removed ``table_disagreement`` from eligibility
# only; retaining it here preserves safe projections of historical rows and
# externally supplied stored audit rows rather than silently dropping evidence.
# The classifier no longer creates fresh ``table_disagreement`` matches.
_ALLOWED_TAGS = frozenset({"policy_deviation", "table_disagreement"})
_ALLOWED_TAG_FIELDS = frozenset(
    {
        "rationale",
        "source_asof",
        "lot_context",
        "thesis",
        "strategy",
        "exit_reason",
        "void_reason",
    }
)
_ALLOWED_MATCH_KINDS = frozenset(
    {"text", "json_key", "json_value", "serialized", "scan_unavailable"}
)
_NUMERIC_INPUT_KEYS = frozenset(
    {
        "notional",
        "per_order_cap",
        "daily_notional_after",
        "daily_cap",
        "current_price",
        "limit_price",
        "quantity",
        "threshold",
        "distance_pct",
        "min_distance_pct",
        "tranche_index",
        "max_tranche_index",
        "mandate_sector_amount",
        "mandate_sector_denominator",
        "mandate_sector_cap_pct",
        "mandate_basket_notional",
        "mandate_basket_daily_cap",
        "mandate_remaining",
        "min_gap_sessions",
        "trigger_pct_from_first",
        "avg_buy_price",
        "breakeven_band_pct",
        "round_trip_cost_bps",
        "distance_from_avg",
        "gross_pnl",
        "round_trip_cost",
        "net_pnl",
        "pending_rung_count",
        # §163차/§173 cumulative parking meter. Without these a
        # `parking_cap_exceeded` row cannot show how close the account was.
        "parking_exposure_before",
        "parking_exposure_after",
        "parking_cap",
        # ROB-1470 sleeve gate evidence: which sleeve, how much it has used and
        # may use, and how far its P&L is from the loss limit.
        "sleeve_id",
        "sleeve_version",
        "sleeve_used",
        "sleeve_order_notional",
        "sleeve_used_after",
        "sleeve_budget_cap",
        "sleeve_net_pnl",
        "sleeve_loss_limit",
        "sleeve_missing_mark_count",
    }
)
_ENUM_INPUT_VALUES = {
    "action": frozenset({"place", "replace", "cancel", "unrecognized"}),
    "order_type": frozenset({"limit", "market", "unrecognized"}),
    "account_mode": frozenset(
        {"kis_live", "kis_mock", "toss_live", "upbit", "db_simulated", "unrecognized"}
    ),
    "market": frozenset(
        {"equity_kr", "equity_us", "crypto", "forex", "index", "unrecognized"}
    ),
    "side": frozenset({"buy", "sell", "unrecognized"}),
    "preview_success": frozenset({"false", "invalid"}),
    # §141차 -- why a cancel/replace target was unusable to the classifier.
    "target_evidence": frozenset(
        {"order_id_missing", "snapshot_missing", "snapshot_mismatch"}
    ),
    # §163차/§173 -- why the cumulative parking meter could not be read. The
    # classifier adds `not_supplied` (no reading passed) and `invalid_exposure`
    # (a reading that is not a finite non-negative amount) to the meter's own
    # closed vocabulary. Toss account sub-reasons distinguish absent or
    # malformed identity, configured-reader mismatch, broker-list absence,
    # and account-read failure.
    "parking_exposure_reason": frozenset(
        PARKING_EXPOSURE_UNAVAILABLE_REASONS | {"not_supplied", "invalid_exposure"}
    ),
    "parking_currency": frozenset({"USD", "KRW"}),
    # §S177 -- the cash-funding boundary's own closed verdict vocabulary.
    "cash_funding_reason": CASH_FUNDING_REJECT_REASONS,
    "cash_funding_cumulative_reason": frozenset({"unmeasured"}),
    # #1067 -- which price the gates ran on, and why the KIS quote fallback
    # could not supply one when the Toss preview came back without a price.
    "price_source": PRICE_SOURCES,
    "price_fallback_reason": PRICE_FALLBACK_FAILURE_REASONS | {"unrecognized"},
    # ROB-1460 -- why a mechanical loss-cut went to the human card.
    "mechanical_refusal": MECHANICAL_REFUSAL_REASONS,
    # ROB-1470 -- the sleeve's state when the gate read it.
    "sleeve_state": frozenset(s.value for s in SleeveState),
}
# Sub-reasons rendered next to the reason code on the manual approval card.
_CARD_DETAIL_REASON_KEYS = (
    "parking_exposure_reason",
    "cash_funding_reason",
    "cash_funding_cumulative_reason",
    "price_fallback_reason",
    "mechanical_refusal",
    "sleeve_state",
)
_BOOLEAN_INPUT_KEYS = frozenset(
    {
        "eligibility_error",
        "exit_intent_present",
        "thesis_present",
        "toss_auto_submission_frozen",
    }
)
_MISSING_INPUT_FIELDS = frozenset({"current_price", "limit_price", "quantity"})
_KNOWN_REASON_CODES = frozenset(
    {
        "account_not_veto_capable",
        # §141차 retired `action_not_place` from the classifier, but this
        # allowlist also decodes rows already durable in `source_asof` from
        # before that change. Dropping it would silently rewrite that history
        # to `invalid_reason_code`, so it stays -- as a read-only legacy code.
        "action_not_place",
        "action_not_supported",
        "approval_required_tag",
        "auto_veto_thesis_missing",
        "breakeven_band",
        "cash_funding_boundary_failed",
        "cash_funding_cumulative_cap_exceeded",
        "daily_cap_exceeded",
        "distance_below_minimum",
        "eligibility_error",
        "exit_intent_present",
        "expected_pnl_not_positive",
        "loss_cut_intent",
        "mandate_not_eligible",
        "mandate_activation_missing",
        "mandate_account_mismatch",
        "mandate_ask_unavailable",
        "mandate_basket_daily_cap",
        "mandate_binding_broken",
        "mandate_binding_mismatch",
        "mandate_drawdown_frozen",
        "mandate_expired",
        "mandate_invalid_fields",
        "mandate_limit_above_ask_band",
        "mandate_per_order_cap",
        "mandate_plan_not_active",
        "mandate_plan_amount_exceeded",
        "mandate_sector_cap",
        "mandate_switch_off",
        "mandate_fence_unavailable",
        "mandate_thesis_not_broken",
        "mandate_terms_missing",
        "mandate_terms_not_current",
        "mandate_tranche_duplicate",
        "mandate_tranche_amount",
        "mandate_tranche_not_activated",
        "mandate_tranche_not_due",
        "mandate_tranche_uncertain",
        "mandate_unreadable",
        "mandate_unsupported",
        "marketable_not_resting",
        "mechanical_loss_cut_refused",
        "multi_rung_requires_approval",
        "order_type_not_limit",
        "parking_cap_exceeded",
        "parking_exposure_unavailable",
        "parking_sell_account_identity_unavailable",
        "parking_sell_price_band_failed",
        "parking_sell_preview_binding_missing",
        "parking_sell_regular_session_required",
        "per_order_cap_exceeded",
        "preview_guard_failed",
        "price_or_quantity_missing",
        "sell_classification_unavailable",
        "side_not_supported",
        "target_evidence_missing",
        "thesis_required_for_veto_card",
        "toss_auto_submission_frozen",
        "toss_us_extended_session_manual_only",
        "unknown_auto_approve_mode",
    }
    # ROB-1470: every sleeve gate demotion names its own reason on the card.
    | {reason.value for reason in SleeveGateReason}
)
_DECIMAL_TEXT_PATTERN = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")
_POLICY_VERSION_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:\.[0-9]{1,4})?")
_POLICY_CONTENT_HASH_PATTERN = re.compile(r"[0-9a-f]{12,64}")
_CAP_OBSERVATION_NUMERIC_KEYS = (
    "daily_cap",
    "daily_notional_before",
    "daily_notional_after",
    "per_order_cap",
    "notional",
)
_SAFE_PATH_SEGMENT = (
    r"(?:\.(?:context|decision|flags|labels|metadata|notes|reason|review|tag|tags)"
    r"|\[(?:0|[1-9][0-9]{0,3})\])"
)
_LOCATION_PATH_PATTERN = re.compile(rf"\$(?:{_SAFE_PATH_SEGMENT}){{0,32}}")


def _safe_reason_code(value: Any) -> str:
    if isinstance(value, str) and value in _KNOWN_REASON_CODES:
        return value
    return "invalid_reason_code"


def _safe_decimal_text(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    return value if _DECIMAL_TEXT_PATTERN.fullmatch(value) else None


def _safe_policy_version(value: Any) -> str | None:
    if not isinstance(value, str) or not _POLICY_VERSION_PATTERN.fullmatch(value):
        return None
    return value


def _safe_policy_content_hash(value: Any) -> str | None:
    if not isinstance(value, str) or not _POLICY_CONTENT_HASH_PATTERN.fullmatch(value):
        return None
    return value


def _safe_evaluated_at(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.isoformat()


def _safe_mode(value: Any) -> str | None:
    if value in {"off", "expanded"}:
        return str(value)
    if value is not None:
        return "unrecognized"
    return None


def _safe_rung_index(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value < 10000 else None


def _safe_enum_input(key: str, value: Any) -> str | None:
    return (
        value if isinstance(value, str) and value in _ENUM_INPUT_VALUES[key] else None
    )


def _safe_missing_inputs(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [field for field in value if field in _MISSING_INPUT_FIELDS]


def _safe_price_context_message(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    # Collapse whitespace, then drop remaining non-printable code points:
    # Postgres jsonb rejects \u0000 outright, and an unfiltered broker error
    # string must not be able to fail the rejection write itself.
    normalized = "".join(ch for ch in " ".join(value.split()) if ch.isprintable())
    if not normalized:
        return None
    if len(normalized) > _MAX_PRICE_CONTEXT_MESSAGE_LEN:
        return normalized[: _MAX_PRICE_CONTEXT_MESSAGE_LEN - 1] + "…"
    return normalized


def _safe_tag_matches(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    matches: list[dict[str, Any]] = []
    for raw in value[:_MAX_TAG_MATCHES_PER_RUNG]:
        if not isinstance(raw, Mapping):
            continue
        token = raw.get("token")
        field = raw.get("field")
        path = raw.get("path")
        kind = raw.get("kind")
        char_start = raw.get("char_start")
        if token not in _ALLOWED_TAGS or field not in _ALLOWED_TAG_FIELDS:
            continue
        if (
            not isinstance(path, str)
            or len(path) > 192
            or not _LOCATION_PATH_PATTERN.fullmatch(path)
        ):
            continue
        if kind not in _ALLOWED_MATCH_KINDS:
            continue
        if isinstance(char_start, bool) or not isinstance(char_start, int):
            continue
        if not 0 <= char_start < 1_000_000:
            continue
        matches.append(
            {
                "token": token,
                "field": field,
                "path": path,
                "kind": kind,
                "char_start": char_start,
            }
        )
    return matches


def _safe_tags(value: Any, matches: list[dict[str, Any]]) -> list[str]:
    tags = {match["token"] for match in matches}
    if isinstance(value, str):
        tags.update(token for token in value.split(",") if token in _ALLOWED_TAGS)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        tags.update(token for token in value if token in _ALLOWED_TAGS)
    return sorted(tags)


def _safe_inputs_from_decision(decision: Mapping[str, Any]) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    policy_version = _safe_policy_version(decision.get("policy_version"))
    if policy_version is not None:
        inputs["policy_version"] = policy_version
    mode = _safe_mode(decision.get("mode"))
    if mode is not None:
        inputs["mode"] = mode
    for key in sorted(_ENUM_INPUT_VALUES):
        value = _safe_enum_input(key, decision.get(key))
        if value is not None:
            inputs[key] = value
    for key in sorted(_BOOLEAN_INPUT_KEYS):
        if decision.get(key) is True or decision.get(key) is False:
            inputs[key] = decision[key]
    missing_inputs = _safe_missing_inputs(decision.get("missing_inputs"))
    if missing_inputs:
        inputs["missing_inputs"] = missing_inputs
    for key in sorted(_NUMERIC_INPUT_KEYS):
        value = _safe_decimal_text(decision.get(key))
        if value is not None:
            inputs[key] = value
    matches = _safe_tag_matches(decision.get("tag_matches"))
    tags = _safe_tags(decision.get("tags"), matches)
    if tags:
        inputs["tags"] = tags
    if matches:
        inputs["tag_matches"] = matches
    message = _safe_price_context_message(decision.get("price_context_message"))
    if message is not None:
        inputs["price_context_message"] = message
    return inputs


def _safe_inputs_from_stored(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    # Stored attempts use the same safe keys as a freshly flattened decision.
    return _safe_inputs_from_decision(value)


def _safe_rung_from_decision(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or value.get("eligible") is not False:
        return None
    rung_index = _safe_rung_index(value.get("rung_index"))
    if rung_index is None:
        return None
    return {
        "rung_index": rung_index,
        "reason_code": _safe_reason_code(value.get("reason")),
        "inputs": _safe_inputs_from_decision(value),
    }


def _safe_rung_from_stored(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    rung_index = _safe_rung_index(value.get("rung_index"))
    if rung_index is None:
        return None
    return {
        "rung_index": rung_index,
        "reason_code": _safe_reason_code(value.get("reason_code")),
        "inputs": _safe_inputs_from_stored(value.get("inputs")),
    }


def build_auto_approve_rejection_attempt(
    *, decisions: Sequence[Mapping[str, Any]], now: datetime
) -> dict[str, Any] | None:
    """Project only rejected decisions into a bounded, text-free audit event."""
    rungs = [
        safe
        for decision in decisions[:_MAX_RUNGS_PER_ATTEMPT]
        if (safe := _safe_rung_from_decision(decision)) is not None
    ]
    if not rungs:
        return None
    attempt: dict[str, Any] = {
        "evaluated_at": now.isoformat(),
        "rungs": rungs,
    }
    policy_version = rungs[0]["inputs"].get("policy_version")
    if policy_version is not None:
        attempt["policy_version"] = policy_version
    return attempt


def _safe_attempt(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    evaluated_at = _safe_evaluated_at(value.get("evaluated_at"))
    raw_rungs = value.get("rungs")
    if evaluated_at is None or not isinstance(raw_rungs, Sequence):
        return None
    rungs = [
        safe
        for raw in raw_rungs[:_MAX_RUNGS_PER_ATTEMPT]
        if (safe := _safe_rung_from_stored(raw)) is not None
    ]
    if not rungs:
        return None
    attempt: dict[str, Any] = {"evaluated_at": evaluated_at, "rungs": rungs}
    policy_version = _safe_policy_version(value.get("policy_version"))
    if policy_version is not None:
        attempt["policy_version"] = policy_version
    return attempt


def project_auto_approve_rejections(source_asof: Any) -> list[dict[str, Any]]:
    """Return the safe public projection; never return arbitrary JSONB keys."""
    if not isinstance(source_asof, Mapping):
        return []
    raw_attempts = source_asof.get(AUTO_APPROVE_REJECTIONS_KEY)
    if not isinstance(raw_attempts, Sequence) or isinstance(raw_attempts, (str, bytes)):
        return []
    return [
        safe
        for raw in raw_attempts[-_MAX_ATTEMPTS:]
        if (safe := _safe_attempt(raw)) is not None
    ]


def append_auto_approve_rejection_attempt(
    source_asof: Any, *, decisions: Sequence[Mapping[str, Any]], now: datetime
) -> dict[str, Any]:
    """Append one safe rejection attempt while preserving unrelated provenance."""
    attempt = build_auto_approve_rejection_attempt(decisions=decisions, now=now)
    source = dict(source_asof) if isinstance(source_asof, Mapping) else {}
    if attempt is None:
        return source
    source[AUTO_APPROVE_REJECTIONS_KEY] = [
        *project_auto_approve_rejections(source),
        attempt,
    ][-_MAX_ATTEMPTS:]
    return source


def project_auto_approve_not_evaluated(source_asof: Any) -> str | None:
    """Return a known non-evaluation cause without exposing arbitrary JSONB."""
    if not isinstance(source_asof, Mapping):
        return None
    # Defensive reader-side precedence for rows created before the writer-side
    # cleanup existed: completed-evaluation evidence must never be rendered as
    # a contradictory "not evaluated" claim.
    if "auto_approved" in source_asof or AUTO_APPROVE_REJECTIONS_KEY in source_asof:
        return None
    value = source_asof.get(AUTO_APPROVE_NOT_EVALUATED_KEY)
    try:
        return AutoApproveNotEvaluatedReason(value).value
    except (TypeError, ValueError):
        return None


def _safe_cap_observation(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    rung_index = _safe_rung_index(value.get("rung_index"))
    policy_version = _safe_policy_version(value.get("policy_version"))
    content_hash = _safe_policy_content_hash(value.get("content_hash"))
    evaluated_at = _safe_evaluated_at(value.get("evaluated_at"))
    numeric_values = {
        key: _safe_decimal_text(value.get(key)) for key in _CAP_OBSERVATION_NUMERIC_KEYS
    }
    if (
        rung_index is None
        or policy_version is None
        or content_hash is None
        or evaluated_at is None
        or any(item is None for item in numeric_values.values())
    ):
        return None
    return {
        "rung_index": rung_index,
        **numeric_values,
        "policy_version": policy_version,
        "content_hash": content_hash,
        "evaluated_at": evaluated_at,
    }


def build_auto_approve_cap_observations(
    *,
    decisions: Sequence[Mapping[str, Any]],
    policy_content_hash: str | None,
    evaluated_at: datetime,
) -> list[dict[str, Any]]:
    """Project complete, bounded cap evidence for eligible rungs only."""
    observations: list[dict[str, Any]] = []
    evaluated_at_text = evaluated_at.isoformat()
    for decision in decisions[:_MAX_CAP_OBSERVATIONS]:
        if decision.get("eligible") is not True:
            continue
        candidate = {
            "rung_index": decision.get("rung_index"),
            **{key: decision.get(key) for key in _CAP_OBSERVATION_NUMERIC_KEYS},
            "policy_version": decision.get("policy_version"),
            "content_hash": policy_content_hash,
            "evaluated_at": evaluated_at_text,
        }
        if (safe := _safe_cap_observation(candidate)) is not None:
            observations.append(safe)
    return observations


def project_auto_approve_cap_observations(source_asof: Any) -> list[dict[str, Any]]:
    """Return only complete, safe cap evidence from an auto-approved proposal."""
    if not isinstance(source_asof, Mapping):
        return []
    auto_approved = source_asof.get("auto_approved")
    if not isinstance(auto_approved, Mapping):
        return []
    raw_observations = auto_approved.get(AUTO_APPROVE_CAP_OBSERVATIONS_KEY)
    if not isinstance(raw_observations, Sequence) or isinstance(
        raw_observations, (str, bytes)
    ):
        return []
    return [
        safe
        for raw in raw_observations[:_MAX_CAP_OBSERVATIONS]
        if (safe := _safe_cap_observation(raw)) is not None
    ]


def build_auto_approve_rejection_card_block(source_asof: Any) -> str | None:
    """Render a bounded safe summary for the existing manual approval card."""
    attempts = project_auto_approve_rejections(source_asof)
    if not attempts:
        return None
    latest = attempts[-1]
    lines = ["*자동 승인 제외*"]
    for rung in latest["rungs"][:3]:
        line = f"- #{rung['rung_index'] + 1}: `{rung['reason_code']}`"
        # Closed-enum sub-reasons only (already filtered by the projection).
        detail = next(
            (
                rung["inputs"][key]
                for key in _CARD_DETAIL_REASON_KEYS
                if key in rung["inputs"]
            ),
            None,
        )
        if detail is not None:
            line += f" / `{detail}`"
        lines.append(line)
        matches = rung["inputs"].get("tag_matches", [])
        for match in matches[:2]:
            location = match["field"] + match["path"][1:]
            lines.append(
                f"  - 태그 `{match['token']}` / 위치 `{location}` "
                f"(문자 {match['char_start']})"
            )
    if len(latest["rungs"]) > 3:
        lines.append("- 추가 제외 사유는 제안 조회에서 확인")
    return "\n".join(lines)


__all__ = [
    "AUTO_APPROVE_CAP_OBSERVATIONS_KEY",
    "AUTO_APPROVE_NOT_EVALUATED_KEY",
    "AUTO_APPROVE_REJECTIONS_KEY",
    "AutoApproveNotEvaluatedReason",
    "append_auto_approve_rejection_attempt",
    "build_auto_approve_cap_observations",
    "build_auto_approve_rejection_attempt",
    "build_auto_approve_rejection_card_block",
    "project_auto_approve_cap_observations",
    "project_auto_approve_not_evaluated",
    "project_auto_approve_rejections",
]
