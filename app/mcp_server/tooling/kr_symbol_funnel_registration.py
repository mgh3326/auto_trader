"""Read-only KR symbol funnel trace (hk 8013).

DEFAULT profile only. SELECT-only over stored data in one READ ONLY snapshot:
no broker, no order, no live fetch, no write. The rows are produced by the same
``service.trace`` the ``scripts.kr_symbol_funnel`` CLI uses.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from app.core.timezone import today_kst
from app.mcp_server.caller_input_errors import CallerInputError

if TYPE_CHECKING:
    from fastmcp import FastMCP

KR_SYMBOL_FUNNEL_TOOL_NAMES: set[str] = {"get_kr_symbol_funnel"}


def _symbols(raw: str | Sequence[str]) -> list[str]:
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, Sequence) and all(isinstance(item, str) for item in raw):
        return list(raw)
    raise CallerInputError("symbols must be a comma-separated string or a list")


async def get_kr_symbol_funnel(
    symbols: str | list[str],
    date: str | None = None,
    sessions: str | list[str] | None = None,
) -> dict[str, Any]:
    from app.core.config import settings
    from app.core.db import AsyncSessionLocal
    from app.services.kr_symbol_funnel import render, service

    try:
        day = dt.date.fromisoformat(date) if date else today_kst()
    except ValueError:
        raise CallerInputError("date must be YYYY-MM-DD") from None
    try:
        names = _symbols(sessions) if sessions else None
        wanted = service.normalize_symbols(_symbols(symbols))
        service.select_sessions(names)
    except service.FunnelInputError as exc:
        raise CallerInputError(str(exc)) from None
    fixed = tuple(
        s.strip().upper()
        for s in settings.SESSION_MINUTES_FIXED_SYMBOLS_KR.split(",")
        if s.strip()
    )
    async with AsyncSessionLocal() as db:
        rows = await service.trace(db, wanted, day, sessions=names, fixed_list=fixed)
    return {"success": True, "date": day.isoformat(), **render.payload(rows)}


def register_kr_symbol_funnel_tools(mcp: FastMCP) -> None:
    _ = mcp.tool(
        name="get_kr_symbol_funnel",
        description=(
            "Why was a KR symbol not bought? Traces up to 30 KR symbols on one "
            "KST date (default today) through the sessions nxt_pre, regular and "
            "nxt_after, from stored data only. Stages in order: nxt_eligibility, "
            "collection_target, first_minute, candidate_scoring, level_plan, "
            "trigger_order, then a verdict row. Each stage is passed, blocked "
            "with one closed reason (not_targeted | delayed | condition_not_met "
            "| policy_hold | order_unfilled), unknown (missing_source names what "
            "would answer it) or not_reached. A level touch is not a fill. "
            "Read-only; no live fetch and no order. Same rows as "
            "scripts.kr_symbol_funnel."
        ),
    )(get_kr_symbol_funnel)


__all__ = [
    "KR_SYMBOL_FUNNEL_TOOL_NAMES",
    "get_kr_symbol_funnel",
    "register_kr_symbol_funnel_tools",
]
