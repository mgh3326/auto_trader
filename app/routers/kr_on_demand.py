"""Request and poll on-demand KR snapshots through the candidate-scoring gate."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from datetime import date as SessionDate
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.timezone import KST
from app.services import kr_on_demand as service
from app.services.kr_screener.catalog import PRESETS
from app.services.kr_screener.inputs import session_cutoff
from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
)

router = APIRouter(tags=["kr-on-demand"])
STATUS_PATH = "/trading/api/kr-screener/run-status"
Database = Annotated[AsyncSession, Depends(get_db, scope="function")]


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run: StrictBool
    date: SessionDate | None = None


class CutoffRequest(RunRequest):
    cutoff: datetime | None = None


class PresetRequest(CutoffRequest):
    preset: str


async def _request(
    body: RunRequest,
    response: Response,
    background: BackgroundTasks,
    db: AsyncSession,
    producers: tuple[str, ...],
    *,
    use_cutoff: bool = False,
    override: datetime | None = None,
) -> dict:
    if not body.run:
        raise HTTPException(status_code=422, detail="run_required")
    now = datetime.now(UTC)
    latest = previous_trading_session("kr", now.astimezone(KST).date())
    if latest is None:
        raise HTTPException(status_code=422, detail="calendar_unknown")
    day = body.date or latest
    if day > latest or not is_trading_session("kr", day):
        raise HTTPException(status_code=422, detail="not_settled_session")
    try:
        cutoff = session_cutoff(day, now, override) if use_cutoff else None
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    runs = [service.Run(producer, day, cutoff) for producer in producers]
    try:
        async with asyncio.timeout(3):
            receipts = await service.register(db, runs)
    except TimeoutError as error:
        raise HTTPException(
            status_code=503, detail="run_registration_timeout"
        ) from error
    pending = [
        replace(run, attempt=receipt["attempt"])
        for run, receipt in zip(runs, receipts, strict=True)
        if receipt["status"] == "pending"
    ]
    if pending:
        background.add_task(service.process, pending, latest)
        response.status_code = 202
    return {"runs": [_with_poll_url(receipt) for receipt in receipts]}


def _with_poll_url(receipt: dict) -> dict:
    return {**receipt, "poll_url": f"{STATUS_PATH}?run_id={receipt['run_id']}"}


@router.post("/trading/api/kr-screener/runs")
async def request_presets(
    body: PresetRequest, response: Response, background: BackgroundTasks, db: Database
) -> dict:
    if body.preset != "all" and body.preset not in PRESETS:
        raise HTTPException(status_code=404, detail="Unknown KR screener preset")
    producers = tuple(PRESETS) if body.preset == "all" else (body.preset,)
    return await _request(
        body, response, background, db, producers, use_cutoff=True, override=body.cutoff
    )


@router.post("/trading/api/kr-screener/grades")
async def request_grades(
    body: CutoffRequest, response: Response, background: BackgroundTasks, db: Database
) -> dict:
    return await _request(
        body,
        response,
        background,
        db,
        (service.GRADES,),
        use_cutoff=True,
        override=body.cutoff,
    )


@router.post("/trading/api/kr-market-temperature")
async def request_temperature(
    body: RunRequest, response: Response, background: BackgroundTasks, db: Database
) -> dict:
    return await _request(body, response, background, db, (service.TEMPERATURE,))


@router.post("/trading/api/technical-rating")
async def request_technical_rating(
    body: RunRequest, response: Response, background: BackgroundTasks, db: Database
) -> dict:
    return await _request(body, response, background, db, (service.TECHNICAL_RATING,))


@router.get(STATUS_PATH)
async def read_run(run_id: UUID, db: Database, response: Response) -> dict:
    receipt = (await service.read_receipts(db, [run_id])).get(run_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="run_not_found")
    if receipt["status"] == "pending":
        response.status_code = 202
    return _with_poll_url(receipt)
