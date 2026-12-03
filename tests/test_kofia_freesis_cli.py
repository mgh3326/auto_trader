"""CLI and collector contract for KOFIA FreeSIS (hk 8200).

The HTTP client is replaced, so nothing touches the network or sleeps. Dry-run must
never open a database session.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.services.kofia_freesis.client import FetchedWindow, FreesisError
from app.services.kofia_freesis.collector import WINDOW_DAYS, plan_windows
from app.services.kofia_freesis.parse import decode_body
from app.services.kofia_freesis.series import (
    ALL_SERIES,
    CREDIT_BALANCE,
    MARKET_FUNDS,
    SECURITIES_LENDING,
)

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kofia_freesis"
RECEIVED = datetime(2030, 1, 5, 1, 2, 3, tzinfo=UTC)
FIXTURE_BY_SERIES = {
    MARKET_FUNDS.name: "market_funds.json",
    CREDIT_BALANCE.name: "credit_balance.json",
    SECURITIES_LENDING.name: "securities_lending.json",
}


class FakeClient:
    """Serves the synthetic fixture for a series; records each requested window."""

    def __init__(self, *, fail: set[str] | None = None, empty: bool = False) -> None:
        self.windows: list[tuple[str, date, date]] = []
        self.fail = fail or set()
        self.empty = empty
        self.closed = False

    async def fetch_window(self, spec, start: date, end: date) -> FetchedWindow:
        self.windows.append((spec.name, start, end))
        if spec.name in self.fail:
            raise FreesisError("bot_denied", status_code=200)
        raw = (FIXTURES / FIXTURE_BY_SERIES[spec.name]).read_bytes()
        payload = decode_body(raw)
        if self.empty:
            payload["ds1"] = []
        return FetchedWindow(payload, RECEIVED, 200, len(raw))

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def cli(monkeypatch):
    import scripts.collect_kofia_freesis as script

    fake = FakeClient()
    monkeypatch.setattr(script, "FreesisClient", lambda: fake)
    script.fake = fake  # type: ignore[attr-defined]
    return script


def _forbid_database(monkeypatch) -> None:
    import app.core.db as db

    def forbidden(*_a, **_k):
        raise AssertionError("database session opened")

    monkeypatch.setattr(db, "AsyncSessionLocal", forbidden)


def test_defaults_are_dry_run_all_series_with_a_short_lookback(cli) -> None:
    args = cli.parse_args([])
    assert args.dry_run is True
    assert args.series == "all"
    assert args.backfill is False
    assert cli.parse_args(["--commit"]).dry_run is False


@pytest.mark.asyncio
async def test_dry_run_prints_parsed_rows_and_opens_no_database_session(
    cli, monkeypatch, capsys
) -> None:
    _forbid_database(monkeypatch)
    code = await cli.run(
        cli.parse_args(
            ["--series", "market_funds", "--from", "2030-01-01", "--to", "2030-01-04"]
        )
    )
    assert code == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "dry-run" and out["failed"] == []
    (report,) = out["series"]
    assert report["rows_parsed"] == 3
    assert report["first_date"] == "2030-01-02" and report["last_date"] == "2030-01-04"
    assert report["sample"][-1]["investor_deposit_krw"] == "50000000000001"
    assert "inserted" not in report
    assert cli.fake.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argv",
    [
        ["--series", "nope"],
        ["--series", "market_funds,nope"],
        ["--backfill", "--from", "2030-01-01"],
        ["--from", "2030-02-01", "--to", "2030-01-01"],
        ["--sample", "-1"],
    ],
)
async def test_bad_input_is_refused_before_any_request(cli, argv, capsys) -> None:
    code = await cli.run(cli.parse_args(argv))
    assert code == cli.EXIT_USAGE
    assert "error" in json.loads(capsys.readouterr().out)
    assert cli.fake.windows == []


@pytest.mark.asyncio
async def test_backfill_starts_each_series_at_its_documented_start(cli, capsys) -> None:
    code = await cli.run(cli.parse_args(["--backfill", "--to", "2030-01-04"]))
    assert code == cli.EXIT_OK
    capsys.readouterr()
    first_window = {}
    for name, start, _end in cli.fake.windows:
        first_window.setdefault(name, start)
    assert first_window == {name: ALL_SERIES[name].history_start for name in ALL_SERIES}


def test_windows_are_contiguous_bounded_and_cover_the_range() -> None:
    windows = plan_windows(date(1998, 6, 18), date(2026, 12, 2))
    assert windows[0][0] == date(1998, 6, 18) and windows[-1][1] == date(2026, 12, 2)
    for (_, prev_end), (next_start, _) in zip(windows, windows[1:], strict=False):
        assert (next_start - prev_end).days == 1
    assert all((end - start).days + 1 <= WINDOW_DAYS for start, end in windows)
    assert plan_windows(date(2030, 1, 4), date(2030, 1, 4)) == [
        (date(2030, 1, 4), date(2030, 1, 4))
    ]
    assert plan_windows(date(2030, 1, 5), date(2030, 1, 4)) == []


@pytest.mark.asyncio
async def test_one_failed_series_fails_the_run_but_others_still_run(
    cli, capsys
) -> None:
    cli.fake.fail = {"credit_balance"}
    code = await cli.run(cli.parse_args(["--from", "2030-01-01", "--to", "2030-01-04"]))
    assert code == cli.EXIT_FAILURE
    out = json.loads(capsys.readouterr().out)
    assert out["failed"] == ["credit_balance"]
    by_name = {r["series"]: r for r in out["series"]}
    assert by_name["credit_balance"]["error"] == {
        "kind": "bot_denied",
        "http_status": 200,
    }
    assert by_name["market_funds"]["status"] == "ok"
    assert by_name["securities_lending"]["status"] == "ok"


@pytest.mark.asyncio
async def test_an_empty_answer_for_a_long_range_is_a_failure_not_a_quiet_market(
    cli, capsys
) -> None:
    cli.fake.empty = True
    long_range = [
        "--from",
        "2030-01-01",
        "--to",
        "2030-01-14",
        "--series",
        "market_funds",
    ]
    assert await cli.run(cli.parse_args(long_range)) == cli.EXIT_FAILURE
    assert (
        json.loads(capsys.readouterr().out)["series"][0]["error"]["kind"] == "no_rows"
    )
    short = ["--from", "2030-01-01", "--to", "2030-01-03", "--series", "market_funds"]
    assert await cli.run(cli.parse_args(short)) == cli.EXIT_OK
    capsys.readouterr()


@pytest.mark.asyncio
async def test_one_empty_long_window_inside_a_backfill_fails_the_series(
    cli, monkeypatch, capsys
) -> None:
    """Other windows having rows must not hide a 10+ day window that came back empty."""
    wrote: list[str] = []

    async def write(spec, rows):
        wrote.append(spec.name)
        return len(rows)

    monkeypatch.setattr(cli, "_session_writer", lambda: write)
    original = cli.fake.fetch_window
    calls = {"n": 0}

    async def fetch_window(spec, start, end):
        calls["n"] += 1
        fetched = await original(spec, start, end)
        if calls["n"] == 2:
            fetched.payload["ds1"] = []
        return fetched

    cli.fake.fetch_window = fetch_window
    code = await cli.run(
        cli.parse_args(
            ["--commit", "--series", "market_funds", "--backfill", "--to", "2001-01-01"]
        )
    )
    assert code == cli.EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)["series"][0]
    assert report["error"] == {"kind": "no_rows", "http_status": None}
    assert wrote == [], "an incomplete history is never written"


@pytest.mark.asyncio
async def test_commit_writes_each_series_once_and_reports_inserted_counts(
    cli, monkeypatch, capsys
) -> None:
    written: list[tuple[str, int]] = []

    async def write(spec, rows: list[dict[str, Any]]) -> int:
        written.append((spec.name, len(rows)))
        return len(rows) - 1

    monkeypatch.setattr(cli, "_session_writer", lambda: write)
    code = await cli.run(
        cli.parse_args(["--commit", "--from", "2030-01-01", "--to", "2030-01-04"])
    )
    assert code == cli.EXIT_OK
    assert written == [
        ("market_funds", 3),
        ("credit_balance", 2),
        ("securities_lending", 2),
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "commit"
    assert [r["inserted"] for r in out["series"]] == [2, 1, 1]


@pytest.mark.asyncio
async def test_a_failed_write_is_a_failure_with_the_exception_class_only(
    cli, monkeypatch, capsys
) -> None:
    async def write(spec, rows):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(cli, "_session_writer", lambda: write)
    code = await cli.run(
        cli.parse_args(
            [
                "--commit",
                "--series",
                "market_funds",
                "--from",
                "2030-01-01",
                "--to",
                "2030-01-04",
            ]
        )
    )
    assert code == cli.EXIT_FAILURE
    text = capsys.readouterr().out
    assert "secret" not in text
    assert json.loads(text)["series"][0]["error"] == {
        "kind": "write_failed",
        "exception": "RuntimeError",
    }
