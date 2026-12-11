"""On-demand benchmark captures and same-session comparisons."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.benchmarks.capture import capture
from app.services.benchmarks.comparison import compare_membership
from app.services.benchmarks.quantus import fetch_signals
from app.services.benchmarks.store import BenchmarkRow, Provider, latest
from app.services.kr_screener.store import read_runs
from app.services.kr_signals.reader import read_signals

router = APIRouter(prefix="/trading/api/benchmarks", tags=["benchmarks"])
Database = Annotated[AsyncSession, Depends(get_db)]

_SIGNAL_MISSES = text("""
    SELECT undeterminable -> CAST(:signal AS text) FROM research.kr_signal_runs WHERE id = :run_id
""")


def _is_signal_member(signal: str, row: BenchmarkRow) -> bool:
    if signal == "rs":
        return Decimal(row.values["rs"]["value"]) >= 90
    return row.values["stage"] != "none"


class CaptureRequest(BaseModel):
    run: Literal[True]
    date: date
    preset: Literal["high52", "vol", "rs"]


@router.post("/quantus_signals/runs")
async def run_quantus_signals(body: CaptureRequest, db: Database) -> dict:
    async def fetch():
        async with httpx.AsyncClient(
            timeout=10, follow_redirects=False, trust_env=False
        ) as client:
            return await fetch_signals(client, body.preset, body.date)

    run = await capture(db, "quantus_signals", body.preset, body.date, fetch)
    return {
        "run_id": run.run_id,
        "status": run.status,
        "failure_reason": run.failure_reason,
    }


@router.get("/compare")
async def compare(
    db: Database,
    provider: Provider,
    preset: Annotated[str, Query(min_length=1, max_length=120)],
    session_date: Annotated[date, Query(alias="date")],
) -> dict:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    benchmark = await latest(db, provider, preset, session_date)
    if benchmark is None:
        raise HTTPException(404, "Benchmark run not found")
    response = {
        "provider": provider,
        "preset": preset,
        "session_date": session_date,
        "benchmark_run_id": benchmark.run_id,
        "benchmark_status": benchmark.status,
        "benchmark_failure_reason": benchmark.failure_reason,
        "benchmark_total": benchmark.total,
        "benchmark_observed": len(benchmark.rows),
        "benchmark_truncated": benchmark.truncated,
    }
    if provider != "quantus_signals":
        runs = await read_runs(db, preset, session_date)
        screener = runs[0] if runs else None
        return {
            **response,
            "ours_run_id": screener["id"] if screener else None,
            "ours_missing_metrics": screener["missing_metrics"] if screener else [],
            **compare_membership(
                benchmark,
                {row["symbol"]: row["rank"] for row in screener["rows"]}
                if screener
                else {},
                {},
                ours_ranked=True,
                theirs_ranked=True,
                not_computable=screener is None
                or screener["status"] == "not_computable",
            ),
        }
    ours = await read_signals(db, session_date, signal=preset, limit=None)
    ours_run_id = ours["run"]["run_id"] if ours["run"] is not None else None
    miss_reasons = {}
    if ours_run_id is not None:
        result = await db.execute(
            _SIGNAL_MISSES, {"signal": preset, "run_id": ours_run_id}
        )
        reasons = result.scalar_one() or {}
        miss_reasons = {
            symbol: reason for reason, symbols in reasons.items() for symbol in symbols
        }
    observed = replace(
        benchmark,
        rows=tuple(row for row in benchmark.rows if _is_signal_member(preset, row)),
    )
    active = {
        row["symbol"]: None
        for row in ours["signals"]
        if row["exchange"] in ("KOSPI", "KOSDAQ")
    }
    return {
        **response,
        "ours_run_id": ours_run_id,
        **compare_membership(
            observed,
            active,
            miss_reasons,
            ours_ranked=False,
            theirs_ranked=False,
            not_computable=ours["run"] is None,
        ),
    }
