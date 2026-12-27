"""Fixed KST clock and fake KRX responses for the catch-up CLI."""

import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import db
from app.services.krx_official_daily.errors import (
    KrxServiceNotApprovedError,
    KrxTransportError,
    KrxUnauthorizedKeyError,
)
from scripts import collect_krx_official_daily as cli

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
KEY = "fake-key-never-print"
DAYS = [date(2026, 12, 29), date(2026, 12, 30), date(2027, 1, 4)]


@pytest.fixture
def job(monkeypatch, capsys, caplog):
    monkeypatch.setenv(cli.KEY_ENV, KEY)
    monkeypatch.setattr(cli, "today_kst", lambda: date(2027, 1, 5))
    client = MagicMock()
    monkeypatch.setattr(cli, "KrxOpenApiClient", client)
    calls = []
    outcomes = {}

    async def fetch(market, day):
        calls.append((day, market))
        outcome = outcomes.get((day, market), outcomes.get(day))
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "malformed":
            return {}
        rows = [
            {
                "BAS_DD": day.strftime("%Y%m%d"),
                "ISU_CD": "005930" if market == "kospi" else "060310",
            }
        ]
        if outcome == "partial":
            rows.append({"BAS_DD": "", "ISU_CD": "000660"})
        return {"OutBlock_1": [] if outcome == "empty" else rows}

    client.return_value.fetch_daily = fetch
    factory = MagicMock()
    session = AsyncMock()
    factory.return_value.__aenter__.return_value = session
    session.scalars.return_value = []
    session.execute.return_value = MagicMock(rowcount=1)
    monkeypatch.setattr(db, "AsyncSessionLocal", factory)
    reconcile = AsyncMock(return_value={"corrected": 0})
    refresh = AsyncMock()
    monkeypatch.setattr(cli, "_reconcile_daily_candles", reconcile)
    monkeypatch.setattr(cli, "refresh_sector_strength_daily", refresh)

    async def run(*options, n=3, code=0):
        args = cli.parse_args(["--recent-sessions", str(n), *options])
        assert await cli.run(args) == code
        out, err = capsys.readouterr()
        assert KEY not in out + err + caplog.text
        report = json.loads(out)
        assert report["exit_code"] == code
        return report["sessions"]

    return run, calls, outcomes, factory, session, reconcile, refresh


async def test_received_dates_still_reconcile_and_newest_always_fetches(job):
    run, calls, _, _, session, reconcile, refresh = job
    session.scalars.return_value = DAYS
    results = await run("--commit")
    assert calls == [(DAYS[-1], m) for m in cli.MARKETS]
    assert [r["already_received"] for r in results] == [True] * 3
    assert [r["action"] for r in results] == ["reconcile", "reconcile", "collect"]
    assert [c.args[1] for c in reconcile.await_args_list] == DAYS
    refresh.assert_awaited_once_with("kr")


@pytest.mark.parametrize("corrected", [1, 0])
async def test_only_committed_corrections_refresh_when_newest_is_empty(job, corrected):
    run, calls, outcomes, _, session, reconcile, refresh = job
    session.scalars.return_value = DAYS[:-1]
    outcomes[DAYS[-1]] = "empty"
    reconcile.side_effect = [{"corrected": corrected}, {"corrected": 0}]
    results = await run("--commit", code=4)
    assert calls == [(DAYS[-1], market) for market in cli.MARKETS]
    assert results[0]["candle_reconcile"]["corrected"] == corrected
    assert results[-1]["status"] == "not_published_yet"
    if corrected:
        refresh.assert_awaited_once_with("kr")
    else:
        refresh.assert_not_awaited()


async def test_failed_reconcile_without_collection_skips_refresh(job):
    run, _, outcomes, _, session, reconcile, refresh = job
    session.scalars.return_value = DAYS[:-1]
    outcomes[DAYS[-1]] = "empty"
    reconcile.side_effect = [RuntimeError(KEY), {"corrected": 0}]
    results = await run("--commit", code=1)
    assert results[0]["error_code"] == "reconcile_failed"
    refresh.assert_not_awaited()


async def test_missing_date_is_stored_and_prior_reconcile_is_retried(job):
    run, calls, _, _, session, reconcile, refresh = job
    session.scalars.return_value = [DAYS[1]]
    reconcile.side_effect = [RuntimeError(KEY), {}, {}]
    results = await run("--commit", "--market", "kosdaq", code=1)
    assert calls == [(DAYS[0], "kosdaq"), (DAYS[2], "kosdaq")]
    assert results[0]["error_code"] == "reconcile_failed"
    assert results[0]["inserted"] == 1
    refresh.assert_awaited_once()
    session.scalars.return_value = DAYS
    reconcile.side_effect = None
    calls.clear()
    await run("--commit", "--market", "kosdaq")
    assert calls == [(DAYS[2], "kosdaq")]
    assert [c.args[1] for c in reconcile.await_args_list] == DAYS * 2


@pytest.mark.parametrize(
    ("outcomes", "code", "inserted"),
    [
        ({2: "empty"}, 4, [1, 1, None]),
        ({0: "empty"}, 1, [None, 1, 1]),
        ({0: "empty", 2: "empty"}, 1, [None, 1, None]),
        ({1: KrxTransportError(KEY)}, 1, [1, None, 1]),
        ({1: KrxUnauthorizedKeyError()}, 2, [1, None]),
        ({0: KrxTransportError(), 1: KrxServiceNotApprovedError()}, 3, [None, None]),
    ],
)
async def test_session_failures_and_exit_priority(job, outcomes, code, inserted):
    run, calls, responses, _, session, _, refresh = job
    responses.update({DAYS[i]: outcome for i, outcome in outcomes.items()})
    results = await run("--commit", code=code)
    assert [r["inserted"] for r in results] == inserted
    assert [d for d, m in calls if m == "kospi"] == DAYS[: len(inserted)]
    assert session.commit.await_count == inserted.count(1)
    assert refresh.await_count == int(1 in inserted)


@pytest.mark.parametrize("window", [True, False])
@pytest.mark.parametrize(
    ("failure", "error_code"),
    [(KrxTransportError(KEY), "transport"), ("malformed", "malformed")],
)
async def test_second_market_failure_keeps_counts_without_writes(
    job, capsys, window, failure, error_code
):
    run, _, outcomes, _, session, reconcile, refresh = job
    outcomes[DAYS[-1], "kospi"] = "partial"
    outcomes[DAYS[-1], "kosdaq"] = failure
    if window:
        (result,) = await run("--commit", n=1, code=1)
    else:
        args = cli.parse_args(["--date", DAYS[-1].isoformat(), "--commit"])
        assert await cli.run(args) == 1
        out, err = capsys.readouterr()
        assert KEY not in out + err
        result = json.loads(out)
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["error_code"] == error_code
    assert result["inserted"] is None
    assert result["markets"]["kospi"] == {
        "status": "ok",
        "rows": 1,
        "rejected": {"bas_dd_missing": 1},
    }
    assert result["markets"]["kosdaq"]["status"] == "failed"
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()
    reconcile.assert_not_awaited()
    refresh.assert_not_awaited()


async def test_first_market_failure_omits_untried_market(job):
    run, calls, outcomes, *_ = job
    outcomes[DAYS[-1]] = KrxTransportError(KEY)
    (result,) = await run(n=1, code=1)
    assert calls == [(DAYS[-1], "kospi")]
    assert set(result["markets"]) == {"kospi"}
    assert result["markets"]["kospi"]["status"] == "failed"


async def test_dry_run_skips_holidays_and_weekends_without_reading_db(job):
    run, calls, _, factory, _, _, refresh = job
    results = await run(n=5)
    expected = [date(2026, 12, 24), date(2026, 12, 28), *DAYS]
    assert calls == [(d, m) for d in expected for m in cli.MARKETS]
    assert all(
        r["already_received"] is None and r["action"] == "collect" for r in results
    )
    assert results[0]["markets"]["kospi"]["rows"] == 1
    factory.assert_not_called()
    refresh.assert_not_awaited()


async def test_tuesday_after_monday_holiday(job, monkeypatch):
    run, calls, *_ = job
    monkeypatch.setattr(cli, "today_kst", lambda: date(2026, 5, 26))
    await run("--commit", n=1)
    assert calls == [(date(2026, 5, 22), m) for m in cli.MARKETS]


async def test_empty_calendar_makes_no_request(job, monkeypatch):
    run, calls, _, factory, *_ = job
    monkeypatch.setattr(cli, "trading_sessions_in_range", lambda *_: [])
    assert await run("--commit", code=1) == []
    assert calls == []
    factory.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--date", "2026-12-29", "--recent-sessions", "1"],
        ["--recent-sessions", "0"],
        ["--recent-sessions", "11"],
        ["--recent-sessions", "word"],
    ],
)
async def test_invalid_window_precedes_client(job, args):
    with pytest.raises(SystemExit) as error:
        cli.parse_args(args)
    assert error.value.code == 2
    cli.KrxOpenApiClient.assert_not_called()


async def test_unknown_exception_is_redacted_and_does_not_stop_window(job):
    run, calls, outcomes, _, _, _, refresh = job
    outcomes[DAYS[0]] = RuntimeError(KEY)
    refresh.side_effect = RuntimeError(KEY)
    results = await run("--commit", code=1)
    assert results[0]["error_code"] == "session_failed"
    assert results[-1]["status"] == "ok"
    assert calls[-1][0] == DAYS[-1]
    refresh.assert_awaited_once()


async def test_no_sessions_and_missing_key_are_reported(job, monkeypatch, capsys):
    run, calls, *_ = job
    monkeypatch.delenv(cli.KEY_ENV)
    assert await cli.run(cli.parse_args(["--recent-sessions", "10"])) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "missing_key"
    cli.KrxOpenApiClient.assert_not_called()
    assert calls == []
