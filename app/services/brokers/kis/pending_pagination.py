"""Completion evidence for strict KIS pending-order listings."""

from collections.abc import Mapping
from typing import Any


def pending_page(
    response: Mapping[str, Any],
    headers: Mapping[str, str],
    cursor_width: str,
    seen: set[tuple[str, str]],
    *,
    page_limit_reached: bool,
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    rows = response.get("output")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("KIS pending orders returned malformed rows")
    continuation = (headers.get("tr_cont") or "").strip().upper()
    if continuation in {"D", "E"}:
        return rows, None
    if continuation not in {"F", "M"} or not rows or page_limit_reached:
        raise RuntimeError("KIS pending order pagination incomplete")
    fk_key, nk_key = f"ctx_area_fk{cursor_width}", f"ctx_area_nk{cursor_width}"
    fk = response.get(fk_key, response.get(fk_key.upper()))
    nk = response.get(nk_key, response.get(nk_key.upper()))
    if (
        not isinstance(fk, str)
        or not fk.strip()
        or not isinstance(nk, str)
        or not nk.strip()
    ):
        raise RuntimeError("KIS pending orders have an invalid continuation cursor")
    cursor = fk.strip(), nk.strip()
    if cursor in seen:
        raise RuntimeError("KIS pending orders repeated a continuation cursor")
    seen.add(cursor)
    return rows, cursor
