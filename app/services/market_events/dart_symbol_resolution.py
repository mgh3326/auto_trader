"""Pure DART company-name to listed-symbol resolution shared by all readers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.symbol import KR_SHORT_CODE

RESOLUTION_REASONS = (
    "no_registry_match",
    "unlisted",
    "ambiguous_corp_name",
    "registry_unavailable",
)


def normalize_dart_corp_name(value: Any) -> str:
    """Collapse whitespace for exact DART registry company-name matching."""
    if value is None:
        return ""
    text = str(value)
    if text in {"nan", "<NA>", "NaT"}:
        return ""
    return " ".join(text.split())


def listed_stock_code(value: Any) -> str | None:
    """Return a valid KRX short code, including listed alphanumeric codes."""
    code = normalize_dart_corp_name(value)
    return code if KR_SHORT_CODE.fullmatch(code) else None


def resolve_dart_symbol_by_name(
    corp_name: Any,
    corp_registry: Mapping[str, list[dict[str, str]]] | None,
) -> tuple[str | None, str | None]:
    """Resolve an exact normalized company name using the hk 4591 rules.

    Returns ``(symbol, reason)``. A successful match has no reason; every
    unresolved result uses one of ``RESOLUTION_REASONS``.
    """
    normalized_name = normalize_dart_corp_name(corp_name)
    if not normalized_name:
        return None, "no_registry_match"
    if corp_registry is None:
        return None, "registry_unavailable"

    entries = corp_registry.get(normalized_name, [])
    if not entries:
        return None, "no_registry_match"

    listed: dict[str, str] = {}
    for index, entry in enumerate(entries):
        code = listed_stock_code(entry.get("stock_code"))
        if code:
            identity = entry.get("corp_code", "") or f"row:{index}"
            listed[identity] = code
    if not listed:
        return None, "unlisted"
    if len(listed) > 1:
        return None, "ambiguous_corp_name"
    return next(iter(listed.values())), None
