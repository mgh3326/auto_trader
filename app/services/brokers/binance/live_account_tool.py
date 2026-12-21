"""Read-only Binance account tool for the DEFAULT profile."""

from typing import Any

from mcp.types import ToolAnnotations

from app.services.brokers.binance.live_account import read_configured_account


async def binance_live_get_account() -> dict[str, Any]:
    return await read_configured_account()


def register(mcp: Any) -> None:
    mcp.tool(
        name="binance_live_get_account",
        description="Binance 실계좌의 Spot 잔고, USD-M 포지션과 P4 귀속, 미체결 주문을 읽습니다.",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )(binance_live_get_account)
