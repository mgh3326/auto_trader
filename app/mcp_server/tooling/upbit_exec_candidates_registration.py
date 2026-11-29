"""Registration for the Upbit watch-vs-executable candidate snapshot (hk 7356).

DEFAULT profile only, behind ``UPBIT_EXEC_CANDIDATES_ENABLED`` (default off).
The tool reads stored bars, stored event state and one public orderbook GET, and
stores the snapshot it returns (append-only) so a later retro can see what the
session saw. It reaches no broker, order, approval or ledger code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.mcp_server.caller_input_errors import CallerInputError

if TYPE_CHECKING:
    from fastmcp import FastMCP

UPBIT_EXEC_CANDIDATES_TOOL_NAMES: set[str] = {"get_upbit_exec_candidates"}


async def get_upbit_exec_candidates(limit: int = 10) -> dict[str, Any]:
    from app.core.db import AsyncSessionLocal
    from app.services.upbit_exec_candidates import contracts, service

    if type(limit) is not int or not 1 <= limit <= contracts.MAX_LIMIT:
        raise CallerInputError(
            f"limit must be an integer from 1 to {contracts.MAX_LIMIT}"
        )
    async with AsyncSessionLocal() as session:
        built = await service.build_snapshot(session, limit=limit)
        snapshot_id: int | None = None
        persist_error: str | None = None
        try:
            snapshot_id = await service.persist(session, built, origin="mcp")
        except Exception as exc:  # noqa: BLE001 - storing must not hide the read
            await session.rollback()
            persist_error = type(exc).__name__
    return {
        "success": True,
        "snapshot_id": snapshot_id,
        "persisted": snapshot_id is not None,
        "persist_error": persist_error,
        **built.as_dict(),
    }


def register_upbit_exec_candidates_tools(mcp: FastMCP) -> None:
    _ = mcp.tool(
        name="get_upbit_exec_candidates",
        description=(
            "Upbit KRW watch-vs-executable candidate snapshot. Ranks KRW markets by "
            "relative strength vs KRW-BTC over 1h and 24h and by 24h traded value "
            "(stored one-minute bars); ranks are sort keys, not order priorities. "
            "For each candidate (union of the top `limit` of each rank, 1-30, "
            "default 10) it reads the public orderbook now (receipt time, best "
            "bid/ask, spread bp, depth within 10/25 bp, exact decimals), the "
            "Upbit market_event state and recent Upbit notices. executable=false "
            "carries closed reasons: spread_wide, depth_thin, stale_book, "
            "book_unavailable, warning, caution, unknown_event_state, "
            "deposit_withdrawal_suspended, delisting_notice. Deposit/withdrawal "
            "suspension is not a trading halt. Token unlocks have no source and "
            "are 'unknown'. Book reasons and event reasons are reported apart. "
            "The snapshot is stored append-only; no order is placed."
        ),
    )(get_upbit_exec_candidates)


__all__ = [
    "UPBIT_EXEC_CANDIDATES_TOOL_NAMES",
    "get_upbit_exec_candidates",
    "register_upbit_exec_candidates_tools",
]
