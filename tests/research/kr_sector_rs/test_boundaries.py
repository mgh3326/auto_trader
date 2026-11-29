from __future__ import annotations

import asyncio
import sys
from datetime import UTC, date, datetime, time
from types import SimpleNamespace

import pytest

from research.kr_sector_rs.cli import check_registration, main
from research.kr_sector_rs.data import (
    ReadOnlyViolation,
    _in_window_only,
    assert_select,
)
from research.kr_sector_rs.engine import StudyInputs, run_study
from research.kr_sector_rs.spec import DESIGN_END, DESIGN_START


def test_preregistration_matches_registry_and_keeps_k_zero():
    assert len(check_registration()) == 64


def test_dry_run_prints_plan_without_opening_database(capsys):
    assert main(["--window", "design", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert '"window_kind": "design_only_no_verdict"' in output
    assert '"sealed_2025_plus_read": false' in output
    assert "READ ONLY" in output


def test_reader_rejects_any_window_other_than_registered_2024_design():
    _in_window_only(DESIGN_START, DESIGN_END)
    with pytest.raises(ValueError, match="2024 design window"):
        _in_window_only(date(2025, 1, 2), date(2025, 12, 31))


def test_design_query_and_session_scope_do_not_extend_into_sealed_year():
    from research.kr_sector_rs.data import _read_scope

    _, hi_exclusive, sessions = _read_scope(
        DESIGN_START, DESIGN_END, lambda market, day: day.weekday() < 5
    )
    assert hi_exclusive == date(2025, 1, 1)
    assert max(sessions) <= DESIGN_END


def test_null_traded_value_is_preserved_as_unknown():
    from research.kr_sector_rs.data import _as_minute_bar

    row = (
        date(2024, 6, 3),
        "005930",
        time(9, 0),
        "100",
        "101",
        "99",
        "100",
        "1",
        None,
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert _as_minute_bar(row).value is None


def test_no_sector_history_marks_whole_study_unavailable_not_empty_arms():
    day = date(2024, 6, 3)
    study = run_study(
        StudyInputs(
            sessions=(day,),
            sessions_with_next=(day,),
            daily_bars=(),
            assignments=(),
            minute_bars=(),
        )
    )
    assert study["status"] == "sector_features_unavailable"
    assert study["legs"] == {}


def test_database_boundary_accepts_only_one_select():
    assert_select("SELECT symbol FROM public.kr_symbol_universe")
    for sql in (
        "UPDATE public.kr_symbol_universe SET is_active = false",
        "SELECT symbol FROM public.kr_symbol_universe; DELETE FROM public.kr_symbol_universe",
        "SELECT nextval('some_sequence')",
    ):
        with pytest.raises(ReadOnlyViolation):
            assert_select(sql)


def test_design_loader_never_queries_or_creates_sessions_after_2024(monkeypatch):
    from research.kr_sector_rs.data import load_inputs

    class FakeResult:
        def fetchall(self):
            return []

    class FakeSession:
        def __init__(self):
            self.calls = []

        async def execute(self, statement, params=None):
            self.calls.append((str(statement), params or {}))
            return FakeResult()

        async def rollback(self):
            return None

    session = FakeSession()

    class FakeContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    fake_db = SimpleNamespace(AsyncSessionLocal=FakeContext)
    monkeypatch.setitem(sys.modules, "app.core.db", fake_db)
    loaded = asyncio.run(
        load_inputs(
            DESIGN_START,
            DESIGN_END,
            lambda market, day: day.weekday() < 5,
        )
    )
    minute_query = next(
        params
        for statement, params in session.calls
        if "FROM research.kr_candles_1m" in statement
    )
    assert minute_query["hi"] == date(2025, 1, 1)
    assert max(loaded.study.sessions_with_next) <= DESIGN_END
