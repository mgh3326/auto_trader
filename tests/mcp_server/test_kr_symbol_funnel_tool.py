"""MCP surface of the KR symbol funnel (hk 8013): same rows as the CLI."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling import kr_symbol_funnel_registration as reg
from app.services.kr_symbol_funnel import render, service
from scripts import kr_symbol_funnel as cli
from tests.scripts.test_kr_symbol_funnel_cli import sample_rows

pytestmark = pytest.mark.unit


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


@pytest.fixture
def traced(monkeypatch):
    seen: dict = {}

    async def fake_trace(db, symbols, day, *, sessions=None, **kw):
        seen.update(symbols=tuple(symbols), day=day, sessions=sessions, **kw)
        return sample_rows()

    monkeypatch.setattr("app.core.db.AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(service, "trace", fake_trace)
    return seen


@pytest.mark.asyncio
async def test_tool_returns_exactly_the_cli_rows(traced, monkeypatch, capsys) -> None:
    result = await reg.get_kr_symbol_funnel("000660", date="2026-12-02")
    assert result["success"] is True
    assert result["date"] == "2026-12-02"

    async def fake_run(args, url):
        return sample_rows()

    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.setattr(cli, "run", fake_run)
    code = await asyncio.to_thread(
        cli.main, ["--symbols", "000660", "--format", "json"]
    )
    assert code == 0
    from_cli = json.loads(capsys.readouterr().out)
    tool_body = json.loads(
        json.dumps({k: result[k] for k in ("rows", "summary")}, default=str)
    )
    assert (
        tool_body
        == from_cli
        == json.loads(json.dumps(render.payload(sample_rows()), default=str))
    )


@pytest.mark.asyncio
async def test_tool_accepts_lists_and_passes_sessions(traced) -> None:
    await reg.get_kr_symbol_funnel(["005930", "000660"], sessions="regular, nxt_pre")
    assert traced["symbols"] == ("005930", "000660")
    assert traced["sessions"] == ["regular", "nxt_pre"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"symbols": "abc"},
        {"symbols": ""},
        {"symbols": "005930", "date": "12/02"},
        {"symbols": "005930", "sessions": "lunch"},
        {"symbols": 5},
    ],
)
async def test_bad_input_is_a_caller_error(traced, kwargs) -> None:
    with pytest.raises(CallerInputError):
        await reg.get_kr_symbol_funnel(**kwargs)


def test_tool_is_registered_on_default_only_and_read_only() -> None:
    assert reg.KR_SYMBOL_FUNNEL_TOOL_NAMES == {"get_kr_symbol_funnel"}
    source = open(reg.__file__).read()
    for word in ("commit(", "flush(", "place_order", "execute("):
        assert word not in source
