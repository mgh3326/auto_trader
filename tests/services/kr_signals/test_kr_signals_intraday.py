from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.kr_signals.intraday import volume_outcome

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, ("hit", "breakout", None)),
        ({"close": Decimal(90)}, ("hit", "surge", None)),
        ({"volume": Decimal(179)}, ("no_signal", None, None)),
        ({"complete": False}, ("not_evaluable", None, "incomplete_session_coverage")),
        ({"sessions": 19}, ("not_evaluable", None, "insufficient_history")),
        ({"time_utc": None}, ("not_evaluable", None, "missing_session_bar")),
    ],
)
def test_provisional_volume_outcomes(changes, expected):
    sample = {
        "time_utc": datetime(2026, 12, 8, 1, tzinfo=UTC),
        "sessions": 20,
        "complete": True,
        "avg_volume": Decimal(100),
        "volume": Decimal(180),
        "high": Decimal(100),
        "close": Decimal(98),
        "prior_high": Decimal(99),
    }
    assert volume_outcome(SimpleNamespace(**(sample | changes))) == expected


def test_provisional_downgrade_locks_and_refuses_recorded_rows(monkeypatch):
    from pathlib import Path
    from runpy import run_path

    migration = Path(__file__).resolve().parents[3] / "alembic/versions"
    downgrade = run_path(str(migration / "20261209_hk8601_kr_intraday.py"))["downgrade"]
    commands = []

    def contains_rows(statement):
        assert commands == [
            "LOCK TABLE research.kr_signal_provisional IN ACCESS EXCLUSIVE MODE"
        ]
        assert "SELECT EXISTS" in str(statement)
        return True

    from alembic import op

    monkeypatch.setattr(
        op,
        "get_bind",
        lambda: SimpleNamespace(
            execute=lambda statement: commands.append(str(statement)),
            scalar=contains_rows,
        ),
    )
    monkeypatch.setattr(op, "execute", lambda statement: pytest.fail(str(statement)))
    with pytest.raises(RuntimeError, match="contains records"):
        downgrade()


@pytest.mark.asyncio
async def test_commit_retry_reports_planned_hits_and_zero_insertions(
    monkeypatch, capsys
):
    import json
    from unittest.mock import AsyncMock

    from app.core import db
    from scripts import kr_signals

    context = AsyncMock()
    monkeypatch.setattr(db, "AsyncSessionLocal", lambda: context)
    monkeypatch.setattr(
        kr_signals,
        "plan_intraday",
        AsyncMock(return_value=[{"venue": "KRX", "stage": "surge"}]),
    )
    monkeypatch.setattr(kr_signals, "ensure_definitions", AsyncMock())
    monkeypatch.setattr(kr_signals, "insert_provisional", AsyncMock(return_value=0))
    assert (
        await kr_signals._run_provisional(
            datetime(2026, 12, 8, 1, tzinfo=UTC), commit=True
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["planned_counts"] == {"KRX.surge": 1}
    assert summary["rows_inserted"] == 0
    assert summary["rows_already_captured"] == 1
