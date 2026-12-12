"""Publish and replay immutable benchmark snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kr_signals.store import SignalMarket

Provider = Literal[
    "quantus_signals", "quantus_screener", "tradingview_screener", "toss_screener"
]
BenchmarkStatus = Literal["complete", "partial", "failed", "session_mismatch"]


@dataclass(frozen=True)
class BenchmarkRow:
    venue: str
    symbol: str
    raw_code: str
    rank: int | None
    values: dict[str, Any]


@dataclass(frozen=True)
class BenchmarkRun:
    run_id: UUID
    provider: Provider
    preset: str
    day: date
    fetched_at: datetime
    parameters: dict[str, Any]
    evidence: dict[str, Any]
    status: BenchmarkStatus
    rows: tuple[BenchmarkRow, ...] = ()
    total: int | None = None
    truncated: bool = False
    failure_reason: str | None = None
    session: date | None = None


_INSERT_RUN = text("""
    INSERT INTO public.benchmark_runs (
        run_id, provider, preset_or_signal_id, requested_date, session_date, fetched_at,
        source_parameters, session_evidence, status, failure_reason, total, observed, truncated
    ) VALUES (
        :run_id, :provider, :preset, :day, :session, :fetched_at,
        :parameters, :evidence, :status, :failure_reason, :total, :observed, :truncated
    )
""").bindparams(
    bindparam("parameters", type_=JSONB), bindparam("evidence", type_=JSONB)
)

_INSERT_ROW = text("""
    INSERT INTO public.benchmark_rows (run_id, venue, symbol, raw_code, rank, "values")
    VALUES (:run_id, :venue, :symbol, :raw_code, :rank, :values)
""").bindparams(bindparam("values", type_=JSONB))

_LATEST = text("""
    SELECT run_id, session_date, fetched_at, source_parameters, session_evidence, status,
           total, truncated, failure_reason
    FROM public.benchmark_runs
    WHERE provider = :provider AND preset_or_signal_id = :preset AND requested_date = :day
      AND COALESCE(source_parameters ->> 'market', 'kr') = :market
    ORDER BY fetched_at DESC, run_id DESC
    LIMIT 1
""")

_ROWS = text("""
    SELECT venue, symbol, raw_code, rank, "values"
    FROM public.benchmark_rows WHERE run_id = :run_id
    ORDER BY rank NULLS LAST, venue, symbol
""")


async def publish(session: AsyncSession, run: BenchmarkRun) -> None:
    """Write through one caller-owned transaction."""
    await session.execute(
        _INSERT_RUN,
        {
            "run_id": run.run_id,
            "provider": run.provider,
            "preset": run.preset,
            "day": run.day,
            "session": run.session,
            "fetched_at": run.fetched_at,
            "parameters": run.parameters,
            "evidence": run.evidence,
            "status": run.status,
            "failure_reason": run.failure_reason,
            "total": run.total,
            "observed": len(run.rows),
            "truncated": run.truncated,
        },
    )
    if run.rows:
        await session.execute(
            _INSERT_ROW,
            [
                {
                    "run_id": run.run_id,
                    "venue": row.venue,
                    "symbol": row.symbol,
                    "raw_code": row.raw_code,
                    "rank": row.rank,
                    "values": row.values,
                }
                for row in run.rows
            ],
        )


async def latest(
    session: AsyncSession,
    provider: Provider,
    preset: str,
    day: date,
    *,
    market: SignalMarket = "kr",
) -> BenchmarkRun | None:
    result = await session.execute(
        _LATEST, {"provider": provider, "preset": preset, "day": day, "market": market}
    )
    run = result.mappings().one_or_none()
    if run is None:
        return None
    result_rows = await session.execute(_ROWS, {"run_id": run["run_id"]})
    return BenchmarkRun(
        run_id=run["run_id"],
        provider=provider,
        preset=preset,
        day=day,
        fetched_at=run["fetched_at"],
        parameters=run["source_parameters"],
        evidence=run["session_evidence"],
        status=run["status"],
        total=run["total"],
        truncated=run["truncated"],
        failure_reason=run["failure_reason"],
        session=run["session_date"],
        rows=tuple(BenchmarkRow(**row) for row in result_rows.mappings()),
    )
