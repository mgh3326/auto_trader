"""Narrow proofs that a Binance request did not reach the matching engine."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

# -2010 alone is ambiguous: it can also say the client order ID is duplicate.
_INSUFFICIENT = "Account has insufficient balance for requested action."
_RULES = {
    ("POST", -1013): "order_filter_rejected",
    ("POST", -1021): "order_timestamp_rejected",
    ("POST", -2010): "order_insufficient_balance",
    ("DELETE", -1013): "cancel_filter_rejected",
    ("DELETE", -1021): "cancel_timestamp_rejected",
}


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_error_field")
        result[key] = value
    return result


def response_proof(method: str, status: int, content: bytes) -> dict[str, Any] | None:
    """Only an exact direct 400 response with documented no-send semantics."""
    if status != 400 or len(content) > 4096:
        return None
    try:
        payload = json.loads(content, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"code", "msg"}
        or type(payload["code"]) is not int
        or not isinstance(payload["msg"], str)
    ):
        return None
    code = payload["code"]
    reason = _RULES.get((method, code))
    if reason is None or (code == -2010 and payload["msg"] != _INSUFFICIENT):
        return None
    return {
        "status": "rejected",
        "proof": "binance_400",
        "http_status": 400,
        "binance_code": code,
        "reason": reason,
    }


def valid_proof(details: Mapping[str, Any], method: str) -> bool:
    code = details.get("binance_code")
    return (
        details.get("status") == "rejected"
        and details.get("proof") == "binance_400"
        and type(details.get("http_status")) is int
        and details["http_status"] == 400
        and type(code) is int
        and _RULES.get((method, code)) == details.get("reason")
        and (method, code) in _RULES
    )
