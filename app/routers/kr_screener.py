"""KR screener readers behind the shared candidate-scoring gate."""

from dataclasses import asdict
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.kr_screener.catalog import METRICS, PRESETS
from app.services.kr_screener.inputs import read_input_freshness
from app.services.kr_screener.store import read_grade_run, read_runs

router = APIRouter(prefix="/trading/api/kr-screener", tags=["kr-screener"])


@router.get("/presets")
async def get_presets() -> dict:
    return {
        "schema_version": "kr-screener/v1",
        "presets": [
            {
                **asdict(preset),
                "metrics": {name: asdict(METRICS[name]) for name in preset.metrics},
            }
            for preset in PRESETS.values()
        ],
    }


@router.get("/runs")
async def get_runs(
    db: Annotated[AsyncSession, Depends(get_db)],
    preset: str,
    session_date: Annotated[date, Query(alias="date")],
) -> dict:
    if preset not in PRESETS:
        raise HTTPException(status_code=404, detail="Unknown KR screener preset")
    return {
        "schema_version": "kr-screener/v1",
        "preset": preset,
        "session_date": session_date.isoformat(),
        "runs": await read_runs(db, preset, session_date),
        "input_freshness": await read_input_freshness(db, session_date),
    }


@router.get("/grades")
async def get_grades(
    db: Annotated[AsyncSession, Depends(get_db)],
    session_date: Annotated[date, Query(alias="date")],
) -> dict:
    return {
        "schema_version": "kr-grades/v1",
        "session_date": session_date.isoformat(),
        "run": await read_grade_run(db, session_date),
        "input_freshness": await read_input_freshness(db, session_date),
    }
