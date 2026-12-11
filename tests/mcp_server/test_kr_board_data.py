"""hk 8747 Korean board MCP tool contracts."""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.mcp_server.tooling import kr_board_data

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_market_snapshot_keeps_exact_decimals_and_unknown_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def snapshot(*, stored_only: bool, limit: int) -> dict:
        assert stored_only is True
        assert limit == 7
        return {
            "market_cap": Decimal("123456789012.3400"),
            "unknown_value": None,
            "published_at": datetime(2026, 12, 10, 6, 30, tzinfo=UTC),
        }

    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_TOKEN", "set")
    monkeypatch.setattr(kr_board_data, "get_snapshot", snapshot)
    result = await kr_board_data.get_kr_market_snapshot(limit=7, stored_only=True)
    assert result["market_cap"] == "123456789012.3400"
    assert result["unknown_value"] is None
    assert result["unknown_reasons"] == {
        "data.unknown_value": "source_value_unknown",
        "metadata.session_date": "source_value_unknown",
        "metadata.cutoff": "source_value_unknown",
        "metadata.computed_at": "source_has_published_at_only",
    }
    assert result["session_date"] is None
    assert result["cutoff"] is None
    assert result["computed_at"] is None
    assert result["published_at"] == "2026-12-10T06:30:00+00:00"
    assert (
        result["unknown_reasons"]["metadata.computed_at"]
        == "source_has_published_at_only"
    )


def test_wire_preserves_date_decimal_and_timezone() -> None:
    value = kr_board_data._wire(
        {
            "amount": Decimal("0.000000000000000001"),
            "day": date(2026, 12, 11),
            "as_of": datetime(2026, 12, 11, 1, 2, tzinfo=UTC),
        }
    )
    assert value == {
        "amount": "0.000000000000000001",
        "day": "2026-12-11",
        "as_of": "2026-12-11T01:02:00+00:00",
    }


@pytest.mark.asyncio
async def test_grades_compute_uses_existing_on_demand_producer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_date = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)
    run_id = uuid4()
    seen: dict[str, object] = {}
    started = asyncio.Event()
    release = asyncio.Event()

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "set")
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.previous_trading_session",
        lambda market, day: date(2026, 12, 10),
    )
    monkeypatch.setattr(
        kr_board_data, "session_cutoff", lambda day, now, override: override
    )
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.next_trading_session",
        lambda market, day: date(2026, 12, 11),
    )
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.regular_session_bounds",
        lambda market, day: (
            datetime(2026, 12, 11, 0, 30, tzinfo=UTC),
            datetime(2026, 12, 11, 6, 30, tzinfo=UTC),
        ),
    )

    async def register(db: object, runs: list[object]) -> list[dict]:
        seen["producer"] = runs[0].producer
        return [{"run_id": str(run_id), "attempt": 1, "status": "pending"}]

    async def process(runs: list[object], latest: date) -> None:
        seen["processed_producer"] = runs[0].producer
        seen["latest"] = latest
        started.set()
        await release.wait()

    monkeypatch.setattr(kr_board_data.kr_on_demand, "register", register)
    monkeypatch.setattr(kr_board_data.kr_on_demand, "process", process)

    result = await kr_board_data.get_kr_grades(session_date, compute=True)
    await asyncio.wait_for(started.wait(), timeout=0.1)
    assert result["run"]["run_id"] == str(run_id)
    assert result["run"]["status"] == "pending"
    assert result["computed_at"] is None
    assert result["unknown_reasons"]["metadata.computed_at"] == "source_value_unknown"
    assert seen == {
        "producer": kr_board_data.kr_on_demand.GRADES,
        "processed_producer": kr_board_data.kr_on_demand.GRADES,
        "latest": session_date,
    }
    assert result["session_date"] == "2026-12-10"
    assert result["cutoff"] == cutoff.isoformat()
    release.set()
    if kr_board_data._BACKGROUND_TASKS:
        await asyncio.gather(*kr_board_data._BACKGROUND_TASKS)


@pytest.mark.asyncio
async def test_screener_returns_durable_receipt_before_compute_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_date = date(2026, 12, 10)
    run_id = uuid4()
    started = asyncio.Event()
    release = asyncio.Event()

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "set")
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.previous_trading_session",
        lambda market, day: session_date,
    )
    monkeypatch.setattr(
        kr_board_data,
        "session_cutoff",
        lambda day, now, override: override,
    )
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.next_trading_session",
        lambda market, day: date(2026, 12, 11),
    )
    stable_cutoff = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.regular_session_bounds",
        lambda market, day: (
            stable_cutoff,
            datetime(2026, 12, 11, 6, 30, tzinfo=UTC),
        ),
    )
    registered_cutoffs: list[datetime | None] = []
    registered_ids: list[object] = []
    processed_cutoffs: list[datetime | None] = []

    async def register(db: object, runs: list[object]) -> list[dict]:
        registered_cutoffs.append(runs[0].cutoff)
        registered_ids.append(runs[0].id)
        return [
            {
                "run_id": str(run_id),
                "attempt": 1,
                "status": "pending",
                "producer": runs[0].producer,
            }
        ]

    async def process(runs: list[object], latest: date) -> None:
        processed_cutoffs.append(runs[0].cutoff)
        started.set()
        await release.wait()

    monkeypatch.setattr(kr_board_data.kr_on_demand, "register", register)
    monkeypatch.setattr(kr_board_data.kr_on_demand, "process", process)

    result = await asyncio.wait_for(
        kr_board_data.run_kr_screener(next(iter(kr_board_data.PRESETS)), session_date),
        timeout=0.1,
    )
    await asyncio.wait_for(started.wait(), timeout=0.1)
    assert result["runs"][0]["run_id"] == str(run_id)
    assert result["runs"][0]["status"] == "pending"
    assert result["cutoff"] == stable_cutoff.isoformat()

    retried = await asyncio.wait_for(
        kr_board_data.run_kr_screener(next(iter(kr_board_data.PRESETS)), session_date),
        timeout=0.1,
    )
    await asyncio.sleep(0)
    assert retried["runs"][0]["run_id"] == str(run_id)
    assert registered_cutoffs == [stable_cutoff, stable_cutoff]
    assert registered_ids[0] == registered_ids[1]
    assert processed_cutoffs == [stable_cutoff, stable_cutoff]
    release.set()
    if kr_board_data._BACKGROUND_TASKS:
        await asyncio.gather(*kr_board_data._BACKGROUND_TASKS)


def test_default_session_cutoff_is_stable_and_uses_next_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_date = date(2026, 12, 10)
    stable_cutoff = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.next_trading_session",
        lambda market, day: date(2026, 12, 11),
    )
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.regular_session_bounds",
        lambda market, day: (
            stable_cutoff,
            datetime(2026, 12, 11, 6, 30, tzinfo=UTC),
        ),
    )
    monkeypatch.setattr(
        kr_board_data, "session_cutoff", lambda day, now, override: override
    )

    first = kr_board_data._stable_session_cutoff(
        session_date, datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
    )
    second = kr_board_data._stable_session_cutoff(
        session_date, datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
    )
    assert first == second == stable_cutoff


@pytest.mark.asyncio
async def test_disabled_feature_gates_precede_snapshot_and_database_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden_snapshot(**kwargs: object) -> None:
        raise AssertionError("snapshot fetch must remain gated")

    monkeypatch.setattr(
        kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", False
    )
    monkeypatch.setattr(kr_board_data, "get_snapshot", forbidden_snapshot)
    snapshot = await kr_board_data.get_kr_market_snapshot()
    assert snapshot["reason"] == "research_minutes_ingest_disabled"

    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", False)
    screener = await kr_board_data.run_kr_screener("all")
    grades = await kr_board_data.get_kr_grades(date(2026, 12, 10), compute=True)
    assert screener["reason"] == "candidate_scoring_disabled"
    assert grades["reason"] == "candidate_scoring_disabled"


@pytest.mark.asyncio
async def test_grade_read_selects_the_exact_stored_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_id = uuid4()
    session_date = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    computed_at = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
    seen: list[object] = []

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> None:
            return None

    async def read_by_id(db: object, run_id: object) -> dict:
        seen.append(run_id)
        return {
            "id": selected_id,
            "session_date": session_date,
            "cutoff": cutoff,
            "computed_at": computed_at,
            "rows": [{"symbol": "005930"}],
        }

    async def freshness(db: object, day: date) -> dict:
        return {}

    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "set")
    monkeypatch.setattr(kr_board_data, "read_grade_run_by_id", read_by_id)
    monkeypatch.setattr(kr_board_data, "read_input_freshness", freshness)

    result = await kr_board_data.get_kr_grades(session_date, stored_run_id=selected_id)
    assert seen == [selected_id]
    assert result["run"]["rows"] == [{"symbol": "005930"}]
    assert result["cutoff"] == "2026-12-10T06:30:00+00:00"
    assert result["computed_at"] == "2026-12-10T07:00:00+00:00"


def test_tooling_module_does_not_import_broker_or_order_modules() -> None:
    path = Path(kr_board_data.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
    blocked = sorted(
        name
        for name in imports
        if name.startswith("app.services.brokers")
        or ".order" in name
        or "order_execution" in name
    )
    assert blocked == []
