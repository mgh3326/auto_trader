"""hk 7202: the economic calendar CLI keeps dry-run off the database (no network)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from app.services.market_events import economic_calendar as ec
from scripts import collect_economic_calendar as cli

pytestmark = pytest.mark.unit

OBSERVED = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)


class _Report:
    def __init__(self, fetch_error: str | None = None, partitions=()):
        self.fetch_error = fetch_error
        self._partitions = list(partitions)

    def to_dict(self) -> dict:
        return {
            "window_kst": {"from": "2026-11-26", "to": "2026-11-26"},
            "countries": ["KR"],
            "fetched": 0,
            "in_window": 0,
            "skipped": {},
            "fetch_error": self.fetch_error,
            "partitions": [],
        }


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli, "setup_logging_and_sentry", lambda **_: None)

    def no_session(*_args, **_kwargs):
        raise AssertionError("dry-run must not open a database session")

    import app.core.db as db

    monkeypatch.setattr(db, "AsyncSessionLocal", no_session)


def test_defaults_to_one_kst_day_and_all_five_countries() -> None:
    ns = cli.parse_args(["--from-date", "2026-11-26"])
    assert ns.to_date == date(2026, 11, 26)
    assert ns.countries == ("KR", "US", "CN", "JP", "EU")
    assert ns.commit is False


def test_countries_are_upper_cased_and_must_not_be_empty() -> None:
    ns = cli.parse_args(
        [
            "--from-date",
            "2026-11-26",
            "--countries",
            "us, kr",
            "--to-date",
            "2026-11-27",
        ]
    )
    assert ns.countries == ("US", "KR")
    with pytest.raises(SystemExit):
        cli.parse_args(["--from-date", "2026-11-26", "--countries", " , "])


def test_a_reversed_or_long_window_is_refused_before_any_work() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--from-date", "2026-11-27", "--to-date", "2026-11-26"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--from-date", "2026-01-01", "--to-date", "2026-03-01"])


@pytest.mark.asyncio
async def test_dry_run_fetches_and_prints_without_a_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple] = []

    async def fake_collect(from_date, to_date, countries, **_kwargs):
        calls.append((from_date, to_date, tuple(countries)))
        return _Report()

    monkeypatch.setattr(cli, "collect_economic_calendar", fake_collect)

    code = await cli.main(["--from-date", "2026-11-26", "--countries", "KR"])

    assert code == 0
    assert calls == [(date(2026, 11, 26), date(2026, 11, 26), ("KR",))]
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "dry-run"
    assert "write" not in payload


@pytest.mark.asyncio
async def test_a_fetch_error_exits_one_in_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def failing(*_args, **_kwargs):
        return _Report(fetch_error="ConnectionError")

    monkeypatch.setattr(cli, "collect_economic_calendar", failing)

    assert await cli.main(["--from-date", "2026-11-26"]) == 1
    assert json.loads(capsys.readouterr().out)["collection"]["fetch_error"] == (
        "ConnectionError"
    )


@pytest.mark.asyncio
async def test_commit_exits_one_when_a_partition_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def ok(*_args, **_kwargs):
        return _Report()

    async def commit(report):
        return SimpleNamespace(
            to_dict=lambda: {
                "written": {},
                "partitions": [
                    {"market": "kr", "date": "2026-11-26", "status": "failed"}
                ],
            }
        )

    monkeypatch.setattr(cli, "collect_economic_calendar", ok)
    monkeypatch.setattr(cli, "_commit", commit)

    assert await cli.main(["--from-date", "2026-11-26", "--commit"]) == 1
    assert json.loads(capsys.readouterr().out)["mode"] == "commit"


def test_the_exit_code_rule_is_fetch_or_partition_failure() -> None:
    assert cli.exit_code({"collection": {"fetch_error": None}}) == 0
    assert cli.exit_code({"collection": {"fetch_error": "X"}}) == 1
    assert (
        cli.exit_code(
            {
                "collection": {"fetch_error": None},
                "write": {"partitions": [{"status": "succeeded"}]},
            }
        )
        == 0
    )


def test_the_default_countries_are_the_brief_set() -> None:
    assert ec.DEFAULT_COUNTRIES == ("KR", "US", "CN", "JP", "EU")
