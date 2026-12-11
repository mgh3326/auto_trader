"""hk 8701 — binance_demo_* order tools: gate, surface and confirm defaults."""

from __future__ import annotations

import inspect
from typing import Any, cast

import pytest

from app.core.config import Settings, settings
from app.mcp_server.profiles import McpProfile
from app.mcp_server.tooling import register_all_tools
from app.mcp_server.tooling.binance_demo_orders import (
    BINANCE_DEMO_ORDER_TOOL_NAMES,
    binance_demo_cancel_order,
    binance_demo_reconcile_orders,
    binance_demo_submit_order,
    register_binance_demo_order_tools,
    reset_binance_demo_order_service_factory,
    set_binance_demo_order_service_factory,
)
from tests._mcp_tooling_support import DummyMCP

pytestmark = pytest.mark.unit

EXPECTED = {
    "binance_demo_preview_order",
    "binance_demo_submit_order",
    "binance_demo_cancel_order",
    "binance_demo_get_order",
    "binance_demo_list_orders",
    "binance_demo_get_balances",
    "binance_demo_reconcile_orders",
}


def _registered(monkeypatch: pytest.MonkeyPatch, profile: McpProfile, *, gate: Any):
    monkeypatch.setattr(settings, "BINANCE_SPOT_DEMO_ENABLED", gate)
    mcp = DummyMCP()
    register_all_tools(cast(Any, mcp), profile=profile)
    return set(mcp.tools)


def test_tool_set_is_exactly_the_seven_brief_tools() -> None:
    assert BINANCE_DEMO_ORDER_TOOL_NAMES == EXPECTED


def test_tools_absent_when_gate_off_present_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not EXPECTED & _registered(monkeypatch, McpProfile.DEFAULT, gate=False)
    assert EXPECTED <= _registered(monkeypatch, McpProfile.DEFAULT, gate=True)


@pytest.mark.parametrize(
    "profile", [p for p in McpProfile if p is not McpProfile.DEFAULT]
)
def test_tools_never_register_outside_default_profile(
    monkeypatch: pytest.MonkeyPatch, profile: McpProfile
) -> None:
    assert not EXPECTED & _registered(monkeypatch, profile, gate=True)


def test_gate_is_default_off_and_exactly_true() -> None:
    assert Settings.model_fields["BINANCE_SPOT_DEMO_ENABLED"].default is False
    for value in ("1", "yes", "on", "TRUE", "True", "", "false"):
        assert (
            Settings(BINANCE_SPOT_DEMO_ENABLED=value).BINANCE_SPOT_DEMO_ENABLED is False
        )  # type: ignore[arg-type]
    assert Settings(BINANCE_SPOT_DEMO_ENABLED="true").BINANCE_SPOT_DEMO_ENABLED is True  # type: ignore[arg-type]


def test_no_tool_takes_a_url_or_host_argument() -> None:
    mcp = DummyMCP()
    register_binance_demo_order_tools(cast(Any, mcp))
    assert set(mcp.tools) == EXPECTED
    for name, fn in mcp.tools.items():
        params = set(inspect.signature(fn).parameters)
        assert not {p for p in params if "url" in p or "host" in p or "base" in p}, name


def test_mutation_defaults_are_dry_run_and_unconfirmed() -> None:
    submit = inspect.signature(binance_demo_submit_order).parameters
    assert submit["dry_run"].default is True
    assert submit["confirm"].default is False
    assert submit["approval_hash"].default is None
    assert (
        inspect.signature(binance_demo_cancel_order).parameters["confirm"].default
        is False
    )
    rec = inspect.signature(binance_demo_reconcile_orders).parameters
    assert rec["dry_run"].default is True and rec["confirm"].default is False


@pytest.mark.asyncio
async def test_tool_wrappers_pass_through_to_the_service() -> None:
    seen: dict[str, Any] = {}

    class _Svc:
        async def submit(self, **kw: Any) -> dict[str, Any]:
            seen.update(kw)
            return {"ok": True}

    set_binance_demo_order_service_factory(lambda: _Svc())
    try:
        out = await binance_demo_submit_order(
            symbol="BTCUSDT", side="BUY", type="LIMIT", qty=1, price=2
        )
    finally:
        reset_binance_demo_order_service_factory()
    assert out == {"ok": True}
    assert seen["order_type"] == "LIMIT"
    assert seen["dry_run"] is True and seen["confirm"] is False
