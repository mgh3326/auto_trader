"""P7 CLI is scheduleless and refuses absent write confirmation before DB."""

import argparse
import asyncio
import sys
from contextlib import asynccontextmanager

import pytest

from app.services.brokers.binance.spot_live_pilot.operations import OperationRefused
from scripts import binance_spot_live_pilot as cli

pytestmark = pytest.mark.asyncio


async def test_reconcile_confirmation_is_checked_before_client_or_journal(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")

    def forbidden():
        raise AssertionError("created a client before confirmation")

    monkeypatch.setattr(cli, "_client", forbidden)
    args = argparse.Namespace(
        mode="reconcile", client_order_id="p7-x", request_id="one", confirm="other"
    )
    with pytest.raises(OperationRefused, match="order_gate_closed"):
        await cli.run(args)


async def test_disabled_status_needs_no_credentials_or_database(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "false")
    assert await cli.run(argparse.Namespace(mode="status")) == {
        "ready": False,
        "reason": "pilot_gate_closed",
    }


async def test_kill_rejects_blank_reason_before_opening_database(monkeypatch):
    def forbidden():
        raise AssertionError("opened database")

    monkeypatch.setattr(cli, "_database_url", forbidden)
    with pytest.raises(OperationRefused, match="kill_reason_invalid"):
        await cli.run(argparse.Namespace(mode="kill", reason="   "))


async def test_kill_does_not_report_success_without_a_committed_event(monkeypatch):
    class Journal:
        async def kill(self, _key, _reason):
            return False

    @asynccontextmanager
    async def fake_journal(_url, _fingerprint, *, lease):
        assert lease is False
        yield Journal()

    monkeypatch.setattr(cli, "_database_url", lambda: "unused")
    monkeypatch.setattr(cli, "_fingerprint", lambda: "a" * 64)
    monkeypatch.setattr(cli, "open_journal", fake_journal)
    with pytest.raises(OperationRefused, match="kill_not_recorded"):
        await cli.run(argparse.Namespace(mode="kill", reason="stop"))


async def test_kill_reports_pending_until_inflight_dispatch_quiesces(monkeypatch):
    class Journal:
        async def kill(self, _key, _reason):
            return "kill_pending"

    @asynccontextmanager
    async def fake_journal(_url, _fingerprint, *, lease):
        assert lease is False
        yield Journal()

    monkeypatch.setattr(cli, "_database_url", lambda: "unused")
    monkeypatch.setattr(cli, "_fingerprint", lambda: "a" * 64)
    monkeypatch.setattr(cli, "open_journal", fake_journal)
    assert await cli.run(argparse.Namespace(mode="kill", reason="stop")) == {
        "status": "kill_pending"
    }


async def test_pending_kill_cli_exits_nonzero(monkeypatch, capsys):
    async def pending(_args):
        return {"status": "kill_pending"}

    monkeypatch.setattr(cli, "run", pending)
    monkeypatch.setattr(
        sys, "argv", ["binance_spot_live_pilot", "kill", "--reason", "stop"]
    )
    assert await asyncio.to_thread(cli.main) == 2
    assert '"kill_pending"' in capsys.readouterr().out
