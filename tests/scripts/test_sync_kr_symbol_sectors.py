"""CLI and reconciliation contract for the KR sector bulk fill."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.kr_symbol_sectors import Industry
from scripts import sync_kr_symbol_sectors as cli

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_dry_run_reports_fetch_counts_without_opening_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class FakeClient:
        async def fetch_sector_map(self):
            return [Industry(no=330, name="생명보험", total_count=2)], {
                "032830": "생명보험",
                "085620": "생명보험",
            }

    class NoDatabase:
        def __call__(self):
            raise AssertionError("dry-run opened a database session")

    monkeypatch.setattr(cli, "NaverKRSectorClient", FakeClient)
    monkeypatch.setattr("app.core.db.AsyncSessionLocal", NoDatabase(), raising=False)
    assert await cli.run(SimpleNamespace(commit=False, dry_run=True)) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "dry-run"
    assert summary["industries"] == 1
    assert summary["members"] == 2
    assert summary["mapped_members"] is None
    assert summary["active_kr_universe"] is None
    assert summary["changed_assignments"] is None
    assert summary["outside_universe"] is None
    assert summary["database"] == "not_opened"


@pytest.mark.asyncio
async def test_reconciliation_reuses_industry_key_and_counts_reassignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import kr_symbol_sectors_sync as sync

    class Result:
        def all(self):
            return [
                ("032830", "naver_upjong", "331"),
                ("085620", "naver_upjong", "330"),
            ]

    class Session:
        async def execute(self, _statement):
            return Result()

    calls: list[tuple[Any, ...]] = []

    async def active(_session):
        return ["032830", "085620", "000660"]

    monkeypatch.setattr(sync, "load_active_common_stock_symbols", active)
    plan = await sync.plan_kr_symbol_sectors_sync(
        Session(),
        industries_count=1,
        members={
            "032830": Industry(no=330, name="생명보험", total_count=2),
            "085620": Industry(no=330, name="생명보험", total_count=2),
            "999999": Industry(no=330, name="생명보험", total_count=2),
        },
    )

    async def get_or_create(_session, **kwargs):
        calls.append(
            ("sector", kwargs["source"], kwargs["source_key"], kwargs["name_kr"])
        )
        # Simulate reuse of the row already stored under the lazy-fill key.
        assert kwargs["source_key"] == "330"
        assert kwargs["name_kr"] == "생명보험"
        return 17

    async def assign(_session, **kwargs):
        calls.append(("assign", kwargs["symbol"], kwargs["sector_id"]))

    monkeypatch.setattr(sync, "get_or_create_sector", get_or_create)
    monkeypatch.setattr(sync, "assign_symbol_sector", assign)
    await sync.apply_kr_symbol_sectors_sync(Session(), plan=plan)

    assert calls == [
        ("sector", "naver_upjong", "330", "생명보험"),
        ("assign", "032830", 17),
    ]
    assert plan.summary == {
        "industries": 1,
        "members": 3,
        "mapped_members": 2,
        "active_kr_universe": 3,
        "coverage_pct": 66.67,
        "outside_universe": 1,
        "changed_assignments": 1,
        "unmapped_active_symbols": 1,
    }


@pytest.mark.asyncio
async def test_commit_prints_full_summary_before_first_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import kr_symbol_sectors_sync as sync

    events: list[str] = []
    printed: list[dict[str, Any]] = []

    class Session:
        async def __aenter__(self):
            events.append("session_open")
            return self

        async def __aexit__(self, *_args):
            events.append("session_close")

        async def commit(self):
            events.append("commit")

        async def rollback(self):
            events.append("rollback")

    class FakeClient:
        async def fetch_sector_map(self):
            return [Industry(no=330, name="생명보험", total_count=2)], {
                "032830": Industry(no=330, name="생명보험", total_count=2)
            }

    async def plan(_session, **_kwargs):
        events.append("plan")
        return SimpleNamespace(
            summary={
                "industries": 1,
                "members": 1,
                "mapped_members": 1,
                "active_kr_universe": 3,
                "coverage_pct": 33.33,
                "outside_universe": 0,
                "changed_assignments": 1,
                "unmapped_active_symbols": 2,
            },
            members={"032830": "생명보험"},
            changed_symbols=("032830",),
        )

    async def apply(_session, **_kwargs):
        events.append("write")

    monkeypatch.setattr(cli, "NaverKRSectorClient", FakeClient)
    monkeypatch.setattr("app.core.db.AsyncSessionLocal", Session, raising=False)
    monkeypatch.setattr(sync, "plan_kr_symbol_sectors_sync", plan)
    monkeypatch.setattr(sync, "apply_kr_symbol_sectors_sync", apply)

    def capture_print(value: str) -> None:
        printed.append(json.loads(value))
        events.append("summary")

    monkeypatch.setattr(cli, "print", capture_print, raising=False)
    assert await cli.run(SimpleNamespace(commit=True, dry_run=False)) == 0

    assert events == [
        "session_open",
        "plan",
        "summary",
        "write",
        "commit",
        "session_close",
        "summary",
    ]
    assert printed[0]["phase"] == "prewrite"
    assert printed[0]["mapped_members"] == 1
    assert printed[0]["active_kr_universe"] == 3
    assert printed[0]["changed_assignments"] == 1
    assert printed[0]["outside_universe"] == 0
    assert printed[1] == {"mode": "commit", "phase": "committed"}
