"""Publish an evaluation and its ranks in the caller's transaction."""

import json
from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .evaluation import Evaluation
from .inputs import SessionInputs

_INSERT_RUN = text("""
    INSERT INTO research.kr_screener_runs (
        id, preset_id, preset_version, session_date, computed_at, cutoff, input_basis,
        status, checked, passed, undeterminable_symbols, undeterminable, missing_metrics, caveats
    ) VALUES (
        :id, :preset_id, :version, :session_date, :computed_at, :cutoff, CAST(:basis AS jsonb),
        :status, :checked, :passed, :undeterminable_symbols, CAST(:undeterminable AS jsonb),
        CAST(:missing_metrics AS jsonb), CAST(:caveats AS jsonb)
    )
""")
_INSERT_ROWS = text("""
    INSERT INTO research.kr_screener_rows (run_id, symbol, rank, metric_values)
    VALUES (:run_id, :symbol, :rank, CAST(:metric_values AS jsonb))
""")
_READ_RUNS = text("""
    SELECT r.id, r.preset_id, r.preset_version AS version, r.session_date,
           r.computed_at, r.cutoff, r.input_basis, r.status, r.checked, r.passed,
           r.undeterminable_symbols, r.undeterminable, r.missing_metrics, r.caveats,
           COALESCE((
               SELECT jsonb_agg(
                   jsonb_build_object('symbol', p.symbol, 'rank', p.rank, 'metric_values', p.metric_values)
                   ORDER BY p.rank
               )
               FROM research.kr_screener_rows AS p WHERE p.run_id = r.id
           ), '[]'::jsonb) AS rows
    FROM research.kr_screener_runs AS r
    WHERE r.preset_id = :preset AND r.session_date = :day
    ORDER BY r.computed_at DESC, r.id DESC
""")


async def persist(
    db: AsyncSession,
    inputs: SessionInputs,
    evaluation: Evaluation,
    *,
    computed_at: datetime,
) -> UUID:
    if inputs.unavailable_reason is not None:
        raise ValueError(f"cannot publish KR screener run: {inputs.unavailable_reason}")
    run_id = uuid4()
    summary = evaluation.summary()
    for key in ("missing_metrics", "undeterminable", "caveats"):
        summary[key] = json.dumps(summary[key])
    await db.execute(
        _INSERT_RUN,
        {
            **summary,
            "id": run_id,
            "session_date": inputs.day,
            "computed_at": computed_at,
            "cutoff": inputs.cutoff,
            "basis": json.dumps(inputs.basis),
        },
    )
    if evaluation.ranked:
        await db.execute(
            _INSERT_ROWS,
            [
                {
                    "run_id": run_id,
                    "symbol": row.symbol,
                    "rank": row.rank,
                    "metric_values": json.dumps(row.values, default=str),
                }
                for row in evaluation.ranked
            ],
        )
    return run_id


async def read_runs(db: AsyncSession, preset: str, day: date) -> list[dict]:
    rows = await db.execute(_READ_RUNS, {"preset": preset, "day": day})
    return [dict(row) for row in rows.mappings()]
