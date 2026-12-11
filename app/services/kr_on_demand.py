"""Durable receipts and one transaction per batch of on-demand KR snapshots."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi.encoders import jsonable_encoder
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import db as database
from app.services import kr_market_temperature as temperature
from app.services import technical_rating_store as ratings
from app.services.kr_screener.catalog import METRICS, PRESETS
from app.services.kr_screener.evaluation import evaluate
from app.services.kr_screener.grades import DEFINITION_VERSION as GRADE_VERSION
from app.services.kr_screener.inputs import load_inputs, read_input_freshness
from app.services.kr_screener.store import (
    find_grade_summary,
    find_preset_summary,
    persist,
    persist_grades,
)

logger = logging.getLogger(__name__)

GRADES = "grades"
TEMPERATURE = "temperature"
TECHNICAL_RATING = "technical-rating"
_VERSIONS = {
    GRADES: GRADE_VERSION,
    TEMPERATURE: temperature.DEFINITION_VERSION,
    TECHNICAL_RATING: ratings.DEFINITION_VERSION,
}


@dataclass(frozen=True)
class Run:
    producer: str
    day: date
    cutoff: datetime | None

    @property
    def version(self) -> str:
        return str(
            PRESETS[self.producer].version
            if self.producer in PRESETS
            else _VERSIONS[self.producer]
        )

    @property
    def id(self) -> UUID:
        cutoff = self.cutoff.astimezone(UTC).isoformat() if self.cutoff else ""
        return uuid5(
            NAMESPACE_URL,
            f"auto_trader/kr_on_demand/{self.producer}/{self.version}/{self.day}/{cutoff}",
        )


_SELECT = """
    SELECT id AS run_id, producer, definition_version, session_date, cutoff, result
    FROM public.kr_on_demand_runs WHERE id = ANY(:ids)
"""
_INSERT = text("""
    INSERT INTO public.kr_on_demand_runs (id, producer, definition_version, session_date, cutoff)
    VALUES (:id, :producer, :version, :day, :cutoff)
    ON CONFLICT (id) DO NOTHING
""")
_COMPLETE = text("""
    UPDATE public.kr_on_demand_runs SET result = :result WHERE id = :id
""").bindparams(bindparam("result", type_=JSONB))


def _receipt(row) -> dict:
    data = dict(row)
    result = data.pop("result")
    return {**data, **(result if result is not None else {"status": "pending"})}


async def read_receipts(db: AsyncSession, ids: list[UUID]) -> dict[UUID, dict]:
    rows = await db.execute(text(_SELECT), {"ids": ids})
    return {row["run_id"]: _receipt(row) for row in rows.mappings()}


async def register(db: AsyncSession, runs: list[Run]) -> list[dict]:
    ids = [run.id for run in runs]
    receipts = await read_receipts(db, ids)
    missing = sorted(
        (run for run in runs if run.id not in receipts), key=lambda run: run.id
    )
    if missing:
        await db.execute(
            _INSERT,
            [
                {
                    "id": run.id,
                    "producer": run.producer,
                    "version": run.version,
                    "day": run.day,
                    "cutoff": run.cutoff,
                }
                for run in missing
            ],
        )
        await db.commit()
        receipts = await read_receipts(db, ids)
    return [receipts[run_id] for run_id in ids]


async def _presets(
    db: AsyncSession, runs: list[Run], day: date, cutoff: datetime
) -> dict[UUID, dict]:
    results = {}
    missing = []
    for run in runs:
        stored = await find_preset_summary(db, PRESETS[run.producer], day, cutoff)
        if stored is None:
            missing.append(run)
        else:
            results[run.id] = stored
    # Keep the all-presets request equivalent to individual runs even when
    # official market-cap evidence is missing for the presets that require it.
    for needs_cap in (False, True):
        group = [
            run
            for run in missing
            if needs_cap
            == (
                "market_cap" in PRESETS[run.producer].metrics
                and all(
                    METRICS[key].status != "unavailable"
                    for key in PRESETS[run.producer].metrics
                )
            )
        ]
        if not group:
            continue
        inputs = await load_inputs(
            db, day, cutoff, tuple(PRESETS[run.producer] for run in group)
        )
        for run in group:
            evaluation = evaluate(
                PRESETS[run.producer],
                inputs.universe,
                unavailable_reason=inputs.unavailable_reason,
            )
            stored_id = None
            if inputs.unavailable_reason is None:
                stored_id = await persist(
                    db, inputs, evaluation, computed_at=datetime.now(UTC)
                )
            results[run.id] = {
                **evaluation.summary(),
                "stored_run_id": stored_id,
                "input_basis": inputs.basis,
            }
    return results


async def _grades(db: AsyncSession, day: date, cutoff: datetime) -> dict:
    if stored := await find_grade_summary(db, day, cutoff):
        return stored
    inputs = await load_inputs(db, day, cutoff, (), grades=True)
    if not inputs.grades:
        return {
            "status": "not_computable",
            "reason": inputs.unavailable_reason or "grade_inputs_unavailable",
            "input_basis": inputs.basis,
        }
    stored_id = await persist_grades(db, inputs, computed_at=datetime.now(UTC))
    return {
        "stored_run_id": stored_id,
        "status": "computed",
        "row_count": len(inputs.grades),
        "input_basis": inputs.basis,
    }


async def _temperature(db: AsyncSession, day: date, latest: date) -> dict:
    snapshots = await temperature.read_snapshots(db, day, day)
    snapshot = next(
        (
            row
            for row in snapshots
            if row["definition_version"] == temperature.DEFINITION_VERSION
        ),
        None,
    )
    if snapshot is None:
        snapshot = await temperature.build_snapshot(
            db, day, backfilled=day < latest, require_complete=True
        )
        if snapshot is None:
            return {"status": "not_computable", "reason": "collection_incomplete"}
        await temperature.insert_snapshot(db, snapshot)
    return {"status": "computed", "snapshot": snapshot}


async def _technical_rating(db: AsyncSession, day: date) -> dict:
    summary = await ratings.read_kr_summary(db, day)
    if not summary["row_count"]:
        snapshots = await ratings.build_session(db, "kr", day)
        if not snapshots:
            return {"status": "not_computable", "reason": "settled_inputs_unavailable"}
        await ratings.insert_session(db, snapshots)
        summary = await ratings.read_kr_summary(db, day)
    return {"status": "computed", **summary}


async def _produce(db: AsyncSession, runs: list[Run], latest: date) -> dict[UUID, dict]:
    first = runs[0]
    day, cutoff = first.day, first.cutoff
    if first.producer == TEMPERATURE:
        return {first.id: await _temperature(db, day, latest)}
    if first.producer == TECHNICAL_RATING:
        return {first.id: await _technical_rating(db, day)}
    assert cutoff is not None
    if first.producer == GRADES:
        return {first.id: await _grades(db, day, cutoff)}
    return await _presets(db, runs, day, cutoff)


async def process(runs: list[Run], latest: date) -> None:
    ids = [run.id for run in runs]
    try:
        async with database.AsyncSessionLocal() as db, db.begin():
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            locked = await db.execute(
                text(
                    _SELECT + " AND result IS NULL ORDER BY id FOR UPDATE SKIP LOCKED"
                ),
                {"ids": ids},
            )
            pending = {row["run_id"] for row in locked.mappings()}
            if not pending:
                return
            selected = [run for run in runs if run.id in pending]
            async with asyncio.timeout(300):
                results = await _produce(db, selected, latest)
                freshness = await read_input_freshness(
                    db, selected[0].day, selected[0].cutoff
                )
                await db.execute(
                    _COMPLETE,
                    [
                        {
                            "id": run_id,
                            "result": jsonable_encoder(
                                {**result, "input_freshness": freshness}
                            ),
                        }
                        for run_id, result in results.items()
                    ],
                )
    except Exception as error:
        # Keep the receipt reusable after a rollback or worker restart.
        logger.warning(
            "KR on-demand run failed (%s): receipts=%s", type(error).__name__, ids
        )
