"""CLI tests for scripts/ingest_benzinga_call_summaries.py (hk 7920)."""

from __future__ import annotations

from datetime import date

import pytest

from scripts import ingest_benzinga_call_summaries as cli


@pytest.mark.unit
def test_parse_args_defaults_to_dry_run_with_et_week_window():
    ns = cli.parse_args(["--date", "2026-11-25"])
    assert ns.dry_run is True
    assert ns.commit is False
    assert ns.category == "call_summary"
    assert ns.from_date == date(2026, 11, 25)
    assert ns.to_date == date(2026, 11, 25)


@pytest.mark.unit
def test_commit_flips_dry_run_off():
    ns = cli.parse_args(["--date", "2026-11-25", "--commit"])
    assert ns.dry_run is False


@pytest.mark.unit
def test_symbols_are_optional():
    ns = cli.parse_args(["--date", "2026-11-25", "--symbols", "NVDA,WMT"])
    assert ns.symbols == "NVDA,WMT"
    ns = cli.parse_args(["--date", "2026-11-25"])
    assert ns.symbols is None


@pytest.mark.unit
def test_reversed_range_is_rejected():
    with pytest.raises(SystemExit):
        cli.parse_args(["--from-date", "2026-11-27", "--to-date", "2026-11-25"])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_gate_off_exits_two_without_network_or_db(monkeypatch):
    monkeypatch.delenv("BENZINGA_CALENDARS_ENABLED", raising=False)

    def _explode(*_args, **_kwargs):  # pragma: no cover - guard
        raise AssertionError("no database or key read may happen with the gate off")

    monkeypatch.setattr(cli, "AsyncSessionLocal", _explode)
    monkeypatch.setattr(cli, "read_api_key", _explode)

    ns = cli.parse_args(["--date", "2026-11-25", "--commit"])
    assert await cli.run(ns) == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dry_run_with_gate_on_does_not_read_the_key(monkeypatch):
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")

    def _explode(*_args, **_kwargs):  # pragma: no cover - guard
        raise AssertionError("a dry run must not read the key or open a session")

    monkeypatch.setattr(cli, "AsyncSessionLocal", _explode)
    monkeypatch.setattr(cli, "read_api_key", _explode)

    ns = cli.parse_args(["--date", "2026-11-25"])
    assert await cli.run(ns) == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_missing_key_exits_two_without_touching_the_network(monkeypatch):
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.delenv("BENZINGA_API_KEY", raising=False)

    def _explode(*_args, **_kwargs):  # pragma: no cover - guard
        raise AssertionError("no session may be opened without a key")

    monkeypatch.setattr(cli, "AsyncSessionLocal", _explode)

    ns = cli.parse_args(["--date", "2026-11-25", "--commit"])
    assert await cli.run(ns) == 2
