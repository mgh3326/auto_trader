"""MCP tools for US peers and option IV (hk 7203): registration, envelopes, boundary."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.mcp_server.profiles import McpProfile
from app.mcp_server.tooling import us_peers_iv_tools
from app.mcp_server.tooling.us_peers_iv_registration import US_PEERS_IV_TOOL_NAMES
from app.services.domain_errors import CallerInputError
from app.services.us_peers_iv import PROVIDER_TIMEOUT_S, UsPeersIvError
from tests.mcp_server._registration_recorder import collect_profile_tools

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
NEW_MODULES = (
    REPO_ROOT / "app" / "services" / "us_peers_iv.py",
    REPO_ROOT / "app" / "mcp_server" / "tooling" / "us_peers_iv_tools.py",
    REPO_ROOT / "app" / "mcp_server" / "tooling" / "us_peers_iv_registration.py",
)
FORBIDDEN_PREFIXES = (
    "app.core.db",
    "app.models",
    "app.services.brokers",
    "app.services.order_proposals",
    "app.services.execution_ledger",
    "app.services.kis",
    "app.services.toss",
    "app.services.upbit",
    "app.services.kiwoom",
    "app.services.binance",
    "app.services.alpaca",
    "app.tasks",
    "app.jobs",
    "app.monitoring.trade_notifier",
    "sqlalchemy",
    "asyncpg",
)


def _imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_new_modules_import_no_database_broker_order_or_scheduler() -> None:
    for path in NEW_MODULES:
        assert path.is_file(), path
        for module in _imported_modules(path):
            assert not any(
                module == prefix or module.startswith(f"{prefix}.")
                for prefix in FORBIDDEN_PREFIXES
            ), f"{path.name} imports forbidden module {module}"


def test_tools_are_registered_on_the_default_profile_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual = collect_profile_tools(monkeypatch, gates_enabled=True)
    assert US_PEERS_IV_TOOL_NAMES <= set(actual[McpProfile.DEFAULT.value])
    for profile, names in actual.items():
        if profile == McpProfile.DEFAULT.value:
            continue
        assert not US_PEERS_IV_TOOL_NAMES & set(names), profile


def test_tool_failure_is_a_closed_envelope_not_an_empty_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise UsPeersIvError("provider_unavailable", "ConnectionError")

    monkeypatch.setattr(us_peers_iv_tools, "fetch_us_peers", _fail)
    monkeypatch.setattr(us_peers_iv_tools, "fetch_us_option_iv", _fail)

    peers = asyncio.run(us_peers_iv_tools.get_us_peers("AAPL"))
    iv = asyncio.run(us_peers_iv_tools.get_us_option_iv("AAPL"))
    for result in (peers, iv):
        assert result["success"] is False
        assert result["error_code"] == "provider_unavailable"
        assert result["error_class"] == "ConnectionError"
        assert result["source"] == "tradingview_tvscreener"
        assert "peers" not in result
        assert "term_structure" not in result


def test_tool_passes_limit_and_symbol_through_to_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _ok(symbol: Any, limit: int = 10, *, timeout_s: float) -> dict[str, Any]:
        seen.update(symbol=symbol, limit=limit, timeout_s=timeout_s)
        return {"success": True, "peers": []}

    monkeypatch.setattr(us_peers_iv_tools, "fetch_us_peers", _ok)
    result = asyncio.run(us_peers_iv_tools.get_us_peers("msft", 3))
    assert result == {"success": True, "peers": []}
    assert seen == {"symbol": "msft", "limit": 3, "timeout_s": PROVIDER_TIMEOUT_S}


def test_caller_input_errors_are_not_converted_into_provider_envelopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(CallerInputError):
        asyncio.run(us_peers_iv_tools.get_us_peers("AAPL", 0))


def test_provider_budget_stays_inside_the_tool_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _budget() -> float:
        return us_peers_iv_tools._provider_budget()

    monkeypatch.setattr(us_peers_iv_tools, "remaining_tool_budget_s", lambda: None)
    assert asyncio.run(_budget()) == PROVIDER_TIMEOUT_S

    monkeypatch.setattr(us_peers_iv_tools, "remaining_tool_budget_s", lambda: 12.0)
    assert asyncio.run(_budget()) == 7.0

    monkeypatch.setattr(us_peers_iv_tools, "remaining_tool_budget_s", lambda: 1.0)
    assert asyncio.run(_budget()) == 1.0
