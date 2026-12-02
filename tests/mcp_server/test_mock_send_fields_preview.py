"""hk 7514 — mock order previews name what a send still needs; sends are unchanged.

Both tools are driven through their registered MCP function with the broker
seams replaced by recording fakes, so no broker, database or network is used.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests._mcp_tooling_support import DummyMCP

pytestmark = pytest.mark.unit

NEEDS_STRATEGY_AND_CONFIRM = [
    {"field": "strategy", "reason": "attribution_required"},
    {"field": "confirm", "reason": "confirm_required"},
]


def _kiwoom_tool(monkeypatch: pytest.MonkeyPatch):
    from app.mcp_server.tooling import orders_kiwoom_variants as mod

    calls: list[dict[str, Any]] = []

    async def fake_impl(**kwargs):
        calls.append(kwargs)
        return {"success": True, "source": "kiwoom"}

    monkeypatch.setattr(mod, "_kiwoom_mock_place_order_impl", fake_impl)
    monkeypatch.setattr(mod, "_mock_config_error", lambda: None)
    mcp = DummyMCP()
    mod.register(mcp)
    return mcp.tools["kiwoom_mock_place_order"], calls


def _kis_tool(monkeypatch: pytest.MonkeyPatch):
    from app.mcp_server.tooling import orders_kis_variants as mod

    calls: list[dict[str, Any]] = []

    async def fake_variant(**kwargs):
        calls.append(kwargs)
        return {"success": True, "source": "kis"}

    monkeypatch.setattr(mod, "_place_order_variant", fake_variant)
    mcp = DummyMCP()
    mod.register_kis_mock_order_tools(mcp)
    return mcp.tools["kis_mock_place_order"], calls


_ORDER = {"symbol": "005930", "side": "buy", "quantity": 1, "price": 70000}


# --- Kiwoom -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_kiwoom_preview_without_strategy_lists_strategy_and_confirm(
    monkeypatch,
):
    tool, calls = _kiwoom_tool(monkeypatch)

    response = await tool(**_ORDER)

    assert response["missing_send_fields"] == NEEDS_STRATEGY_AND_CONFIRM
    assert calls and calls[0]["dry_run"] is True


@pytest.mark.asyncio
async def test_kiwoom_complete_preview_lists_none(monkeypatch):
    tool, _ = _kiwoom_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="unit-test", confirm=True)

    assert response["missing_send_fields"] == []


@pytest.mark.asyncio
async def test_kiwoom_send_without_confirm_is_refused_and_unannotated(monkeypatch):
    tool, calls = _kiwoom_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="unit-test", dry_run=False)

    assert response["success"] is False
    assert response["error"] == (
        "kiwoom_mock_place_order requires confirm=True when dry_run=False."
    )
    assert "missing_send_fields" not in response
    assert calls == []


@pytest.mark.asyncio
async def test_kiwoom_confirmed_send_is_passed_through_unannotated(monkeypatch):
    tool, calls = _kiwoom_tool(monkeypatch)

    response = await tool(
        **_ORDER, strategy="unit-test", dry_run=False, confirm=True, rung=2
    )

    assert response == {"success": True, "source": "kiwoom"}
    assert calls[0]["dry_run"] is False
    assert calls[0]["strategy"] == "unit-test"
    assert calls[0]["rung"] == 2


# --- KIS mock ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_kis_preview_without_strategy_or_confirm_lists_both(monkeypatch):
    tool, calls = _kis_tool(monkeypatch)

    response = await tool(symbol="005930", side="buy", quantity=1, price=70000)

    assert response["missing_send_fields"] == NEEDS_STRATEGY_AND_CONFIRM
    assert calls[0]["dry_run"] is True


@pytest.mark.asyncio
async def test_kis_preview_without_confirm_lists_confirm(monkeypatch):
    tool, _ = _kis_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="unit-test")

    assert response["missing_send_fields"] == [
        {"field": "confirm", "reason": "confirm_required"},
    ]


@pytest.mark.asyncio
async def test_kis_placeholder_strategy_preview_reports_placeholder(monkeypatch):
    tool, _ = _kis_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="none", confirm=True)

    assert response["missing_send_fields"] == [
        {"field": "strategy", "reason": "placeholder_strategy"},
    ]


@pytest.mark.asyncio
async def test_kis_complete_preview_lists_none(monkeypatch):
    tool, _ = _kis_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="unit-test", confirm=True)

    assert response["missing_send_fields"] == []


@pytest.mark.asyncio
async def test_kis_send_without_confirm_is_refused_and_never_reaches_variant(
    monkeypatch,
):
    tool, calls = _kis_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="unit-test", dry_run=False)

    assert response == {
        "success": False,
        "error_code": "confirm_required",
        "error": "KIS mock mutation requires dry_run=False and confirm=True",
        "account_mode": "kis_mock",
    }
    assert calls == []


@pytest.mark.asyncio
async def test_kis_confirmed_send_is_passed_through_unannotated(monkeypatch):
    tool, calls = _kis_tool(monkeypatch)

    response = await tool(**_ORDER, strategy="unit-test", dry_run=False, confirm=True)

    assert response == {"success": True, "source": "kis"}
    assert calls[0]["dry_run"] is False
