"""MCP surface for stored Toss AI signals (hk 7857)."""

from __future__ import annotations

import pytest

from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling import toss_ai_signals_registration as reg

pytestmark = pytest.mark.unit


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None


@pytest.fixture
def fake_reader(monkeypatch):
    async def fake_read_signals(session, *, symbol=None, since=None, limit=20):
        assert symbol == "005930"
        assert limit == 5
        return [
            {
                "trace_id": "trace-1",
                "symbol": "005930",
                "signal_direction": "BUY",
                "direction_sign": 1,
            }
        ]

    from app.services.toss_ai_signals import reader

    monkeypatch.setattr("app.core.db.AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(reader, "read_signals", fake_read_signals)


@pytest.mark.asyncio
async def test_returns_stored_rows_with_provisional_label(fake_reader) -> None:
    result = await reg.get_toss_ai_signals(symbol="005930", limit=5)
    assert result["success"] is True
    assert result["source"] == "toss_ai_capture"
    assert result["provisional"] is True
    assert result["count"] == 1
    assert result["rows"][0]["direction_sign"] == 1


@pytest.mark.asyncio
async def test_rejects_bad_limit_and_since(fake_reader) -> None:
    with pytest.raises(CallerInputError):
        await reg.get_toss_ai_signals(limit=0)
    with pytest.raises(CallerInputError):
        await reg.get_toss_ai_signals(since="yesterday")
    with pytest.raises(CallerInputError):
        await reg.get_toss_ai_signals(since="2030-03-04T09:00:00")
