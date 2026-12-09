import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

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


def row(symbol, *, has_bar, documented=False):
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
    )


@pytest.mark.asyncio
async def test_commit_waits_for_all_symbols(record_db, capsys):
    record_db.execute.return_value = [
        row("early", has_bar=True),
        row("late", has_bar=False),
    ]
    assert await cli.record(DAY, commit=True) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "collection_incomplete"
    record_db.execute.assert_awaited_once()
    record_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_receipt_contains_only_persisted_identity(record_db, capsys):
    insert_result = MagicMock()
    insert_result.scalar_one_or_none.return_value = None
    record_db.execute.side_effect = [
        [row("early", has_bar=True), row("no-bar", has_bar=False, documented=True)],
        insert_result,
    ]
    assert await cli.record(DAY, commit=True) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "already_recorded",
        "session_date": DAY.isoformat(),
        "definition_version": temperature.DEFINITION_VERSION,
    }
