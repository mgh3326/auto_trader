"""CLI contract for the manual KRX official daily collector (hk 6586)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from app.services.krx_official_daily.errors import (
    KrxServiceNotApprovedError,
    KrxTransportError,
    KrxUnauthorizedKeyError,
)
from scripts import collect_krx_official_daily as cli

pytestmark = pytest.mark.unit

SENTINEL = "SENTINEL-KEY-cli-0002"
FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "krx_official_daily"
    / "stk_bydd_trd_captured_20261125.json"
)


class FakeClient:
    constructed: list[str] = []
    outcome: Any = None

    def __init__(self, *, auth_key: str) -> None:
        FakeClient.constructed.append(auth_key)

    async def fetch_daily(self, market: str, session_date: Any) -> Any:
        if isinstance(FakeClient.outcome, Exception):
            raise FakeClient.outcome
        return json.loads(FIXTURE.read_text())


@pytest.fixture(autouse=True)
def _reset_fake(monkeypatch):
    FakeClient.constructed = []
    FakeClient.outcome = None
    monkeypatch.setattr(cli, "KrxOpenApiClient", FakeClient)
    monkeypatch.setattr(sys, "argv", ["collect_krx_official_daily"])
    yield


def _run(argv: list[str], monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["collect_krx_official_daily", *argv])
    args = cli.parse_args(argv)
    return asyncio.run(cli.run(args))


def test_defaults_are_dry_run_both_markets_and_a_required_date() -> None:
    args = cli.parse_args(["--date", "2026-11-26"])
    assert args.dry_run is True
    assert args.markets == ("kospi", "kosdaq")
    args = cli.parse_args(["--date", "2026-11-26", "--commit", "--market", "kosdaq"])
    assert args.dry_run is False
    assert args.markets == ("kosdaq",)
    with pytest.raises(SystemExit):
        cli.parse_args([])


def test_missing_key_exits_2_before_any_client_is_built(
    monkeypatch, capsys, caplog
) -> None:
    monkeypatch.delenv(cli.KEY_ENV, raising=False)
    assert _run(["--date", "2026-11-26"], monkeypatch) == 2
    assert FakeClient.constructed == []
    out, _err = capsys.readouterr()
    assert out == ""
    assert cli.KEY_ENV in caplog.text


def test_dry_run_never_opens_a_database_session_and_never_prints_the_key(
    monkeypatch, capsys
) -> None:
    import app.core.db as db

    def refuse_session(*args, **kwargs):
        raise AssertionError("dry-run must not open a database session")

    monkeypatch.setattr(db, "AsyncSessionLocal", refuse_session)
    monkeypatch.setenv(cli.KEY_ENV, SENTINEL)
    assert _run(["--date", "2026-11-25"], monkeypatch) == 0
    out, err = capsys.readouterr()
    assert FakeClient.constructed == [SENTINEL]
    payload = json.loads(out)
    assert payload["status"] == "ok"
    assert payload["inserted"] is None
    assert payload["markets"]["kospi"]["rows"] == 3
    assert SENTINEL not in out and SENTINEL not in err


@pytest.mark.parametrize(
    ("error", "exit_code", "code"),
    [
        (KrxUnauthorizedKeyError(), 2, "unauthorized_key"),
        (KrxServiceNotApprovedError(), 3, "service_not_approved"),
        (KrxTransportError("http_500"), 1, "transport"),
    ],
)
def test_typed_failures_map_to_distinct_exit_codes_without_the_key(
    monkeypatch, capsys, error, exit_code, code
) -> None:
    monkeypatch.setenv(cli.KEY_ENV, SENTINEL)
    FakeClient.outcome = error
    assert _run(["--date", "2026-11-26", "--market", "kospi"], monkeypatch) == exit_code
    out, err = capsys.readouterr()
    assert json.loads(out)["error_code"] == code
    assert SENTINEL not in out and SENTINEL not in err


def test_an_unpublished_session_exits_4_and_writes_nothing(
    monkeypatch, capsys, caplog
) -> None:
    import app.core.db as db

    written: list[Any] = []

    class RecordingSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, statement):
            written.append(statement)

        async def commit(self):
            written.append("commit")

    monkeypatch.setattr(db, "AsyncSessionLocal", lambda: RecordingSession())
    monkeypatch.setenv(cli.KEY_ENV, SENTINEL)

    class EmptyClient(FakeClient):
        async def fetch_daily(self, market: str, session_date: Any) -> Any:
            return {"OutBlock_1": []}

    monkeypatch.setattr(cli, "KrxOpenApiClient", EmptyClient)
    assert _run(["--date", "2026-11-25", "--commit"], monkeypatch) == 4
    out, err = capsys.readouterr()
    payload = json.loads(out)
    assert payload["status"] == "not_published_yet"
    assert payload["inserted"] is None
    assert written == []
    assert SENTINEL not in out and SENTINEL not in err + caplog.text


def test_commit_passes_one_session_to_the_collector(monkeypatch, capsys) -> None:
    seen: dict[str, Any] = {}

    class FakeSessionContext:
        async def __aenter__(self):
            seen["entered"] = True
            return "SESSION"

        async def __aexit__(self, *exc):
            return False

    import app.core.db as db

    monkeypatch.setattr(db, "AsyncSessionLocal", lambda: FakeSessionContext())
    monkeypatch.setenv(cli.KEY_ENV, SENTINEL)

    async def fake_collect(**kwargs):
        seen["session"] = kwargs["session"]
        return {
            "status": "ok",
            "exit_code": 0,
            "error_code": None,
            "markets": {},
            "inserted": 0,
        }

    async def fake_reconcile(session, session_date):
        seen["reconciled"] = (session, session_date.isoformat())
        return {"corrected": 0, "left_unverified": 0}

    async def fake_refresh(market):
        assert seen.get("reconciled") == ("SESSION", "2026-11-26")
        seen["refreshed"] = market

    monkeypatch.setattr(cli, "collect_official_daily", fake_collect)
    monkeypatch.setattr(cli, "_reconcile_daily_candles", fake_reconcile)
    monkeypatch.setattr(cli, "refresh_sector_strength_daily", fake_refresh)
    assert _run(["--date", "2026-11-26", "--commit"], monkeypatch) == 0
    assert seen == {
        "entered": True,
        "session": "SESSION",
        "reconciled": ("SESSION", "2026-11-26"),
        "refreshed": "kr",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected,enabled", [(0, True), (1, True), (1, False)])
async def test_candle_reconcile_gates_full_indicator_refresh(
    monkeypatch, corrected, enabled
):
    from datetime import date
    from unittest.mock import AsyncMock

    from app.core.config import settings
    from app.services import daily_indicators
    from app.services.daily_candles.repository import (
        DailyCandlesRepository,
        OfficialReconcileResult,
    )

    db = AsyncMock()
    day = date(2026, 12, 10)
    reconcile = AsyncMock(return_value=OfficialReconcileResult(corrected, 0))
    refresh = AsyncMock(return_value=4)
    monkeypatch.setattr(settings, "daily_indicators_refresh_enabled", enabled)
    monkeypatch.setattr(DailyCandlesRepository, "reconcile_kr_with_official", reconcile)
    monkeypatch.setattr(daily_indicators, "refresh_daily_indicators", refresh)

    assert await cli._reconcile_daily_candles(db, day) == {
        "corrected": corrected,
        "left_unverified": 0,
        "daily_indicators_inserted": 4 if corrected and enabled else 0,
    }
    if corrected and enabled:
        refresh.assert_awaited_once_with(db, "kr", day)
    else:
        refresh.assert_not_awaited()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_indicator_refresh_rolls_back_candle_reconcile(monkeypatch):
    from datetime import date
    from unittest.mock import AsyncMock

    from app.services import daily_indicators
    from app.services.daily_candles.repository import (
        DailyCandlesRepository,
        OfficialReconcileResult,
    )

    db = AsyncMock()
    reconcile = AsyncMock(return_value=OfficialReconcileResult(1, 0))
    refresh = AsyncMock(side_effect=RuntimeError("refresh failed"))
    monkeypatch.setattr(DailyCandlesRepository, "reconcile_kr_with_official", reconcile)
    monkeypatch.setattr(daily_indicators, "refresh_daily_indicators", refresh)

    with pytest.raises(RuntimeError, match="refresh failed"):
        await cli._reconcile_daily_candles(db, date(2026, 12, 10))

    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()
