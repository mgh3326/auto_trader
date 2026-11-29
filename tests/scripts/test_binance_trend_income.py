"""CLI contract of ``scripts.binance_trend_income`` (hk 7369).

Every run is triple-gated (``--confirm-demo`` + both demo env flags exactly
``"true"``). Dry-run is the default and writes nothing; ``--commit`` is the
only path that hands rows to a writer. These tests pin the gate, argument
parsing, usage-error exit codes, and the report payload — no database or
broker is touched.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
from decimal import Decimal

import pytest

from app.services.brokers.binance.futures_demo.dto import (
    FuturesDemoIncomeEntry,
    FuturesDemoIncomeResult,
)
from scripts import binance_trend_income as cli

pytestmark = pytest.mark.unit

T0 = dt.datetime(2026, 11, 20, 0, 0, tzinfo=dt.UTC)


def _ns(**overrides) -> argparse.Namespace:
    values = {
        "confirm_demo": True,
        "commit": False,
        "dry_run": True,
        "from_time": None,
        "to_time": None,
        "limit": 10,
        "max_pages": 5,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.fixture(autouse=True)
def _demo_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BINANCE_TREND_DEMO_ENABLED", "true")
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_ENABLED", "true")


def test_parse_args_defaults_to_dry_run() -> None:
    args = cli.parse_args([])
    assert args.dry_run is True and args.commit is False
    assert args.confirm_demo is False
    assert args.limit == 1000 and args.max_pages == 1000
    assert args.from_time is None and args.to_time is None


def test_parse_args_commit_and_window_flags() -> None:
    args = cli.parse_args(
        [
            "--confirm-demo",
            "--commit",
            "--from-time",
            "2026-11-20T00:00:00Z",
            "--to-time",
            "2026-11-21T00:00:00+00:00",
            "--limit",
            "500",
            "--max-pages",
            "3",
        ]
    )
    assert args.confirm_demo is True
    assert args.commit is True and args.dry_run is False
    assert args.limit == 500 and args.max_pages == 3


def test_parse_time_ms_requires_iso_and_timezone() -> None:
    assert cli._parse_time_ms("2026-11-20T00:00:00Z", flag="--from-time") == int(
        T0.timestamp() * 1000
    )
    with pytest.raises(ValueError):
        cli._parse_time_ms("not-a-time", flag="--from-time")
    with pytest.raises(ValueError):
        cli._parse_time_ms("2026-11-20T00:00:00", flag="--from-time")


def test_guard_requires_confirm_demo_and_both_flags(monkeypatch) -> None:
    with pytest.raises(SystemExit):
        cli._guard(_ns(confirm_demo=False))
    monkeypatch.setenv("BINANCE_TREND_DEMO_ENABLED", "false")
    with pytest.raises(SystemExit):
        cli._guard(_ns())
    monkeypatch.setenv("BINANCE_TREND_DEMO_ENABLED", "true")
    monkeypatch.delenv("BINANCE_FUTURES_DEMO_ENABLED")
    with pytest.raises(SystemExit):
        cli._guard(_ns())
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_ENABLED", "true")
    cli._guard(_ns())  # all gates satisfied: no raise


def test_run_rejects_bad_bounds_before_touching_env(capsys) -> None:
    code = asyncio.run(cli._run(_ns(limit=0)))
    assert code == cli.EXIT_USAGE
    assert "limit" in capsys.readouterr().out


class _Snapshot:
    def __init__(self, entered_at, exit_at=None):
        self.signal_key = "sig-1"
        self.symbol = "XRPUSDT"
        self.side = "BUY"
        self.entered_at = entered_at
        self.exit_at = exit_at


class _FakeClient:
    def __init__(self):
        self.closed = False

    @classmethod
    def from_env(cls):
        return cls()

    async def get_income_history(self, **kwargs):
        return FuturesDemoIncomeResult(entries=())

    async def aclose(self):
        self.closed = True


class _FakeState:
    def __init__(self, factory):
        pass

    async def list_held_signal_windows(self):
        return (_Snapshot(T0),)


def _entry() -> FuturesDemoIncomeEntry:
    return FuturesDemoIncomeEntry(
        tran_id="t1",
        income_type="FUNDING_FEE",
        symbol="XRPUSDT",
        income=Decimal("-0.5"),
        asset="USDT",
        time_ms=int(T0.timestamp() * 1000) + 60_000,
    )


async def _fake_collect(**kwargs):
    from app.services.brokers.binance.usdm_income import (
        IncomeCollectReport,
        IncomeSummary,
    )

    return IncomeCollectReport(
        from_ms=kwargs["from_ms"],
        to_ms=kwargs["to_ms"],
        pages=1,
        fetched=1,
        kept=1,
        skipped_by_type={},
        matched=1,
        unattributed=0,
        inserted=None,
        truncated=False,
        retention_floor_ms=kwargs["to_ms"] - 90 * 24 * 3600 * 1000,
        retention_limited=False,
        first_received_at=kwargs["received_at"],
        summary=IncomeSummary(positions=(), unattributed=(), total_rows=1),
    )


def test_run_dry_run_prints_report_and_writes_nothing(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "TrendDemoClient", _FakeClient)
    monkeypatch.setattr(cli, "TrendStateService", _FakeState)
    monkeypatch.setattr(cli, "collect_income", _fake_collect)
    monkeypatch.setattr(cli, "AsyncSessionLocal", lambda: None)

    code = asyncio.run(cli._run(_ns()))
    payload = json.loads(capsys.readouterr().out.strip())
    assert code == cli.EXIT_OK
    assert payload["event"] == "binance_trend_income"
    assert payload["mode"] == "dry_run"
    assert payload["kept"] == 1 and payload["inserted"] is None


def test_run_commit_builds_a_session_writer(monkeypatch) -> None:
    written = []

    async def fake_insert(session, rows):
        written.extend(rows)
        return len(rows)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def commit(self):
            pass

        async def rollback(self):
            pass

    monkeypatch.setattr(cli, "TrendDemoClient", _FakeClient)
    monkeypatch.setattr(cli, "TrendStateService", _FakeState)
    monkeypatch.setattr(cli, "insert_income_rows", fake_insert)
    monkeypatch.setattr(cli, "AsyncSessionLocal", lambda: _Session())

    seen_writer = {}

    async def fake_collect(**kwargs):
        seen_writer["writer"] = kwargs["writer"]
        return await _fake_collect(**kwargs)

    monkeypatch.setattr(cli, "collect_income", fake_collect)

    code = asyncio.run(cli._run(_ns(commit=True, dry_run=False)))
    assert code == cli.EXIT_OK
    assert seen_writer["writer"] is not None
    # The writer inserts through the store seam and returns the count.
    inserted = asyncio.run(seen_writer["writer"]([{"tran_id": "x"}]))
    assert inserted == 1 and written == [{"tran_id": "x"}]


def test_run_requires_explicit_from_time_when_no_windows(monkeypatch, capsys) -> None:
    class _EmptyState:
        def __init__(self, factory):
            pass

        async def list_held_signal_windows(self):
            return ()

    monkeypatch.setattr(cli, "TrendDemoClient", _FakeClient)
    monkeypatch.setattr(cli, "TrendStateService", _EmptyState)
    monkeypatch.setattr(cli, "AsyncSessionLocal", lambda: None)

    code = asyncio.run(cli._run(_ns()))
    assert code == cli.EXIT_USAGE
    assert "from-time" in capsys.readouterr().out
