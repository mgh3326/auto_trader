"""hk 8747 Korean board MCP tool contracts."""

from __future__ import annotations

import ast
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
        }

    monkeypatch.setattr(kr_board_data, "get_snapshot", snapshot)
    result = await kr_board_data.get_kr_market_snapshot(limit=7, stored_only=True)
    assert result["market_cap"] == "123456789012.3400"
    assert result["unknown_value"] is None
    assert result["unknown_reasons"] == {
        "data.unknown_value": "source_value_unknown",
        "metadata.session_date": "source_value_unknown",
        "metadata.cutoff": "source_value_unknown",
    }
    assert result["session_date"] is None
    assert result["cutoff"] is None
    assert result["computed_at"]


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
    cutoff = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    run_id = uuid4()
    seen: dict[str, object] = {}

    class SessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(kr_board_data, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(
        "app.services.market_events.session_calendar.previous_trading_session",
        lambda market, day: date(2026, 12, 10),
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

    async def read_receipts(db: object, ids: list[object]) -> dict:
        return {
            run_id: {
                "run_id": run_id,
                "status": "computed",
                "session_date": session_date,
                "cutoff": cutoff,
            }
        }

    monkeypatch.setattr(kr_board_data.kr_on_demand, "register", register)
    monkeypatch.setattr(kr_board_data.kr_on_demand, "process", process)
    monkeypatch.setattr(kr_board_data.kr_on_demand, "read_receipts", read_receipts)

    result = await kr_board_data.get_kr_grades(session_date, compute=True)
    assert seen == {
        "producer": kr_board_data.kr_on_demand.GRADES,
        "processed_producer": kr_board_data.kr_on_demand.GRADES,
        "latest": session_date,
    }
    assert result["run"]["status"] == "computed"
    assert result["session_date"] == "2026-12-10"
    assert result["cutoff"] == "2026-12-10T06:30:00+00:00"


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
