"""Isolate the single-process gateway shutdown state between tests."""

import pytest


@pytest.fixture(autouse=True)
def reset_gateway_stopping_state(monkeypatch):
    from app.services.brokers.kis import live_tasks

    monkeypatch.setattr(live_tasks, "_STOPPING", False, raising=False)
