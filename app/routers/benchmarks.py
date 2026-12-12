"""On-demand benchmark captures and same-session comparisons."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.benchmarks.capture import CaptureBusy, capture
from app.services.benchmarks.comparison import compare_membership
from app.services.benchmarks.quantus import fetch_signals
from app.services.benchmarks.screeners import (
    COIN_TV_FIELDS,
    fetch_quantus_screener,
    fetch_tradingview,
    fetch_tradingview_coin,
    preset_parameters,
    tv_supported,
)
from app.services.benchmarks.store import BenchmarkRow, BenchmarkRun, Provider, latest
from app.services.kr_screener.catalog import METRICS, PRESETS
from app.services.kr_screener.store import read_runs
from app.services.kr_signals.reader import read_signals
from app.services.kr_signals.store import SignalMarket, table_prefix
from app.services.upbit_krw_strategy.universe import (
    base_of_krw_market,
    exclusion_reason,
)

router = APIRouter(prefix="/trading/api/benchmarks", tags=["benchmarks"])
Database = Annotated[AsyncSession, Depends(get_db)]

_SIGNAL_MISSES = {
    market: text(
        f"SELECT undeterminable -> CAST(:signal AS text) FROM {table_prefix(market)}runs "
        "WHERE id = :run_id"
    )
    for market in ("kr", "coin")
}


def _is_signal_member(signal: str, row: BenchmarkRow) -> bool:
    if signal == "rs":
        value = row.values["rs"]["value"]
        return value is not None and Decimal(value) >= 90
    return row.values["stage"] != "none"


class RunRequest(BaseModel):
    run: Literal[True]
    date: date

    @field_validator("run", mode="before")
    @classmethod
    def require_explicit_true(cls, value: object) -> object:
        if value is not True:
            raise ValueError("run must be true")
        return value


class CaptureRequest(RunRequest):
    market: SignalMarket = "kr"
    preset: Literal["high52", "vol", "rs"]


@router.post("/quantus_signals/runs")
async def run_quantus_signals(body: CaptureRequest, db: Database) -> dict:
    async def fetch():
        async with httpx.AsyncClient(
            timeout=10, follow_redirects=False, trust_env=False
        ) as client:
            if body.market == "coin":
                return await fetch_signals(
                    client, body.preset, body.date, market="coin"
                )
            return await fetch_signals(client, body.preset, body.date)

    run = await _capture_or_conflict(
        db, "quantus_signals", body.preset, body.date, fetch, market=body.market
    )
    return _run_response(run)


async def _capture_or_conflict(
    db: AsyncSession,
    provider: Provider,
    preset: str,
    day: date,
    fetch: Callable[[], Awaitable[BenchmarkRun]],
    *,
    market: SignalMarket = "kr",
) -> BenchmarkRun:
    try:
        if market == "coin":
            return await capture(db, provider, preset, day, fetch, market="coin")
        return await capture(db, provider, preset, day, fetch)
    except CaptureBusy as exc:
        raise HTTPException(409, "benchmark_provider_busy") from exc


def _run_response(run: BenchmarkRun) -> dict:
    return {
        "run_id": run.run_id,
        "status": run.status,
        "failure_reason": run.failure_reason,
        "session": run.session,
    }


MetricName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
FilterNumber = Annotated[float, Field(allow_inf_nan=False)]
FilterText = Annotated[str, Field(min_length=1, max_length=64)]


class QuantusFilter(BaseModel):
    metric: MetricName
    op: Literal["between", ">", ">=", "<", "<=", "eq", "=="]
    value: FilterNumber | bool | FilterText | tuple[FilterNumber, FilterNumber]


class QuantusScreenerRequest(RunRequest):
    preset: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    filters: Annotated[list[QuantusFilter] | None, Field(max_length=20)] = None
    sort_by: MetricName = "market_cap"
    sort_dir: Literal["asc", "desc"] = "desc"


class TradingViewRequest(RunRequest):
    market: SignalMarket = "kr"
    preset: Annotated[str, Field(min_length=1, max_length=120)]


@router.post("/quantus_screener/runs")
async def run_quantus_screener(body: QuantusScreenerRequest, db: Database) -> dict:
    if (body.preset is None) == (body.filters is None):
        raise HTTPException(422, "Supply a preset or filters")
    if body.preset is not None:
        named = PRESETS.get(body.preset)
        if named is None or named.family != "quantus":
            raise HTTPException(422, "Unknown Quantus preset")
        preset = named.id
        parameters = preset_parameters(named)
    else:
        rules = body.filters or []
        if body.sort_by not in METRICS or any(
            rule.metric not in METRICS
            or (rule.op == "between") != isinstance(rule.value, tuple)
            for rule in rules
        ):
            raise HTTPException(422, "Unsupported filter or sort")
        parameters = {
            "filters": [rule.model_dump(mode="json") for rule in rules],
            "sort_by": body.sort_by,
            "sort_dir": body.sort_dir,
        }
        canonical = json.dumps(parameters, sort_keys=True, separators=(",", ":"))
        preset = "custom-" + sha256(canonical.encode()).hexdigest()

    async def fetch():
        async with httpx.AsyncClient(
            timeout=10, follow_redirects=False, trust_env=False
        ) as client:
            return await fetch_quantus_screener(client, preset, body.date, parameters)

    run = await _capture_or_conflict(db, "quantus_screener", preset, body.date, fetch)
    return {**_run_response(run), "preset": preset}


@router.post("/tradingview_screener/runs")
async def run_tradingview_screener(body: TradingViewRequest, db: Database) -> dict:
    if body.market == "coin":
        if body.preset not in COIN_TV_FIELDS:
            raise HTTPException(422, "Unsupported TradingView coin preset")

        async def fetch_coin():
            return await fetch_tradingview_coin(body.preset, body.date)

        run = await _capture_or_conflict(
            db,
            "tradingview_screener",
            body.preset,
            body.date,
            fetch_coin,
            market="coin",
        )
        return _run_response(run)
    preset = PRESETS.get(body.preset)
    if preset is None or not tv_supported(preset):
        raise HTTPException(422, "Unsupported TradingView preset")

    async def fetch():
        return await fetch_tradingview(preset, body.date)

    run = await _capture_or_conflict(
        db, "tradingview_screener", preset.id, body.date, fetch
    )
    return _run_response(run)


class TossCoinRequest(RunRequest):
    market: Literal["coin"]
    preset: Literal["high52", "vol", "rs"]


@router.post("/toss_screener/runs")
async def record_toss_unsupported(body: TossCoinRequest, db: Database) -> dict:
    async def unsupported() -> BenchmarkRun:
        return BenchmarkRun(
            uuid4(),
            "toss_screener",
            body.preset,
            body.date,
            datetime.now(UTC),
            {"market": "coin"},
            {},
            "failed",
            failure_reason="unsupported",
        )

    run = await _capture_or_conflict(
        db,
        "toss_screener",
        body.preset,
        body.date,
        unsupported,
        market="coin",
    )
    return _run_response(run)


@router.get("/compare")
async def compare(
    db: Database,
    provider: Provider,
    preset: Annotated[str, Query(min_length=1, max_length=120)],
    session_date: Annotated[date, Query(alias="date")],
    market: SignalMarket = "kr",
) -> dict:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    if market == "coin":
        benchmark = await latest(db, provider, preset, session_date, market="coin")
    else:
        benchmark = await latest(db, provider, preset, session_date)
    if benchmark is None:
        raise HTTPException(404, "Benchmark run not found")
    if benchmark.status == "session_mismatch":
        raise HTTPException(409, "session_mismatch")
    if benchmark.status != "failed" and benchmark.session != session_date:
        raise HTTPException(409, "benchmark_session_unavailable")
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
    if market == "coin":
        response.update(market=market, benchmark_evidence=benchmark.evidence)
        if benchmark.status == "failed":
            return {
                **response,
                "ours_run_id": None,
                **compare_membership(
                    benchmark, {}, {}, ours_ranked=False, theirs_ranked=False
                ),
            }
    if market == "kr" and provider != "quantus_signals":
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
    if market == "coin":
        ours = await read_signals(
            db, session_date, signal=preset, limit=None, market="coin"
        )
    else:
        ours = await read_signals(db, session_date, signal=preset, limit=None)
    ours_run_id = ours["run"]["run_id"] if ours["run"] is not None else None
    miss_reasons = {}
    if ours_run_id is not None:
        result = await db.execute(
            _SIGNAL_MISSES[market], {"signal": preset, "run_id": ours_run_id}
        )
        reasons = result.scalar_one() or {}
        miss_reasons = {
            symbol: reason for reason, symbols in reasons.items() for symbol in symbols
        }
    venues = ("Upbit",) if market == "coin" else ("KOSPI", "KOSDAQ")
    matching_rows = tuple(row for row in benchmark.rows if row.venue in venues)
    if market == "coin":
        matching_rows = tuple(
            row
            for row in matching_rows
            if (base := base_of_krw_market(row.symbol)) is not None
            and exclusion_reason(base) != "stable_list"
        )
        response["benchmark_comparable_observed"] = len(matching_rows)
    is_board = provider == "quantus_signals"
    determinate = {
        row.symbol
        for row in matching_rows
        if not is_board or preset != "rs" or row.values["rs"]["value"] is not None
    }
    observed = replace(
        benchmark,
        rows=tuple(
            row
            for row in matching_rows
            if not is_board or _is_signal_member(preset, row)
        ),
    )
    active = {
        row["symbol"]: None
        for row in ours["signals"]
        if row["exchange"] in venues and row["symbol"] in determinate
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
