"""CLI contract for the KR short/lending/credit collector (hk 7288).

The Toss view and the pacer are replaced, so nothing touches the network or sleeps.
Dry-run must never open a database session.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services.brokers.toss.dto import (
    parse_credit_trades_page,
    parse_securities_lending_page,
    parse_short_selling_page,
)
from app.services.kr_short_credit.fetch import RequestPacer
from tests.services.test_kr_short_credit_collect import FIXTURES, _load

pytestmark = pytest.mark.unit


class _NoWriteView:
    def __init__(self) -> None:
        self.closed = False

    async def short_selling(self, symbol: str, *, count: int, until: Any):
        return parse_short_selling_page(_load("short_selling_page1.json"))

    async def securities_lending(self, symbol: str, *, count: int, until: Any):
        return parse_securities_lending_page(_load("securities_lending_page1.json"))

    async def credit_trades(self, symbol: str, *, count: int, until: Any):
        return parse_credit_trades_page(_load("credit_trades_page1.json"))

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def cli(monkeypatch):
    import scripts.collect_kr_short_credit_daily as script

    monkeypatch.setattr(script, "RequestPacer", lambda: RequestPacer(0.0))
    return script


def test_defaults_are_dry_run_latest_page_and_count_20(cli) -> None:
    args = cli.parse_args([])
    assert args.dry_run is True
    assert args.count == 20
    assert args.max_pages == 1
    assert cli.parse_args(["--commit"]).dry_run is False


@pytest.mark.asyncio
async def test_dry_run_without_symbols_is_a_usage_error_and_opens_no_session(
    cli, monkeypatch, capsys
) -> None:
    import app.core.db as db

    def forbidden(*_a, **_k):  # any database session would fail the test
        raise AssertionError("database session opened")

    monkeypatch.setattr(db, "AsyncSessionLocal", forbidden)
    code = await cli.run(cli.parse_args([]))
    assert code == cli.EXIT_USAGE
    assert "dry-run needs --symbols" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["bad", "00593", "005930,@@@@@@"])
async def test_malformed_symbols_are_refused_before_any_fetch(cli, raw, capsys) -> None:
    code = await cli.run(cli.parse_args(["--symbols", raw]))
    assert code == cli.EXIT_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argv",
    [
        ["--symbols", "005930", "--count", "0"],
        ["--symbols", "005930", "--count", "101"],
        ["--symbols", "005930", "--max-pages", "0"],
    ],
)
async def test_out_of_range_counts_are_refused(cli, argv) -> None:
    assert await cli.run(cli.parse_args(argv)) == cli.EXIT_USAGE


@pytest.mark.asyncio
async def test_dry_run_with_symbols_fetches_reports_and_writes_nothing(
    cli, monkeypatch, capsys
) -> None:
    import app.core.db as db
    import app.services.kr_short_credit.view as view_module

    view = _NoWriteView()
    monkeypatch.setattr(view_module, "build_read_view", lambda: view)

    def forbidden(*_a, **_k):
        raise AssertionError("dry-run must not open a database session")

    monkeypatch.setattr(db, "AsyncSessionLocal", forbidden)
    code = await cli.run(cli.parse_args(["--symbols", "005930"]))
    summary = json.loads(capsys.readouterr().out)
    assert code == cli.EXIT_OK
    assert summary["mode"] == "dry-run"
    assert summary["inserted"] is None
    assert summary["status"]["ok"] == 1
    assert view.closed is True


@pytest.mark.asyncio
async def test_build_failure_is_reported_without_a_traceback_or_secret(
    cli, monkeypatch, capsys
) -> None:
    import app.services.kr_short_credit.view as view_module

    def unavailable():
        raise RuntimeError("TOSS_API_CLIENT_SECRET=should-not-appear")

    monkeypatch.setattr(view_module, "build_read_view", unavailable)
    code = await cli.run(cli.parse_args(["--symbols", "005930"]))
    assert code == cli.EXIT_FAILURE
    assert "should-not-appear" not in capsys.readouterr().err


def test_fixtures_directory_exists() -> None:
    assert (FIXTURES / "short_selling_page1.json").is_file()
