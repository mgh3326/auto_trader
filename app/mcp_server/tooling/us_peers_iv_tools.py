"""Read-only MCP tools for US same-industry peers and option IV (hk 7203)."""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.core.tool_deadline import remaining_tool_budget_s
from app.services.us_peers_iv import (
    PROVIDER_TIMEOUT_S,
    SOURCE,
    UsPeersIvError,
    fetch_us_option_iv,
    fetch_us_peers,
)

# Keep room inside the MCP tool deadline for the response itself.
_DEADLINE_RESERVE_S = 5.0
_MIN_BUDGET_S = 1.0


def _provider_budget() -> float:
    remaining = remaining_tool_budget_s()
    if remaining is None:
        return PROVIDER_TIMEOUT_S
    return max(_MIN_BUDGET_S, min(PROVIDER_TIMEOUT_S, remaining - _DEADLINE_RESERVE_S))


def _failure(exc: UsPeersIvError) -> dict[str, Any]:
    return {
        "success": False,
        "error_code": exc.error_code,
        "error_class": exc.error_class,
        "source": SOURCE,
        "fetched_at": dt.datetime.now(dt.UTC).isoformat(),
    }


async def get_us_peers(symbol: str, limit: int = 10) -> dict[str, Any]:
    """Same-industry peers of a US stock or ETF, by market cap (not a supply-chain link)."""
    try:
        return await fetch_us_peers(symbol, limit, timeout_s=_provider_budget())
    except UsPeersIvError as exc:
        return _failure(exc)


async def get_us_option_iv(symbol: str) -> dict[str, Any]:
    """IV term structure and the nearest listed expiry's smile for a US underlying."""
    try:
        return await fetch_us_option_iv(symbol, timeout_s=_provider_budget())
    except UsPeersIvError as exc:
        return _failure(exc)


__all__ = ["get_us_option_iv", "get_us_peers"]
