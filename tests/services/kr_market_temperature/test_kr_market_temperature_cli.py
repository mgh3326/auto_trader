import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from app.core import db
from app.services import kr_market_temperature as temperature
from scripts import kr_market_temperature as cli

DAY = date(2026, 12, 8)


@pytest.fixture
def record_db(monkeypatch):
    monkeypatch.setattr(cli, "today_kst", lambda: date(2026, 12, 9))
    monkeypatch.setattr(cli, "previous_trading_session", lambda *_: DAY)
    monkeypatch.setattr(cli, "is_trading_session", lambda *_: True)
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    monkeypatch.setattr(
        db,
        "AsyncSessionLocal",
        lambda: MagicMock(__aenter__=AsyncMock(return_value=session)),
    )
    monkeypatch.setattr(temperature, "trading_sessions_in_range", lambda *_: [DAY])
    return session


def row(symbol, *, has_bar, documented=False, official_volume=None, delist_date=None):
    basis = datetime(2026, 12, 9, 0, tzinfo=UTC)
    return SimpleNamespace(
        symbol=symbol,
        time=datetime(2026, 12, 8, 0, tzinfo=UTC) if has_bar else None,
        close=Decimal(100),
        high=Decimal(100),
        ingested_at=basis,
        first_received_at=None,
        input_basis_at=basis,
        documented_no_bar=documented,
        official_volume=official_volume,
        delist_date=delist_date,
        both_complete=documented,
        official_symbol=symbol if official_volume is not None else None,
        official_matches_market=True,
        official_received_at=basis,
    )


@pytest.mark.asyncio
async def test_commit_waits_for_all_symbols(record_db, capsys):
    lookup = MagicMock()
    lookup.scalar_one.return_value = False
    record_db.execute.side_effect = [
        lookup,
        [row("early", has_bar=True), row("late", has_bar=False)],
    ]
    assert await cli.record(DAY, commit=True) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "collection_incomplete"
    assert record_db.execute.await_count == 2
    record_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_receipt_contains_only_persisted_identity(record_db, capsys):
    insert_result = MagicMock()
    insert_result.scalar_one_or_none.return_value = None
    indicators = MagicMock()
    indicators.mappings.return_value = []
    lookup = MagicMock()
    lookup.scalar_one.return_value = False
    record_db.execute.side_effect = [
        lookup,
        [row("early", has_bar=True), row("no-bar", has_bar=False, documented=True)],
        indicators,
        insert_result,
    ]
    assert await cli.record(DAY, commit=True) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "already_recorded",
        "session_date": DAY.isoformat(),
        "definition_version": temperature.DEFINITION_VERSION,
    }


@pytest.mark.asyncio
async def test_commit_refuses_missing_bar_for_officially_traded_stock(
    record_db, capsys
):
    lookup = MagicMock()
    lookup.scalar_one.return_value = False
    insert = MagicMock()
    insert.scalar_one_or_none.return_value = DAY
    rows = [
        row("early", has_bar=True),
        row(
            "traded",
            has_bar=False,
            documented=True,
            official_volume=100,
            delist_date=DAY,
        ),
    ]

    def execute(statement, _params):
        if "INSERT INTO" in str(statement):
            return insert
        if "SELECT EXISTS" in str(statement):
            return lookup
        return rows

    record_db.execute.side_effect = execute
    assert await cli.record(DAY, commit=True) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "collection_incomplete"
    assert record_db.execute.await_count == 2
    record_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_record_skips_current_universe(record_db, capsys):
    lookup = MagicMock()
    lookup.scalar_one.return_value = True
    record_db.execute.return_value = lookup
    assert await cli.record(DAY, commit=True) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "already_recorded",
        "session_date": DAY.isoformat(),
        "definition_version": temperature.DEFINITION_VERSION,
    }
    record_db.execute.assert_awaited_once()
    assert record_db.execute.call_args.args[1] == {
        "session_date": DAY,
        "definition_version": temperature.DEFINITION_VERSION,
    }
    record_db.commit.assert_not_awaited()


def test_retry_window_extends_past_official_fallback_timeout():
    dagu = Path(__file__).resolve().parents[3] / "deploy/dagu"
    official = yaml.safe_load(
        (dagu / "at-krx-official-daily/at-krx-official-daily.yaml").read_text()
    )
    recorder = yaml.safe_load(
        (dagu / "at-kr-market-temperature/at-kr-market-temperature.yaml").read_text()
    )

    def schedule_second(schedule):
        _, minute, hour, *_ = schedule.split()
        return int(hour) * 3600 + int(minute) * 60

    fallback_finishes = (
        schedule_second(official["schedule"][-1]) + official["steps"][0]["timeout_sec"]
    )
    retry = recorder["steps"][0]["retry_policy"]
    last_retry = (
        schedule_second(recorder["schedule"][0])
        + retry["limit"] * retry["interval_sec"]
    )
    assert fallback_finishes < last_retry < 24 * 3600
