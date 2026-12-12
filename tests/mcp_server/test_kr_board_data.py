"""hk 8747 Korean board MCP tool contracts."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel

from app.mcp_server.tooling import kr_board_data
from app.services.kr_screener import store as kr_screener_store

pytestmark = pytest.mark.unit


class _SessionContext:
    def __init__(self, db: object | None = None) -> None:
        self.db = db if db is not None else object()

    async def __aenter__(self) -> object:
        return self.db

    async def __aexit__(self, *args: object) -> None:
        return None


def _enable_candidate_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "set")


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


@pytest.mark.asyncio
async def test_market_snapshot_uses_source_computation_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published_at = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    computed_at = datetime(2026, 12, 10, 6, 31, tzinfo=UTC)
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_TOKEN", "set")

    async def snapshot(*, stored_only: bool, limit: int) -> dict:
        return {"published_at": published_at, "computed_at": computed_at}

    monkeypatch.setattr(kr_board_data, "get_snapshot", snapshot)
    result = await kr_board_data.get_kr_market_snapshot(stored_only=True)
    assert result["computed_at"] == computed_at.isoformat()
    assert result["published_at"] == published_at.isoformat()
    assert "metadata.computed_at" not in result["unknown_reasons"]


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


def test_wire_handles_pydantic_models_and_dataclasses() -> None:
    class Payload(BaseModel):
        amount: Decimal

    @dataclass
    class Row:
        symbol: str

    assert kr_board_data._wire(Payload(amount=Decimal("1.250"))) == {"amount": "1.250"}
    assert kr_board_data._wire(Row(symbol="BRK.B")) == {"symbol": "BRK.B"}


def test_response_reports_nested_unknowns_and_metadata() -> None:
    result = kr_board_data._response(
        [None, {"value": None}],
        session_date=date(2026, 12, 10),
        cutoff=datetime(2026, 12, 10, 6, 30, tzinfo=UTC),
        computed_at=datetime(2026, 12, 10, 7, 0, tzinfo=UTC),
    )
    assert result["data"] == [None, {"value": None}]
    assert result["unknown_reasons"] == {
        "data[0]": "source_value_unknown",
        "data[1].value": "source_value_unknown",
    }


@pytest.mark.asyncio
async def test_grades_latest_read_uses_stored_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_candidate_tools(monkeypatch)
    day = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)
    computed_at = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", _SessionContext)

    async def latest_run(db: object, session_date: date) -> dict:
        return {
            "id": uuid4(),
            "session_date": session_date,
            "cutoff": cutoff,
            "computed_at": computed_at,
        }

    async def freshness(
        db: object, session_date: date, cutoff: datetime | None = None
    ) -> dict:
        return {"source": "stored"}

    monkeypatch.setattr(kr_board_data, "read_grade_run", latest_run)
    monkeypatch.setattr(kr_board_data, "read_input_freshness", freshness)
    latest = await kr_board_data.get_kr_grades(day)
    assert latest["cutoff"] == cutoff.isoformat()
    assert latest["computed_at"] == computed_at.isoformat()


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
    grades = await kr_board_data.get_kr_grades(date(2026, 12, 10))
    status = await kr_board_data.get_kr_screener_run(run_id=uuid4())
    temperature = await kr_board_data.get_kr_market_temperature(
        date(2026, 12, 10), date(2026, 12, 11)
    )
    rating = await kr_board_data.get_technical_rating("kr", date(2026, 12, 10))
    signals = await kr_board_data.get_kr_signals(date(2026, 12, 10))
    assert grades["reason"] == "candidate_scoring_disabled"
    assert status["reason"] == "candidate_scoring_disabled"
    assert temperature["reason"] == "candidate_scoring_disabled"
    assert rating["reason"] == "candidate_scoring_disabled"
    assert signals["reason"] == "candidate_scoring_disabled"

    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "")
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_TOKEN", "")
    screener_token = await kr_board_data.get_kr_screener_presets()
    assert screener_token["reason"] == "candidate_scoring_read_token_unconfigured"

    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_TOKEN", "")
    snapshot_token = await kr_board_data.get_kr_market_snapshot()
    assert snapshot_token["reason"] == "research_minutes_ingest_token_unconfigured"


@pytest.mark.asyncio
async def test_screener_presets_and_temperature_validation_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_candidate_tools(monkeypatch)
    presets = await kr_board_data.get_kr_screener_presets()
    assert presets["schema_version"] == "kr-screener/v1"
    assert presets["presets"]

    invalid_range = await kr_board_data.get_kr_market_temperature(
        date(2026, 12, 11), date(2026, 12, 10)
    )
    assert invalid_range["reason"] == "invalid_date_range"


@pytest.mark.asyncio
async def test_grade_store_reads_rows_by_publication_id() -> None:
    run_id = uuid4()
    run = {"id": run_id, "row_count": 1}
    child_rows = [{"symbol": "005930"}]

    class Mappings:
        def __init__(self, values: list[dict] | dict | None) -> None:
            self.values = values

        def one_or_none(self):
            return self.values

        def __iter__(self):
            return iter(self.values or [])

    class Result:
        def __init__(self, values: list[dict] | dict | None) -> None:
            self.values = values

        def mappings(self) -> Mappings:
            return Mappings(self.values)

    class Db:
        def __init__(self) -> None:
            self.calls: list[tuple[object, dict]] = []

        async def execute(self, statement: object, params: dict) -> Result:
            self.calls.append((statement, params))
            if statement is kr_screener_store._READ_GRADE_RUN_BY_ID:
                return Result(run)
            return Result(child_rows)

    db = Db()
    result = await kr_screener_store.read_grade_run_by_id(db, run_id)
    assert result == {**run, "rows": child_rows}
    assert db.calls == [
        (kr_screener_store._READ_GRADE_RUN_BY_ID, {"run_id": run_id}),
        (kr_screener_store._READ_GRADE_ROWS, {"run_id": run_id}),
    ]


@pytest.mark.asyncio
async def test_store_grade_run_read_by_cutoff_uses_exact_publication_key() -> None:
    run_id = uuid4()
    day = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    run = {"id": run_id, "session_date": day, "cutoff": cutoff}
    child_rows = [{"symbol": "005930"}]

    class Mappings:
        def __init__(self, values: object) -> None:
            self.values = values

        def one_or_none(self) -> object:
            return self.values

        def __iter__(self):
            return iter(self.values)

    class Result:
        def __init__(self, values: object) -> None:
            self.values = values

        def mappings(self) -> Mappings:
            return Mappings(self.values)

    class Db:
        def __init__(self) -> None:
            self.calls: list[tuple[object, dict]] = []

        async def execute(self, statement: object, params: dict) -> Result:
            self.calls.append((statement, params))
            if statement is kr_screener_store._READ_GRADE_RUN_BY_CUTOFF:
                return Result(run)
            return Result(child_rows)

    db = Db()
    result = await kr_screener_store.read_grade_run_by_cutoff(db, day, cutoff)
    assert result == {**run, "rows": child_rows}
    assert db.calls == [
        (
            kr_screener_store._READ_GRADE_RUN_BY_CUTOFF,
            {
                "version": kr_screener_store.DEFINITION_VERSION,
                "day": day,
                "cutoff": cutoff,
            },
        ),
        (kr_screener_store._READ_GRADE_ROWS, {"run_id": run_id}),
    ]


@pytest.mark.asyncio
async def test_grade_read_selects_the_exact_stored_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_id = uuid4()
    session_date = date(2026, 12, 10)
    selected_date = date(2026, 12, 9)
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    computed_at = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
    seen: list[object] = []
    freshness_calls: list[tuple[date, datetime | None]] = []

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> None:
            return None

    async def read_by_id(db: object, run_id: object) -> dict:
        seen.append(run_id)
        return {
            "id": selected_id,
            "session_date": selected_date,
            "cutoff": cutoff,
            "computed_at": computed_at,
            "rows": [{"symbol": "005930"}],
        }

    async def freshness(
        db: object, day: date, selected_cutoff: datetime | None = None
    ) -> dict:
        freshness_calls.append((day, selected_cutoff))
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
    assert result["session_date"] == selected_date.isoformat()
    assert result["unknown_reasons"]["metadata.session_date"] == (
        "selected_publication_date"
    )
    assert freshness_calls == [(selected_date, cutoff)]


@pytest.mark.asyncio
async def test_grade_read_cutoff_returns_only_exact_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    calls: list[tuple[object, object]] = []

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> None:
            return None

    async def exact_read(db: object, requested_day: date, requested_cutoff: datetime):
        calls.append((requested_day, requested_cutoff))
        return None

    async def newest_read(db: object, requested_day: date):
        raise AssertionError("cutoff lookup must not fall back to newest")

    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", SessionContext)
    _enable_candidate_tools(monkeypatch)
    monkeypatch.setattr(kr_board_data, "read_grade_run_by_cutoff", exact_read)
    monkeypatch.setattr(kr_board_data, "read_grade_run", newest_read)
    monkeypatch.setattr(
        kr_board_data,
        "read_input_freshness",
        lambda db, requested_day, selected_cutoff=None: asyncio.sleep(0, result={}),
    )

    result = await kr_board_data.get_kr_grades(day, cutoff=cutoff)
    assert calls == [(day, cutoff)]
    assert result["run"] is None
    assert result["reason"] == "no_publication_for_cutoff"


@pytest.mark.asyncio
async def test_screener_result_read_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_candidate_tools(monkeypatch)
    run_id = uuid4()
    day = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)
    computed_at = datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", _SessionContext)

    async def receipts(db: object, ids: list[object]) -> dict:
        return {
            run_id: {
                "run_id": run_id,
                "status": "computed",
                "session_date": day,
                "cutoff": cutoff,
                "computed_at": computed_at,
            }
        }

    monkeypatch.setattr(kr_board_data.kr_on_demand, "read_receipts", receipts)
    receipt = await kr_board_data.get_kr_screener_run(run_id=run_id)
    assert receipt["computed_at"] == computed_at.isoformat()
    missing = await kr_board_data.get_kr_screener_run(run_id=uuid4())
    assert missing["reason"] == "run_not_found"
    invalid = await kr_board_data.get_kr_screener_run()
    assert invalid["reason"] == "preset_and_session_date_required"

    async def read_runs(db: object, preset: str, session_date: date) -> list[dict]:
        return [{"cutoff": cutoff, "computed_at": computed_at}]

    async def freshness(db: object, session_date: date) -> dict:
        return {}

    monkeypatch.setattr(kr_board_data, "read_runs", read_runs)
    monkeypatch.setattr(kr_board_data, "read_input_freshness", freshness)
    stored = await kr_board_data.get_kr_screener_run(
        preset=next(iter(kr_board_data.PRESETS)), session_date=day
    )
    assert stored["cutoff"] == cutoff.isoformat()
    assert stored["computed_at"] == computed_at.isoformat()


@pytest.mark.asyncio
async def test_temperature_and_technical_rating_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_candidate_tools(monkeypatch)
    day = date(2026, 12, 10)
    first = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    later = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
    cutoff = datetime(2026, 12, 10, 5, 30, tzinfo=UTC)
    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", _SessionContext)

    async def temperatures(db: object, start: date, end: date) -> list[dict]:
        return [
            {"computed_at": first, "input_basis_at": cutoff},
            {"computed_at": later, "input_basis_at": later},
        ]

    monkeypatch.setattr(
        kr_board_data.kr_market_temperature, "read_snapshots", temperatures
    )
    temperature = await kr_board_data.get_kr_market_temperature(day, day)
    assert temperature["computed_at"] == later.isoformat()
    assert temperature["cutoff"] == later.isoformat()

    seen_symbols: list[str | None] = []

    async def ratings(
        db: object, market: str, session_date: date, symbol: str | None
    ) -> list[dict]:
        seen_symbols.append(symbol)
        return [{"computed_at": later, "input_basis_at": cutoff}]

    monkeypatch.setattr(kr_board_data.technical_rating_store, "read_session", ratings)
    rating = await kr_board_data.get_technical_rating("kr", day, "BRK.B")
    assert seen_symbols == ["BRK.B"]
    assert rating["computed_at"] == later.isoformat()
    assert rating["cutoff"] == cutoff.isoformat()


@pytest.mark.asyncio
async def test_signal_and_sector_strength_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_candidate_tools(monkeypatch)
    day = date(2026, 12, 10)
    cutoff = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    computed_at = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
    invalid = await kr_board_data.get_kr_signals(day, stage="unknown")
    assert invalid["reason"] == "unknown_stage"

    class Db:
        async def execute(self, statement: object) -> None:
            return None

    monkeypatch.setattr(
        kr_board_data, "AsyncSessionLocal", lambda: _SessionContext(Db())
    )

    async def read_signals(db: object, session_date: date, **kwargs: object) -> dict:
        return {
            "run": {"input_basis_at": cutoff, "computed_at": computed_at},
            "signals": [],
        }

    monkeypatch.setattr(kr_board_data, "read_signals", read_signals)
    signals = await kr_board_data.get_kr_signals(day)
    assert signals["cutoff"] == cutoff.isoformat()
    assert signals["computed_at"] == computed_at.isoformat()

    async def strength(db: object) -> dict:
        return {"markets": [{"as_of": day, "score": Decimal("1.00")}]}

    monkeypatch.setattr(kr_board_data, "build_sector_strength", strength)
    sectors = await kr_board_data.get_sector_strength()
    assert sectors["markets"][0]["score"] == "1.00"


def test_registry_respects_feature_registration_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeMcp:
        def __init__(self) -> None:
            self.names: list[str] = []

        def tool(self, *, name: str, description: str):
            self.names.append(name)

            def decorate(handler):
                return handler

            return decorate

    disabled = FakeMcp()
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", False)
    monkeypatch.setattr(
        kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", False
    )
    kr_board_data.register_kr_board_data_tools(disabled)
    assert disabled.names == ["get_sector_strength"]

    enabled = FakeMcp()
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "set")
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(kr_board_data.settings, "RESEARCH_MINUTES_INGEST_TOKEN", "set")
    kr_board_data.register_kr_board_data_tools(enabled)
    assert set(enabled.names) == kr_board_data.KR_BOARD_TOOL_NAMES

    monkeypatch.setattr(kr_board_data.settings, "candidate_scoring_read_token", "")
    no_token = FakeMcp()
    kr_board_data.register_kr_board_data_tools(no_token)
    assert no_token.names == ["get_kr_market_snapshot", "get_sector_strength"]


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
