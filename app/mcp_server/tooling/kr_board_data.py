"""DEFAULT-only MCP readers for the Korean market board (hk 8747)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.services import kr_market_temperature, kr_on_demand, technical_rating_store
from app.services.invest_sector_strength import build_sector_strength
from app.services.kr_market_daily.snapshot import get_snapshot
from app.services.kr_screener.catalog import METRICS, PRESETS
from app.services.kr_screener.inputs import read_input_freshness, session_cutoff
from app.services.kr_screener.store import (
    read_grade_run,
    read_grade_run_by_cutoff,
    read_grade_run_by_id,
    read_runs,
)
from app.services.kr_signals.definitions import STAGES
from app.services.kr_signals.reader import read_signals
from app.services.market_events.session_calendar import Market

KR_BOARD_TOOL_NAMES = {
    "get_kr_market_snapshot",
    "get_kr_screener_presets",
    "run_kr_screener",
    "get_kr_screener_run",
    "get_kr_grades",
    "get_kr_market_temperature",
    "get_technical_rating",
    "get_kr_signals",
    "get_sector_strength",
}
KR_BOARD_CANDIDATE_TOOL_NAMES = KR_BOARD_TOOL_NAMES - {
    "get_kr_market_snapshot",
    "get_sector_strength",
}
logger = logging.getLogger(__name__)
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


def _wire(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, BaseModel):
        return _wire(value.model_dump(mode="python"))
    if is_dataclass(value) and not isinstance(value, type):
        return _wire(asdict(value))
    if isinstance(value, dict):
        return {str(key): _wire(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire(item) for item in value]
    return jsonable_encoder(value)


def _unknown_reasons(value: Any, path: str = "data") -> dict[str, str]:
    reasons: dict[str, str] = {}
    if value is None:
        reasons[path] = "source_value_unknown"
    elif isinstance(value, dict):
        for key, item in value.items():
            reasons.update(_unknown_reasons(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            reasons.update(_unknown_reasons(item, f"{path}[{index}]"))
    return reasons


def _response(
    data: Any,
    *,
    session_date: date | None = None,
    cutoff: datetime | None = None,
    computed_at: datetime | None = None,
    **metadata: Any,
) -> dict[str, Any]:
    wire_data = _wire(data)
    wire_metadata = _wire(
        {
            "session_date": session_date,
            "cutoff": cutoff,
            "computed_at": computed_at,
            **metadata,
        }
    )
    unknown_reasons = _unknown_reasons(wire_data)
    for key, value in wire_metadata.items():
        if value is None:
            unknown_reasons[f"metadata.{key}"] = "source_value_unknown"
    return {
        **(wire_data if isinstance(wire_data, dict) else {"data": wire_data}),
        **wire_metadata,
        "unknown_reasons": unknown_reasons,
    }


def _schedule_process(runs: list[kr_on_demand.Run], latest: date) -> None:
    """Let committed on-demand receipts outlive the MCP request deadline."""
    task = asyncio.create_task(kr_on_demand.process(runs, latest))
    _BACKGROUND_TASKS.add(task)

    def finished(done: asyncio.Task[None]) -> None:
        _BACKGROUND_TASKS.discard(done)
        if done.cancelled():
            return
        error = done.exception()
        if error is not None:
            logger.error("KR on-demand process task failed (%s)", type(error).__name__)

    task.add_done_callback(finished)


def _candidate_gate_reason() -> str | None:
    if not settings.candidate_scoring_enabled:
        return "candidate_scoring_disabled"
    if not str(settings.candidate_scoring_read_token or "").strip():
        return "candidate_scoring_read_token_unconfigured"
    return None


def _snapshot_gate_reason() -> str | None:
    if settings.RESEARCH_MINUTES_INGEST_ENABLED is not True:
        return "research_minutes_ingest_disabled"
    if not str(settings.RESEARCH_MINUTES_INGEST_TOKEN or "").strip():
        return "research_minutes_ingest_token_unconfigured"
    return None


def _feature_unavailable(reason: str) -> dict[str, Any]:
    return _response({"status": "unavailable", "reason": reason})


async def get_kr_market_snapshot(
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    stored_only: bool = False,
) -> dict:
    if reason := _snapshot_gate_reason():
        return _feature_unavailable(reason)
    result = await get_snapshot(stored_only=stored_only, limit=limit)
    published_at = result.get("published_at") if isinstance(result, dict) else None
    computed_at = result.get("computed_at") if isinstance(result, dict) else None
    response = _response(
        result,
        computed_at=computed_at,
        published_at=published_at,
        stored_only=stored_only,
    )
    if computed_at is None and published_at is not None:
        response["unknown_reasons"]["metadata.computed_at"] = (
            "source_has_published_at_only"
        )
    return response


async def get_kr_screener_presets() -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    return _response(
        {
            "schema_version": "kr-screener/v1",
            "presets": [
                {
                    **asdict(preset),
                    "metrics": {name: asdict(METRICS[name]) for name in preset.metrics},
                }
                for preset in PRESETS.values()
            ],
        }
    )


async def run_kr_screener(
    preset: str,
    session_date: date | None = None,
    cutoff: datetime | None = None,
) -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    if preset != "all" and preset not in PRESETS:
        return _response(
            {"status": "not_computable", "reason": "unknown_preset"},
            session_date=session_date,
            cutoff=cutoff,
        )
    from app.core.timezone import KST
    from app.services.market_events.session_calendar import (
        is_trading_session,
        previous_trading_session,
    )

    now = datetime.now(UTC)
    latest = previous_trading_session("kr", now.astimezone(KST).date())
    if latest is None:
        return _response(
            {"status": "not_computable", "reason": "calendar_unknown"},
            session_date=session_date,
            cutoff=cutoff,
        )
    day = session_date or latest
    if day > latest or not is_trading_session("kr", day):
        return _response(
            {"status": "not_computable", "reason": "not_settled_session"},
            session_date=day,
            cutoff=cutoff,
        )
    try:
        resolved_cutoff = session_cutoff(day, now, cutoff)
    except ValueError as error:
        return _response(
            {"status": "not_computable", "reason": str(error)},
            session_date=day,
            cutoff=cutoff,
        )
    producers = tuple(PRESETS) if preset == "all" else (preset,)
    runs = [kr_on_demand.Run(producer, day, resolved_cutoff) for producer in producers]
    async with AsyncSessionLocal() as db:
        receipts = await kr_on_demand.register(db, runs)
    pending = [
        kr_on_demand.Run(run.producer, run.day, run.cutoff, receipt["attempt"])
        for run, receipt in zip(runs, receipts, strict=True)
        if receipt.get("status") == "pending"
    ]
    if pending:
        _schedule_process(pending, latest)
    return _response(
        {"schema_version": "kr-screener/v1", "runs": receipts},
        session_date=day,
        cutoff=resolved_cutoff,
    )


async def get_kr_screener_run(
    run_id: UUID | None = None,
    preset: str | None = None,
    session_date: date | None = None,
) -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    if run_id is not None:
        async with AsyncSessionLocal() as db:
            receipt = (await kr_on_demand.read_receipts(db, [run_id])).get(run_id)
        return _response(
            receipt or {"status": "unknown", "reason": "run_not_found"},
            session_date=(receipt or {}).get("session_date"),
            cutoff=(receipt or {}).get("cutoff"),
            computed_at=(receipt or {}).get("computed_at"),
        )
    if preset not in PRESETS or session_date is None:
        return _response(
            {"status": "unknown", "reason": "preset_and_session_date_required"},
            session_date=session_date,
        )
    async with AsyncSessionLocal() as db:
        result = {
            "schema_version": "kr-screener/v1",
            "preset": preset,
            "session_date": session_date.isoformat(),
            "runs": await read_runs(db, preset, session_date),
            "input_freshness": await read_input_freshness(db, session_date),
        }
    newest = result["runs"][0] if result["runs"] else None
    return _response(
        result,
        session_date=session_date,
        cutoff=(newest or {}).get("cutoff"),
        computed_at=(newest or {}).get("computed_at"),
    )


async def get_kr_grades(
    session_date: date,
    compute: bool = False,
    cutoff: datetime | None = None,
    stored_run_id: UUID | None = None,
) -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    if compute:
        from app.core.timezone import KST
        from app.services.market_events.session_calendar import (
            is_trading_session,
            previous_trading_session,
        )

        now = datetime.now(UTC)
        latest = previous_trading_session("kr", now.astimezone(KST).date())
        if (
            latest is None
            or session_date > latest
            or not is_trading_session("kr", session_date)
        ):
            return _response(
                {
                    "schema_version": "kr-grades/v1",
                    "status": "not_computable",
                    "reason": "not_settled_session",
                },
                session_date=session_date,
                cutoff=cutoff,
            )
        try:
            resolved_cutoff = session_cutoff(session_date, now, cutoff)
        except ValueError as error:
            return _response(
                {
                    "schema_version": "kr-grades/v1",
                    "status": "not_computable",
                    "reason": str(error),
                },
                session_date=session_date,
                cutoff=cutoff,
            )
        run = kr_on_demand.Run(kr_on_demand.GRADES, session_date, resolved_cutoff)
        async with AsyncSessionLocal() as db:
            receipts = await kr_on_demand.register(db, [run])
        receipt = receipts[0]
        if receipt.get("status") == "pending":
            pending = kr_on_demand.Run(
                run.producer, run.day, run.cutoff, receipt["attempt"]
            )
            _schedule_process([pending], latest)
        return _response(
            {"schema_version": "kr-grades/v1", "run": receipt},
            session_date=session_date,
            cutoff=resolved_cutoff,
            computed_at=receipt.get("computed_at"),
        )
    async with AsyncSessionLocal() as db:
        if stored_run_id is not None:
            run = await read_grade_run_by_id(db, stored_run_id)
        elif cutoff is not None:
            run = await read_grade_run_by_cutoff(db, session_date, cutoff)
        else:
            run = await read_grade_run(db, session_date)
        selected_date = (run or {}).get("session_date", session_date)
        selected_cutoff = (run or {}).get("cutoff")
        result = {
            "schema_version": "kr-grades/v1",
            "session_date": selected_date,
            "run": run,
            "input_freshness": await read_input_freshness(
                db,
                selected_date if run is not None else session_date,
                selected_cutoff if run is not None else None,
            ),
        }
    response = _response(
        result,
        session_date=selected_date,
        cutoff=selected_cutoff,
        computed_at=(run or {}).get("computed_at"),
    )
    if run is None and cutoff is not None:
        response["reason"] = "no_publication_for_cutoff"
    elif run is not None and selected_date != session_date:
        response["unknown_reasons"]["metadata.session_date"] = (
            "selected_publication_date"
        )
    return response


async def get_kr_market_temperature(start: date, end: date) -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    if start > end:
        return _response({"status": "unknown", "reason": "invalid_date_range"})
    async with AsyncSessionLocal() as db:
        sessions = await kr_market_temperature.read_snapshots(db, start, end)
    computed = [row.get("computed_at") for row in sessions if row.get("computed_at")]
    cutoffs = [
        row.get("input_basis_at") for row in sessions if row.get("input_basis_at")
    ]
    return _response(
        {"schema_version": "kr-market-temperature/v1", "sessions": sessions},
        session_date=end,
        cutoff=max(cutoffs) if cutoffs else None,
        computed_at=max(computed) if computed else None,
    )


async def get_technical_rating(
    market: Market, session_date: date, symbol: str | None = None
) -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    from app.core.symbol import to_db_symbol

    async with AsyncSessionLocal() as db:
        ratings = await technical_rating_store.read_session(
            db, market, session_date, to_db_symbol(symbol) if symbol else None
        )
    computed = [row.get("computed_at") for row in ratings if row.get("computed_at")]
    cutoffs = [
        row.get("input_basis_at") for row in ratings if row.get("input_basis_at")
    ]
    return _response(
        {
            "schema_version": technical_rating_store.DEFINITION_VERSION,
            "ratings": ratings,
        },
        session_date=session_date,
        cutoff=max(cutoffs) if cutoffs else None,
        computed_at=max(computed) if computed else None,
    )


async def get_kr_signals(
    session_date: date,
    signal: Literal["high52", "vol", "rs"] | None = None,
    stage: str | None = None,
    basis: Literal["confirmed", "provisional"] = "confirmed",
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
    offset: Annotated[int, Field(ge=0)] = 0,
    version: Annotated[str | None, Field(pattern=r"^v[0-9]+$")] = None,
) -> dict:
    if reason := _candidate_gate_reason():
        return _feature_unavailable(reason)
    all_stages = {item for group in STAGES.values() for item in group}
    if stage is not None and stage not in all_stages:
        return _response(
            {"status": "unknown", "reason": "unknown_stage"}, session_date=session_date
        )
    async with AsyncSessionLocal() as db:
        from sqlalchemy import text

        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
        body = await read_signals(
            db,
            session_date,
            signal=signal,
            stage=stage,
            limit=limit,
            offset=offset,
            version=version,
            basis=basis,
        )
    run = body.get("run") or {}
    return _response(
        {"schema_version": "kr-signals/v1", **body},
        session_date=session_date,
        cutoff=run.get("input_basis_at"),
        computed_at=run.get("computed_at"),
    )


async def get_sector_strength() -> dict:
    async with AsyncSessionLocal() as db:
        result = await build_sector_strength(db)
    return _response(result)


def register_kr_board_data_tools(
    mcp: Any,
) -> None:
    descriptions = {
        "get_kr_market_snapshot": "한국 시장 스냅샷을 조회합니다. stored_only=true는 저장 결과만 읽습니다.",
        "get_kr_screener_presets": "한국 스크리너 프리셋과 지표 정의를 조회합니다.",
        "run_kr_screener": "한국 스크리너 계산을 요청합니다. cutoff를 재전송하면 같은 실행을 조회하며, 다음 개장 전 기본 호출은 서로 다른 시점의 스냅샷입니다. run_id로 진행 상태를 조회할 수 있습니다. 주문은 실행하지 않습니다.",
        "get_kr_screener_run": "한국 스크리너 실행 접수와 결과를 조회합니다. run_id로 계산 상태를 폴링합니다.",
        "get_kr_grades": "한국 종목 등급 결과를 조회하고 선택적으로 계산합니다. 다음 개장 전 기본 계산 호출은 서로 다른 시점의 스냅샷이며, 응답 cutoff를 재전송하면 같은 실행을 조회합니다.",
        "get_kr_market_temperature": "한국 시장 온도 스냅샷을 기간별로 조회합니다.",
        "get_technical_rating": "시장과 세션별 기술 등급을 조회합니다.",
        "get_kr_signals": "한국 주식 신호와 후보 근거를 조회합니다.",
        "get_sector_strength": "한국 및 미국 업종 강도 스냅샷을 조회합니다.",
    }
    enabled = {"get_sector_strength"}
    if _snapshot_gate_reason() is None:
        enabled.add("get_kr_market_snapshot")
    if _candidate_gate_reason() is None:
        enabled.update(KR_BOARD_CANDIDATE_TOOL_NAMES)
    for name in sorted(enabled):
        _ = mcp.tool(name=name, description=descriptions[name])(globals()[name])


__all__ = ["KR_BOARD_TOOL_NAMES", "register_kr_board_data_tools"]
