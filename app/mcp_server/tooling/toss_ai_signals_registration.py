"""Stored Toss AI signal read (hk 7857).

DEFAULT profile only. Reads the append-only capture store populated by
``scripts/load_toss_ai_signals.py`` — no live fetch, no broker, no order path.
Each row is labelled as an external AI reference: source Toss, provider
``createdAt``, our first receipt, direction, category and cited news.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from app.mcp_server.caller_input_errors import CallerInputError

if TYPE_CHECKING:
    from fastmcp import FastMCP

TOSS_AI_SIGNALS_TOOL_NAMES: set[str] = {"get_toss_ai_signals"}

MAX_LIMIT = 100


def _parse_since(raw: str | None) -> dt.datetime | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise CallerInputError("since must be an ISO-8601 timestamp")
    text = raw.strip()
    try:
        if text.endswith(("Z", "z")):
            parsed = dt.datetime.fromisoformat(text[:-1] + "+00:00")
        else:
            parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        raise CallerInputError("since must be an ISO-8601 timestamp") from None
    if parsed.tzinfo is None:
        raise CallerInputError("since must carry a timezone offset")
    return parsed


async def get_toss_ai_signals(
    symbol: str | None = None, since: str | None = None, limit: int = 20
) -> dict[str, Any]:
    from app.core.db import AsyncSessionLocal
    from app.services.toss_ai_signals import reader
    from app.services.toss_ai_signals.parsing import SOURCE, map_product_code

    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise CallerInputError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    normalized: str | None = None
    if symbol is not None:
        if not isinstance(symbol, str) or not symbol.strip():
            raise CallerInputError("symbol must be a non-empty string")
        mapped, _ = map_product_code(symbol.strip())
        normalized = mapped if mapped is not None else symbol.strip().upper()
    cutoff = _parse_since(since)
    async with AsyncSessionLocal() as session:
        rows = await reader.read_signals(
            session, symbol=normalized, since=cutoff, limit=limit
        )
    return {
        "success": True,
        "source": SOURCE,
        "provisional": True,
        "provisional_reason": (
            "external AI summary: a reference input, not a verified fact (hk 7858)"
        ),
        "symbol": normalized,
        "since": since,
        "limit": limit,
        "count": len(rows),
        "rows": rows,
    }


def register_toss_ai_signals_tools(mcp: FastMCP) -> None:
    _ = mcp.tool(
        name="get_toss_ai_signals",
        description=(
            "Stored Toss AI signals (append-only capture store). Each row is an "
            "external AI reference: source Toss, provider createdAt, our first "
            "receipt, signal direction, category and cited news. Provisional "
            "reference input, not a verified fact. Optional symbol filter "
            "(KR 6-digit or US DB dot symbol), optional since (tz-aware ISO "
            "timestamp, filters our first receipt), limit 1-100 default 20. "
            "No live fetch; no order is placed."
        ),
    )(get_toss_ai_signals)


__all__ = [
    "TOSS_AI_SIGNALS_TOOL_NAMES",
    "get_toss_ai_signals",
    "register_toss_ai_signals_tools",
]
