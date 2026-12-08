"""hk 8546 — the draft generator CLI: gate, dry run by default, exit codes."""

from __future__ import annotations

import json

import pytest

from app.core import db as db_module
from app.core.config import Settings, settings
from scripts import generate_order_drafts as cli

pytestmark = pytest.mark.unit


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list:
    recorded: list = []
    failures: dict[str, str] = {}

    async def generate(session_factory, markets, *, commit):
        recorded.append((session_factory, tuple(markets), commit, failures))
        return {"mode": "commit" if commit else "dry_run", "failures": failures}

    monkeypatch.setattr(cli.order_draft_generator, "generate", generate)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", "session-factory")
    return recorded


@pytest.mark.asyncio
async def test_a_closed_gate_refuses_before_any_database_use(
    calls: list, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", False)

    code = await cli._main(cli.parse_args(["--commit"]))

    assert code == 2
    assert calls == []
    assert json.loads(capsys.readouterr().out) == {
        "status": "refused",
        "reason": "order_drafts_disabled",
    }


@pytest.mark.parametrize("value", ["True", "1", "yes", "on", ""])
def test_only_exactly_true_opens_the_gate(value: str) -> None:
    assert Settings._exact_true_ingest_gate(value) is False
    assert Settings._exact_true_ingest_gate("true") is True


@pytest.mark.asyncio
async def test_the_default_run_is_a_dry_run_of_every_market(
    calls: list, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)

    code = await cli._main(cli.parse_args([]))

    assert code == 0
    assert calls[0][:3] == ("session-factory", ("kr", "kr_nxt", "us", "upbit"), False)
    assert json.loads(capsys.readouterr().out)["mode"] == "dry_run"


@pytest.mark.asyncio
async def test_commit_and_market_selection(
    calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)

    await cli._main(cli.parse_args(["--markets", "kr", "upbit", "kr", "--commit"]))

    assert calls[0][1:3] == (("kr", "upbit"), True)


@pytest.mark.asyncio
async def test_a_failed_market_exits_one(
    calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def generate(_factory, _markets, *, commit):
        return {"mode": "dry_run", "failures": {"kr": "OperationalError"}}

    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)
    monkeypatch.setattr(cli.order_draft_generator, "generate", generate)

    assert await cli._main(cli.parse_args([])) == 1


def test_markets_outside_the_generator_are_rejected() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--markets", "binance"])
