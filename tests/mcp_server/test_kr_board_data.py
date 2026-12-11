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
        "app.services.market_events.session_calendar.is_trading_session",
        lambda market, day: True,
    )
    monkeypatch.setattr(
        kr_board_data, "session_cutoff", lambda day, now, override: cutoff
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
    stable_cutoff = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.is_trading_session",
        lambda market, day: True,
    )
    monkeypatch.setattr(
        kr_board_data, "session_cutoff", lambda day, now, override: stable_cutoff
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


class _Db:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *args: object) -> None:
        return None


def _enable_candidate_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", _Db)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "set")


@pytest.mark.asyncio
async def test_default_cutoff_is_never_later_than_now_and_resent_cutoff_redrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real ``session_cutoff`` rule: Saturday gets ``now``, not Monday's open."""
    saturday = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    monday_open = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    clock = [saturday]
    registered: list[tuple[datetime, object]] = []
    processed: list[datetime] = []
    _enable_candidate_gate(monkeypatch)
    monkeypatch.setattr(kr_board_data, "_now", lambda: clock[0])

    async def register(db: object, runs: list[object]) -> list[dict]:
        registered.append((runs[0].cutoff, runs[0].id))
        return [{"run_id": "r1", "attempt": 1, "status": "pending"}]

    async def process(runs: list[object], latest: date) -> None:
        processed.append(runs[0].cutoff)

    monkeypatch.setattr(kr_board_data.kr_on_demand, "register", register)
    monkeypatch.setattr(kr_board_data.kr_on_demand, "process", process)
    preset = next(iter(kr_board_data.PRESETS))

    first = await kr_board_data.run_kr_screener(preset, date(2026, 12, 11))
    resolved = datetime.fromisoformat(first["cutoff"])
    assert resolved == saturday < monday_open

    clock[0] = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
    second = await kr_board_data.run_kr_screener(
        preset, date(2026, 12, 11), cutoff=resolved
    )
    await asyncio.gather(*kr_board_data._BACKGROUND_TASKS)
    assert datetime.fromisoformat(second["cutoff"]) == resolved
    assert [cutoff for cutoff, _ in registered] == [resolved, resolved]
    assert registered[0][1] == registered[1][1]
    assert processed == [resolved, resolved]


@pytest.mark.asyncio
async def test_non_session_and_future_cutoff_are_refused_like_the_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_candidate_gate(monkeypatch)
    monkeypatch.setattr(
        kr_board_data, "_now", lambda: datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    )

    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("refused requests must not register")

    monkeypatch.setattr(kr_board_data.kr_on_demand, "register", forbidden)
    preset = next(iter(kr_board_data.PRESETS))

    weekend = await kr_board_data.run_kr_screener(preset, date(2026, 12, 12))
    assert weekend["reason"] == "not_settled_session"
    future = await kr_board_data.run_kr_screener(
        preset,
        date(2026, 12, 11),
        cutoff=datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
    )
    assert future["status"] == "not_computable"
    assert "no later than now" in future["reason"]
    grades = await kr_board_data.get_kr_grades(
        date(2026, 12, 11),
        compute=True,
        cutoff=datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
    )
    assert grades["status"] == "not_computable"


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


def _publication(run_id: object, day: date, cutoff: datetime) -> dict:
    return {
        "id": run_id,
        "session_date": day,
        "cutoff": cutoff,
        "computed_at": datetime(2026, 12, 10, 7, 0, tzinfo=UTC),
        "rows": [{"symbol": "005930"}],
    }


@pytest.mark.asyncio
async def test_grade_read_describes_the_selected_publication_not_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_id = uuid4()
    selected_day = date(2026, 12, 9)
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    freshness_args: list[tuple[date, datetime | None]] = []

    async def read_by_id(db: object, run_id: object) -> dict:
        assert run_id == selected_id
        return _publication(selected_id, selected_day, cutoff)

    async def freshness(db: object, day: date, at: datetime | None = None) -> dict:
        freshness_args.append((day, at))
        return {}

    _enable_candidate_gate(monkeypatch)
    monkeypatch.setattr(kr_board_data, "read_grade_run_by_id", read_by_id)
    monkeypatch.setattr(kr_board_data, "read_input_freshness", freshness)

    result = await kr_board_data.get_kr_grades(
        date(2026, 12, 10), stored_run_id=selected_id
    )
    assert freshness_args == [(selected_day, cutoff)]
    assert result["session_date"] == "2026-12-09"
    assert result["cutoff"] == "2026-12-10T06:30:00+00:00"
    assert result["computed_at"] == "2026-12-10T07:00:00+00:00"
    assert result["run"]["rows"] == [{"symbol": "005930"}]
    assert (
        result["unknown_reasons"]["metadata.session_date"]
        == "selected_publication_date"
    )


@pytest.mark.asyncio
async def test_grade_read_with_cutoff_selects_exact_publication_or_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 12, 10)
    wanted = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    run_id = uuid4()
    seen: list[tuple[date, datetime]] = []

    async def by_cutoff(db: object, d: date, c: datetime) -> dict | None:
        seen.append((d, c))
        return _publication(run_id, d, c) if c == wanted else None

    async def newest_forbidden(db: object, d: date) -> None:
        raise AssertionError("a cutoff read must never fall back to the newest run")

    async def freshness(db: object, d: date, at: datetime | None = None) -> dict:
        return {"cutoff": at}

    _enable_candidate_gate(monkeypatch)
    monkeypatch.setattr(kr_board_data, "read_grade_run_by_cutoff", by_cutoff)
    monkeypatch.setattr(kr_board_data, "read_grade_run", newest_forbidden)
    monkeypatch.setattr(kr_board_data, "read_input_freshness", freshness)

    hit = await kr_board_data.get_kr_grades(day, cutoff=wanted)
    assert hit["run"]["id"] == str(run_id)
    assert hit["cutoff"] == wanted.isoformat()
    other = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
    miss = await kr_board_data.get_kr_grades(day, cutoff=other)
    assert miss["run"] is None
    assert miss["reason"] == "no_publication_for_cutoff"
    assert miss["cutoff"] is None
    assert seen == [(day, wanted), (day, other)]


@pytest.mark.asyncio
async def test_grade_cutoff_query_uses_the_find_grade_summary_predicate() -> None:
    from app.services.kr_screener import store

    captured: dict[str, object] = {}

    class Result:
        def mappings(self) -> Result:
            return self

        def one_or_none(self) -> None:
            return None

    class Db:
        async def execute(self, statement: object, params: dict) -> Result:
            captured["sql"] = str(statement)
            captured["params"] = params
            return Result()

    day = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    assert await store.read_grade_run_by_cutoff(Db(), day, cutoff) is None  # type: ignore[arg-type]
    assert captured["params"] == {
        "version": store.DEFINITION_VERSION,
        "day": day,
        "cutoff": cutoff,
    }
    sql = " ".join(str(captured["sql"]).split())
    assert "definition_version = :version AND session_date = :day" in sql
    assert "AND cutoff = :cutoff" in sql


@pytest.mark.parametrize(
    ("flag", "token", "expected"),
    [
        (True, "", set()),
        (True, "set", {"get_kr_screener_presets"}),
        (False, "set", set()),
    ],
)
def test_candidate_tools_register_only_when_call_time_gate_passes(
    monkeypatch: pytest.MonkeyPatch, flag: bool, token: str, expected: set[str]
) -> None:
    from tests._mcp_tooling_support import DummyMCP

    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", flag)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", token)
    monkeypatch.setattr(
        kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", False
    )
    mcp = DummyMCP()
    kr_board_data.register_kr_board_data_tools(mcp)
    registered = set(mcp.tools) - {"get_sector_strength"}
    if expected:
        assert expected <= registered
        assert registered == kr_board_data.KR_BOARD_CANDIDATE_TOOL_NAMES
    else:
        assert registered == set()


def test_snapshot_tool_registers_only_with_flag_and_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests._mcp_tooling_support import DummyMCP

    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", False)
    for flag, token, present in [(True, "", False), (True, "set", True)]:
        monkeypatch.setattr(
            kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", flag
        )
        monkeypatch.setattr(
            kr_board_data.settings, "RESEARCH_MINUTES_INGEST_TOKEN", token
        )
        mcp = DummyMCP()
        kr_board_data.register_kr_board_data_tools(mcp)
        assert ("get_kr_market_snapshot" in mcp.tools) is present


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
