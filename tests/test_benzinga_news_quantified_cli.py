"""CLI tests for scripts/ingest_benzinga_news_quantified.py (hk 7188)."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

import pytest

from app.services.benzinga_news_quantified import ingestion
from scripts import ingest_benzinga_news_quantified as cli

pytestmark = pytest.mark.unit

KEY = "secret-key-value"
ROWS = json.loads(
    (
        Path(__file__).resolve().parent
        / "fixtures"
        / "benzinga_news_quantified"
        / "session_boundary_rows.json"
    ).read_text(encoding="utf-8")
)


def _forbid(monkeypatch) -> None:
    """Any network, database or key use fails the test."""

    def boom(*_args, **_kwargs):
        raise AssertionError("must not be called")

    monkeypatch.setattr(cli, "AsyncSessionLocal", boom)
    monkeypatch.setattr(cli, "read_api_key", boom)
    monkeypatch.setattr(cli, "BenzingaNewsQuantifiedClient", boom)
    monkeypatch.setattr("app.services.benzinga_http.new_http_client", boom)


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [None, "", "TRUE", "True", "1", "true "])
@pytest.mark.parametrize("extra", [[], ["--commit"]])
async def test_gate_off_exits_2_before_any_work(monkeypatch, capsys, gate, extra):
    if gate is None:
        monkeypatch.delenv("BENZINGA_CALENDARS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", gate)
    monkeypatch.setenv("BENZINGA_API_KEY", KEY)
    _forbid(monkeypatch)

    code = await cli.run(cli.parse_args(["--date", "2026-11-06", *extra]))

    assert code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_dry_run_is_the_default_and_touches_nothing(monkeypatch, capsys):
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.setenv("BENZINGA_API_KEY", KEY)
    _forbid(monkeypatch)
    ns = cli.parse_args(["--from-date", "2026-11-05", "--to-date", "2026-11-06"])

    assert ns.dry_run is True
    assert await cli.run(ns) == 0

    out = capsys.readouterr().out
    plan = json.loads(out)["benzinga_news_reaction"]
    assert plan == {
        "mode": "dry_run",
        "from_date": "2026-11-05",
        "to_date": "2026-11-06",
        "backfill_days": None,
        "windows_planned": 2,
        "symbols": None,
    }
    assert KEY not in out


@pytest.mark.asyncio
async def test_missing_key_reports_the_env_name_only(monkeypatch, caplog):
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.delenv("BENZINGA_API_KEY", raising=False)

    def boom(*_args, **_kwargs):
        raise AssertionError("must not be called")

    monkeypatch.setattr(cli, "AsyncSessionLocal", boom)

    code = await cli.run(cli.parse_args(["--date", "2026-11-06", "--commit"]))

    assert code == 2
    assert "BENZINGA_API_KEY" in caplog.text


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self):
        return None

    async def rollback(self):
        return None


class _Repo:
    def __init__(self, _db) -> None:
        self.hashes: dict[str, object] = {}

    async def lock_revision_identity(self, **_identity):
        return None

    async def latest_revision(self, **_identity):
        return None

    async def append_revision(self, **_kwargs):
        return True

    async def upsert_event_with_values(self, *_args, **_kwargs):
        return None

    async def get_or_create_partition(self, **_kwargs):
        from types import SimpleNamespace

        return SimpleNamespace(status="pending")

    async def find_partition(self, **_kwargs):
        return None

    async def delete_partition(self, _partition):
        return None

    async def mark_partition_succeeded(self, _partition, *, event_count):
        return None

    async def mark_partition_failed(self, _partition, **_kwargs):
        return None


class _Response:
    def __init__(self, payload, status_code: int = 200):
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}
        self._payload = payload

    def json(self):
        return self._payload


def _wire(monkeypatch, responses) -> list[dict]:
    """Real client, ingestion and CLI over a fake socket and repository."""
    requests: list[dict] = []
    queue = list(responses)

    class _HTTP:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, url, params=None, headers=None):
            requests.append(dict(params or {}))
            return queue.pop(0)

    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    monkeypatch.setenv("BENZINGA_API_KEY", KEY)
    monkeypatch.setattr(
        "app.services.benzinga_http.new_http_client", lambda timeout_s: _HTTP()
    )
    monkeypatch.setattr(cli, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(ingestion, "MarketEventsRepository", _Repo)
    return requests


@pytest.mark.asyncio
async def test_backfill_commit_reports_the_edt_and_est_confirmation(
    monkeypatch, capsys, caplog
):
    requests = _wire(
        monkeypatch,
        [
            _Response(ROWS[4:]),
            _Response([]),
            _Response(ROWS[:4]),
            _Response([]),
            _Response([]),
        ],
    )
    ns = cli.parse_args(
        ["--backfill-days", "60", "--to-date", "2026-11-06", "--commit"]
    )

    with caplog.at_level(logging.DEBUG):
        assert await cli.run(ns) == 0

    out = capsys.readouterr().out
    summary = json.loads(out)["benzinga_news_reaction"]
    assert summary["backfill"] == {
        "stopped_reason": "empty_window",
        "oldest_date_queried": "2026-10-17",
        "oldest_date_reached": "2026-10-30",
    }
    assert summary["totals"]["written"] == 9
    assert summary["totals"]["windows_failed"] == 0
    assert summary["timezone_check"] == {
        "basis": "UTC by observation (NewsSess vs XNYS session), not documented",
        "pages": 2,
        "pages_untrusted": 0,
        "main_rows": {
            "EDT": {"checked": 2, "outside_session": 0},
            "EST": {"checked": 2, "outside_session": 0},
        },
    }
    assert [request["page"] for request in requests] == [0, 1, 0, 1, 0]
    assert KEY not in out
    assert KEY not in caplog.text


@pytest.mark.asyncio
async def test_a_failed_window_exits_nonzero_without_the_key(
    monkeypatch, capsys, caplog
):
    _wire(monkeypatch, [_Response(["Access denied"], status_code=401)])
    ns = cli.parse_args(["--date", "2026-11-06", "--symbols", "nvda", "--commit"])

    assert await cli.run(ns) == 2

    out = capsys.readouterr().out
    summary = json.loads(out)["benzinga_news_reaction"]
    assert summary["totals"]["windows_failed"] == 1
    assert summary["windows"][0]["error"].startswith("http_4xx")
    assert KEY not in out
    assert KEY not in caplog.text


@pytest.mark.asyncio
async def test_a_crash_log_is_redacted(monkeypatch, caplog):
    async def crash(_ns):
        raise RuntimeError(f"GET https://example.test/x?token={KEY} failed")

    monkeypatch.setattr(cli, "run", crash)
    monkeypatch.setattr(cli, "setup_logging_and_sentry", lambda **_kwargs: None)
    monkeypatch.setattr(cli, "capture_exception", lambda *_a, **_k: None)

    assert await cli.main(["--date", "2026-11-06"]) == 1

    assert "RuntimeError" in caplog.text
    assert KEY not in caplog.text


# -- arguments --------------------------------------------------------------


def test_no_dates_means_us_eastern_today(monkeypatch):
    monkeypatch.setattr(cli, "today_eastern", lambda: date(2026, 11, 29))

    ns = cli.parse_args([])

    assert (ns.from_date, ns.to_date) == (date(2026, 11, 29), date(2026, 11, 29))
    assert ns.symbols == ()
    assert ns.max_pages == 100


def test_one_sided_ranges(monkeypatch):
    monkeypatch.setattr(cli, "today_eastern", lambda: date(2026, 11, 29))

    start_only = cli.parse_args(["--from-date", "2026-11-27"])
    assert (start_only.from_date, start_only.to_date) == (
        date(2026, 11, 27),
        date(2026, 11, 29),
    )
    end_only = cli.parse_args(["--to-date", "2026-11-20"])
    assert (end_only.from_date, end_only.to_date) == (
        date(2026, 11, 20),
        date(2026, 11, 20),
    )


def test_backfill_ends_at_us_eastern_today_by_default(monkeypatch):
    monkeypatch.setattr(cli, "today_eastern", lambda: date(2026, 11, 29))

    ns = cli.parse_args(["--backfill-days", "30"])

    assert ns.to_date == date(2026, 11, 29)
    assert ns.dry_run is True


def test_symbols_use_the_db_spelling():
    ns = cli.parse_args(["--date", "2026-11-06", "--symbols", "nvda, brk-b,NVDA"])
    assert ns.symbols == ("NVDA", "BRK.B")


@pytest.mark.parametrize(
    "argv",
    [
        ["--symbols", ""],
        ["--symbols", " , "],
        ["--symbols", "NVDA,TSX:RY"],
        ["--date", "2026-11-06", "--to-date", "2026-11-07"],
        ["--date", "2026-11-06", "--from-date", "2026-11-05"],
        ["--date", "2026-11-06", "--backfill-days", "5"],
        ["--from-date", "2026-11-06", "--backfill-days", "5"],
        ["--from-date", "2026-11-07", "--to-date", "2026-11-06"],
        ["--backfill-days", "0"],
        ["--max-pages", "0"],
    ],
)
def test_bad_arguments_are_rejected(argv):
    with pytest.raises(SystemExit):
        cli.parse_args(argv)
