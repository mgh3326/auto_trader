"""MCP surface for the Upbit candidate snapshot (hk 7356)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling import upbit_exec_candidates_registration as reg
from app.services.upbit_exec_candidates import service

pytestmark = pytest.mark.unit

_NOW = datetime(2030, 3, 4, 9, 8, 30, tzinfo=UTC)


class _Session:
    def __init__(self) -> None:
        self.rolled_back = False

    async def rollback(self) -> None:
        self.rolled_back = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


def _built() -> service.BuiltSnapshot:
    return service.BuiltSnapshot(
        observed_at=_NOW,
        anchor_at=service.anchor_for(_NOW),
        rows=[],
        universe_size=0,
        benchmark_known=False,
        notice_feed={"state": "empty", "newest_received_at": None},
        warnings=["benchmark_unknown"],
    )


@pytest.fixture
def fake_session(monkeypatch):
    holder = _Session()
    monkeypatch.setattr("app.core.db.AsyncSessionLocal", lambda: holder)

    async def build(session, *, limit):
        assert limit == 5
        return _built()

    monkeypatch.setattr(service, "build_snapshot", build)
    return holder


@pytest.mark.asyncio
async def test_returns_and_stores_the_snapshot(monkeypatch, fake_session) -> None:
    async def persist(session, built, *, origin):
        assert origin == "mcp"
        return 42

    monkeypatch.setattr(service, "persist", persist)
    result = await reg.get_upbit_exec_candidates(limit=5)
    assert result["success"] is True
    assert result["snapshot_id"] == 42
    assert result["persisted"] is True
    assert result["candidates"] == []
    assert result["params"]["rules_version"] == "hk7356-v1"


@pytest.mark.asyncio
async def test_a_failed_store_does_not_hide_the_read(monkeypatch, fake_session) -> None:
    async def persist(session, built, *, origin):
        raise RuntimeError("db down")

    monkeypatch.setattr(service, "persist", persist)
    result = await reg.get_upbit_exec_candidates(limit=5)
    assert result["success"] is True
    assert result["persisted"] is False
    assert result["persist_error"] == "RuntimeError"
    assert fake_session.rolled_back is True


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 31, True, "3"])
async def test_limit_is_caller_input(limit) -> None:
    with pytest.raises(CallerInputError):
        await reg.get_upbit_exec_candidates(limit=limit)


def test_registers_one_tool_by_name() -> None:
    from tests._mcp_tooling_support import DummyMCP

    mcp = DummyMCP()
    reg.register_upbit_exec_candidates_tools(mcp)
    assert set(mcp.tools) == reg.UPBIT_EXEC_CANDIDATES_TOOL_NAMES


def test_registered_only_on_default_and_only_when_enabled(monkeypatch) -> None:
    from tests.mcp_server._registration_recorder import collect_profile_tools

    on = collect_profile_tools(monkeypatch, gates_enabled=True)
    assert [p for p, tools in on.items() if "get_upbit_exec_candidates" in tools] == [
        "default"
    ]
    off = collect_profile_tools(monkeypatch, gates_enabled=False)
    assert not any("get_upbit_exec_candidates" in tools for tools in off.values())
