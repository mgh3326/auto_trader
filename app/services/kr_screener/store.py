"""Publish an evaluation and its ranks in the caller's transaction."""

import json
from dataclasses import asdict
from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .catalog import Preset
from .evaluation import Evaluation
from .grades import DEFINITION_VERSION
from .inputs import SessionInputs

_INSERT_RUN = text("""
    INSERT INTO public.kr_screener_runs (
        id, preset_id, preset_version, session_date, computed_at, cutoff, input_basis,
        status, checked, passed, undeterminable_symbols, undeterminable, missing_metrics, caveats
    ) VALUES (
        :id, :preset_id, :version, :session_date, :computed_at, :cutoff, CAST(:basis AS jsonb),
        :status, :checked, :passed, :undeterminable_symbols, CAST(:undeterminable AS jsonb),
        CAST(:missing_metrics AS jsonb), CAST(:caveats AS jsonb)
    )
""")
_INSERT_ROWS = text("""
    INSERT INTO public.kr_screener_rows (run_id, symbol, rank, metric_values)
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
               FROM public.kr_screener_rows AS p WHERE p.run_id = r.id
           ), '[]'::jsonb) AS rows
    FROM public.kr_screener_runs AS r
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


_INSERT_GRADE_RUN = text("""
    INSERT INTO public.kr_grade_runs (
        id, definition_version, session_date, computed_at, cutoff, input_basis, row_count
    ) VALUES (
        :id, :version, :day, :computed_at, :cutoff, CAST(:basis AS jsonb), :row_count
    )
""")
_INSERT_GRADE_ROWS = text("""
    INSERT INTO public.kr_grade_rows (
        run_id, symbol, ordinal, sector, points, letters, missing_inputs, reasons
    ) VALUES (
        :run_id, :symbol, :ordinal, :sector, CAST(:points AS jsonb), CAST(:letters AS jsonb),
        CAST(:missing_inputs AS jsonb), CAST(:reasons AS jsonb)
    )
""")
_READ_GRADE_RUN = text("""
    SELECT id, definition_version, session_date, computed_at, cutoff, input_basis, row_count
    FROM public.kr_grade_runs
    WHERE session_date = :day
    ORDER BY computed_at DESC, id DESC
    LIMIT 1
""")
_READ_GRADE_RUN_BY_ID = text("""
    SELECT id, definition_version, session_date, computed_at, cutoff, input_basis, row_count
    FROM public.kr_grade_runs
    WHERE id = :run_id
""")
_READ_GRADE_RUN_BY_CUTOFF = text("""
    SELECT id, definition_version, session_date, computed_at, cutoff, input_basis, row_count
    FROM public.kr_grade_runs
    WHERE definition_version = :version AND session_date = :day AND cutoff = :cutoff
    ORDER BY computed_at, id
    LIMIT 1
""")
_READ_GRADE_ROWS = text("""
    SELECT symbol, sector, points, letters, missing_inputs, reasons
    FROM public.kr_grade_rows
    WHERE run_id = :run_id
    ORDER BY symbol
""")


async def persist_grades(
    db: AsyncSession, inputs: SessionInputs, *, computed_at: datetime
) -> UUID:
    if inputs.unavailable_reason or not inputs.grades:
        raise ValueError("cannot publish an unavailable or empty KR grade run")
    run_id = uuid4()
    await db.execute(
        _INSERT_GRADE_RUN,
        {
            "id": run_id,
            "version": DEFINITION_VERSION,
            "day": inputs.day,
            "computed_at": computed_at,
            "cutoff": inputs.cutoff,
            "basis": json.dumps(inputs.basis),
            "row_count": len(inputs.grades),
        },
    )
    rows = []
    for ordinal, row in enumerate(inputs.grades, start=1):
        payload = asdict(row)
        for key in ("points", "letters", "missing_inputs", "reasons"):
            payload[key] = json.dumps(payload[key], default=str)
        rows.append({**payload, "run_id": run_id, "ordinal": ordinal})
    await db.execute(_INSERT_GRADE_ROWS, rows)
    return run_id


async def read_grade_run(db: AsyncSession, day: date) -> dict | None:
    result = await db.execute(_READ_GRADE_RUN, {"day": day})
    run = result.mappings().one_or_none()
    return await _read_grade_publication(db, run)


async def read_grade_run_by_id(db: AsyncSession, run_id: UUID) -> dict | None:
    result = await db.execute(_READ_GRADE_RUN_BY_ID, {"run_id": run_id})
    run = result.mappings().one_or_none()
    return await _read_grade_publication(db, run)


async def read_grade_run_by_cutoff(
    db: AsyncSession, day: date, cutoff: datetime
) -> dict | None:
    """Same predicate as ``find_grade_summary``: one exact (day, cutoff) publication."""
    result = await db.execute(
        _READ_GRADE_RUN_BY_CUTOFF,
        {"version": DEFINITION_VERSION, "day": day, "cutoff": cutoff},
    )
    return await _read_grade_publication(db, result.mappings().one_or_none())


async def _read_grade_publication(db: AsyncSession, run) -> dict | None:
    if run is None:
        return None
    # The publication transaction seals the child set.
    rows = await db.execute(_READ_GRADE_ROWS, {"run_id": run["id"]})
    return {**run, "rows": [dict(row) for row in rows.mappings()]}


async def find_preset_summary(
    db: AsyncSession, preset: Preset, day: date, cutoff: datetime
) -> dict | None:
    result = await db.execute(
        text("""
            SELECT id AS stored_run_id, status, checked, passed, undeterminable_symbols,
                   undeterminable, missing_metrics, caveats, input_basis
            FROM public.kr_screener_runs
            WHERE preset_id = :preset AND preset_version = :version
                AND session_date = :day AND cutoff = :cutoff
            ORDER BY computed_at, id LIMIT 1
        """),
        {"preset": preset.id, "version": preset.version, "day": day, "cutoff": cutoff},
    )
    row = result.mappings().one_or_none()
    return (
        {
            **row,
            "preset_id": preset.id,
            "version": preset.version,
            "family": preset.family,
        }
        if row
        else None
    )


async def find_grade_summary(
    db: AsyncSession, day: date, cutoff: datetime
) -> dict | None:
    result = await db.execute(
        text("""
            SELECT id AS stored_run_id, row_count, input_basis
            FROM public.kr_grade_runs
            WHERE definition_version = :version AND session_date = :day AND cutoff = :cutoff
            ORDER BY computed_at, id LIMIT 1
        """),
        {"version": DEFINITION_VERSION, "day": day, "cutoff": cutoff},
    )
    row = result.mappings().one_or_none()
    return {**row, "status": "computed"} if row else None
