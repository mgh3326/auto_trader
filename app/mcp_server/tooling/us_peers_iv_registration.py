"""Registration for the read-only US peers and option IV MCP tools (hk 7203).

Registered on the DEFAULT profile only (see registry.py). Both tools are
anonymous TradingView reads: no database write, no broker or order import.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.mcp_server.tooling.us_peers_iv_tools import get_us_option_iv, get_us_peers

if TYPE_CHECKING:
    from fastmcp import FastMCP

US_PEERS_IV_TOOL_NAMES: set[str] = {"get_us_peers", "get_us_option_iv"}


def register_us_peers_iv_tools(mcp: FastMCP) -> None:
    _ = mcp.tool(
        name="get_us_peers",
        description=(
            "Largest same-industry companies of a US stock or ETF, by market cap. "
            "This is 'same industry by size' from TradingView, not a supply-chain "
            "or ownership link. Args: symbol (US ticker, e.g. 'AAPL' or 'BRK.B'), "
            "limit (1-50, default 10). Returns peers with DB-form symbol, name, "
            "market_cap (exact decimal text), industry and sector, plus source, "
            "fetched_at and basis. Failures return success=false with error_code "
            "in {provider_unavailable, no_data, unsupported_symbol} and error_class. "
            "Read-only; no account is used."
        ),
    )(get_us_peers)
    _ = mcp.tool(
        name="get_us_option_iv",
        description=(
            "Implied volatility of a US underlying's listed options: the IV term "
            "structure (listed expirations and standard tenors) and the smile of "
            "the nearest listed expiration on or after today (New York). IV values "
            "are exact decimal fractions (0.27 = 27%). The options scanner returns "
            "no last price, volume or open interest. Args: symbol (US ticker). "
            "Failures return success=false with error_code in {provider_unavailable, "
            "no_data, unsupported_symbol} and error_class. Read-only; no account is used."
        ),
    )(get_us_option_iv)


__all__ = [
    "US_PEERS_IV_TOOL_NAMES",
    "register_us_peers_iv_tools",
]
