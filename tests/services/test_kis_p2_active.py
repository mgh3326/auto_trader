"""hk 7436: pilot-active flag — bounded Redis ops, degrade-open behavior."""

from __future__ import annotations

import pytest

from app.services import kis_p2_active

pytestmark = pytest.mark.unit


class _FakeClient:
    def __init__(self, exists: int = 0):
        self.set_calls: list[tuple] = []
        self._exists = exists
        self.closed = False

    async def set(self, key, value, ex=None):
        self.set_calls.append((key, value, ex))

    async def exists(self, key):
        return self._exists

    async def aclose(self):
        self.closed = True


def test_client_bounds_socket_timeouts(monkeypatch) -> None:
    captured = {}

    def fake_from_url(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return _FakeClient()

    monkeypatch.setattr(kis_p2_active.redis, "from_url", fake_from_url)
    kis_p2_active._client()
    assert captured["socket_connect_timeout"] <= 2.0
    assert captured["socket_timeout"] <= 2.0
    assert captured["retry_on_timeout"] is False


@pytest.mark.asyncio
async def test_mark_pilot_active_sets_key_with_ttl(monkeypatch) -> None:
    client = _FakeClient()
    monkeypatch.setattr(kis_p2_active, "_client", lambda: client)

    await kis_p2_active.mark_pilot_active()

    assert client.set_calls == [
        (kis_p2_active.PILOT_ACTIVE_KEY, "1", kis_p2_active.PILOT_ACTIVE_TTL_SECONDS)
    ]
    assert client.closed


@pytest.mark.asyncio
async def test_mark_pilot_active_failure_degrades_open(monkeypatch) -> None:
    def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(kis_p2_active, "_client", boom)
    await kis_p2_active.mark_pilot_active()  # must not raise


@pytest.mark.asyncio
async def test_pilot_active_reflects_flag(monkeypatch) -> None:
    monkeypatch.setattr(kis_p2_active, "_client", lambda: _FakeClient(exists=1))
    assert await kis_p2_active.pilot_active() is True
    monkeypatch.setattr(kis_p2_active, "_client", lambda: _FakeClient(exists=0))
    assert await kis_p2_active.pilot_active() is False


@pytest.mark.asyncio
async def test_pilot_active_failure_returns_false(monkeypatch) -> None:
    def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(kis_p2_active, "_client", boom)
    assert await kis_p2_active.pilot_active() is False


@pytest.mark.asyncio
async def test_mark_pilot_active_respects_total_op_budget(monkeypatch) -> None:
    import asyncio
    import time

    class _SlowClient(_FakeClient):
        async def set(self, key, value, ex=None):
            await asyncio.sleep(5)

        async def aclose(self):
            pass

    monkeypatch.setattr(kis_p2_active, "_client", lambda: _SlowClient())
    monkeypatch.setattr(kis_p2_active, "OP_BUDGET_SECONDS", 0.05)

    started = time.monotonic()
    await kis_p2_active.mark_pilot_active()  # times out, must not raise
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_pilot_active_respects_total_op_budget(monkeypatch) -> None:
    import asyncio
    import time

    class _SlowClient(_FakeClient):
        async def exists(self, key):
            await asyncio.sleep(5)

        async def aclose(self):
            pass

    monkeypatch.setattr(kis_p2_active, "_client", lambda: _SlowClient())
    monkeypatch.setattr(kis_p2_active, "OP_BUDGET_SECONDS", 0.05)

    started = time.monotonic()
    assert await kis_p2_active.pilot_active() is False
    assert time.monotonic() - started < 1.0
