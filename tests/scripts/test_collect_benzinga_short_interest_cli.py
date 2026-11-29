"""CLI gates and exit codes for the US short-interest collector (hk 7289).

No network, no database: the client, the session factory and the key are
replaced by fakes that fail the test if they are touched when they should not be.
"""

from __future__ import annotations

import ast
import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest

import scripts.collect_benzinga_short_interest as cli
from app.services.benzinga_calendars.short_interest import BatchOutcome, RunSummary

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
NEW_MODULES = (
    ROOT / "app" / "services" / "benzinga_calendars" / "short_interest.py",
    ROOT / "scripts" / "collect_benzinga_short_interest.py",
)
FORBIDDEN_PREFIXES = (
    "app.services.brokers",
    "app.services.order_proposals",
    "app.services.execution_intent_gateway",
    "app.services.execution_ledger",
    "app.services.mechanical_loss_cut",
    "app.services.strategy_sleeves",
    "app.services.mandate",
    "app.mcp_server",
    "app.routers",
)


def _no_session(*_a, **_k):
    raise AssertionError("no database session may be opened here")


def _no_client(*_a, **_k):
    raise AssertionError("no provider client may be built here")


def _args(*extra: str):
    return cli.parse_args(list(extra))


def test_gate_off_exits_two_before_anything_else(monkeypatch, capsys) -> None:
    monkeypatch.delenv("BENZINGA_CALENDARS_ENABLED", raising=False)
    monkeypatch.setattr(cli, "AsyncSessionLocal", _no_session)
    monkeypatch.setattr(cli, "BenzingaCalendarClient", _no_client)
    rc = asyncio.run(cli.run(_args("--commit", "--symbols", "AAPL")))
    assert rc == cli.GATE_OFF == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", " true"])
def test_gate_must_be_exactly_true(monkeypatch, value) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", value)
    monkeypatch.setattr(cli, "AsyncSessionLocal", _no_session)
    assert asyncio.run(cli.run(_args("--symbols", "AAPL"))) == cli.GATE_OFF


def test_dry_run_with_explicit_symbols_opens_no_session(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.setattr(cli, "AsyncSessionLocal", _no_session)
    monkeypatch.setattr(cli, "BenzingaCalendarClient", _no_client)
    rc = asyncio.run(
        cli.run(
            _args(
                "--symbols",
                "aapl,brk-b",
                "--from-date",
                "2026-03-01",
                "--to-date",
                "2026-03-31",
            )
        )
    )
    assert rc == cli.EXIT_OK
    summary = json.loads(capsys.readouterr().out)["benzinga_short_interest"]
    assert summary["mode"] == "dry_run"
    assert summary["universe"] == "explicit"
    assert summary["symbols"] == ["AAPL", "BRK.B", "SPY", "QQQ", "SMH"]
    assert summary["batches"] == 1


def test_dry_run_without_symbols_defers_the_universe_to_commit(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.setattr(cli, "AsyncSessionLocal", _no_session)
    rc = asyncio.run(
        cli.run(_args("--from-date", "2026-03-01", "--to-date", "2026-03-31"))
    )
    assert rc == cli.EXIT_OK
    summary = json.loads(capsys.readouterr().out)["benzinga_short_interest"]
    assert summary["universe"] == "common_stocks_resolved_at_commit"
    assert summary["symbols"] is None
    assert summary["etfs"] == ["SPY", "QQQ", "SMH"]


def test_commit_without_a_key_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.delenv("BENZINGA_API_KEY", raising=False)
    monkeypatch.setattr(cli, "BenzingaCalendarClient", _no_client)
    rc = asyncio.run(cli.run(_args("--commit", "--symbols", "AAPL")))
    assert rc == cli.EXIT_FAILED


def test_inverted_window_and_bad_batch_size_fail_before_network(monkeypatch) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.setattr(cli, "BenzingaCalendarClient", _no_client)
    monkeypatch.setattr(cli, "AsyncSessionLocal", _no_session)
    inverted = _args("--from-date", "2026-04-01", "--to-date", "2026-03-01")
    assert asyncio.run(cli.run(inverted)) == cli.EXIT_FAILED
    bad_batch = _args("--symbols", "AAPL", "--batch-size", "0")
    assert asyncio.run(cli.run(bad_batch)) == cli.EXIT_FAILED


def test_default_window_is_the_last_200_days(monkeypatch) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    ns = _args("--to-date", "2026-11-29")
    from_date, to_date = cli._resolve_window(ns)
    assert to_date.isoformat() == "2026-11-29"
    assert (to_date - from_date) == timedelta(days=199)


def test_commit_exit_code_follows_failed_batches(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.setenv("BENZINGA_API_KEY", "test-key-not-a-secret")

    class _FakeClient:
        def __init__(self, **_kwargs):
            pass

    monkeypatch.setattr(cli, "BenzingaCalendarClient", _FakeClient)

    async def _batches_with_failure(**kwargs):
        return RunSummary(
            batches=[
                BatchOutcome(index=0, symbols=2, status="ok", events=4),
                BatchOutcome(
                    index=1, symbols=2, status="failed", error_class="BenzingaHTTPError"
                ),
            ]
        )

    monkeypatch.setattr(cli, "run_batches", _batches_with_failure)
    rc = asyncio.run(cli.run(_args("--commit", "--symbols", "AAPL", "--no-etfs")))
    assert rc == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "BenzingaHTTPError" in out
    assert "test-key-not-a-secret" not in out

    async def _clean(**kwargs):
        return RunSummary(batches=[BatchOutcome(index=0, symbols=2, status="ok")])

    monkeypatch.setattr(cli, "run_batches", _clean)
    assert (
        asyncio.run(cli.run(_args("--commit", "--symbols", "AAPL", "--no-etfs"))) == 0
    )


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    return found


@pytest.mark.parametrize("path", NEW_MODULES, ids=lambda p: p.name)
def test_new_modules_import_no_broker_order_or_serving_surface(path: Path) -> None:
    bad = sorted(
        name
        for name in _imports(path)
        if any(name == p or name.startswith(p + ".") for p in FORBIDDEN_PREFIXES)
    )
    assert bad == []
