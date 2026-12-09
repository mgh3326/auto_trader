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


def test_expected_ntx_minutes_use_csat_trading_windows():
    from datetime import date, time

    from app.core.timezone import KST
    from app.services.kr_signals.intraday import expected_minutes

    day = date(2026, 11, 19)
    columns = expected_minutes(
        {"NTX": [day]}, datetime.combine(day, time(17), tzinfo=KST)
    )
    minutes = [minute.astimezone(KST).time() for minute in columns["expected_times"]]
    assert minutes == [
        time(hour, minute)
        for hour, start, stop in [
            (10, 0, 60),
            (11, 0, 60),
            (12, 0, 60),
            (13, 0, 60),
            (14, 0, 60),
            (15, 0, 60),
            (16, 0, 20),
            (16, 40, 60),
        ]
        for minute in range(start, stop)
    ]


@pytest.mark.parametrize(
    ("day_text", "last_clock"),
    [("2026-12-08", "15:19"), ("2026-11-19", "16:19")],
)
def test_expected_krx_minutes_end_before_closing_auction(day_text, last_clock):
    from datetime import date, time

    from app.core.timezone import KST
    from app.services.kr_signals.intraday import expected_minutes

    day = date.fromisoformat(day_text)
    columns = expected_minutes(
        {"KRX": [day]}, datetime.combine(day, time(17), tzinfo=KST)
    )
    minutes = [
        minute.astimezone(KST).time()
        for minute, venue in zip(
            columns["expected_times"], columns["expected_venues"], strict=True
        )
        if venue == "KRX"
    ]
    assert len(minutes) == 380
    assert max(minutes) == time.fromisoformat(last_clock)


@pytest.mark.asyncio
async def test_normal_open_replaces_delayed_historical_session(monkeypatch):
    from datetime import date, timedelta
    from unittest.mock import AsyncMock

    from app.core.timezone import KST
    from app.services.kr_signals import intraday
    from app.services.market_events.session_calendar import trading_sessions_in_range

    target = date(2026, 12, 8)
    shifted = date(2026, 11, 19)
    sessions = trading_sessions_in_range("kr", target - timedelta(days=60), target)
    monkeypatch.setattr(intraday, "trading_sessions_in_range", lambda *_: sessions)
    session = AsyncMock()
    session.execute.return_value = [
        SimpleNamespace(
            time_utc=None,
            retrieved_at=None,
            symbol="005930",
            venue=venue,
        )
        for venue in ("KRX", "NTX")
    ]
    rows = await intraday.plan_intraday(session, datetime(2026, 12, 8, 10, tzinfo=KST))
    _, bindings = session.execute.call_args.args
    assert shifted not in bindings["days"]
    assert sessions[-22] in bindings["days"]
    assert len(bindings["days"]) == 21
    assert [row["baseline_exclusions"] for row in rows] == [
        [{"date": "2026-11-19", "reason": "different_open_time"}],
        [{"date": "2026-11-19", "reason": "different_open_time"}],
    ]
    assert all(row["reason"] == "missing_session_bar" for row in rows)
