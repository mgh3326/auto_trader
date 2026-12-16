"""Writer for the remaining AT signal tables (hk 8600, 8773, 8968).

``public.kr_signal_definitions`` and ``public.kr_signal_provisional`` still take
AT rows (the intraday provisional path verifies the ``vol`` definition). The
KR confirmed ``public.kr_signal_runs``/``events`` are written by barlab only;
the coin confirmed ``research.coin_signal_*`` tables remain AT's write surface
until the coin rules move (decision/2026-12-14, next phase). All signal tables
are insert-only: UPDATE, DELETE and TRUNCATE are refused by triggers for every
role. Definitions and events are written with ``ON CONFLICT DO NOTHING`` on
their natural keys, so a re-run never rewrites a first capture. A definition
whose stored content hash differs from the code's is refused
(``DefinitionDrift``): changing a definition means a new version.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from app.services.kr_signals.definitions import Definition
from app.services.kr_signals.rules import Event

_INSERT_DEFINITION = text(
    """
    INSERT INTO public.kr_signal_definitions
        (name, version, params, params_sha256, basis, inference)
    VALUES
        (:name, :version, CAST(:params AS jsonb), :params_sha256, :basis,
         CAST(:inference AS jsonb))
    ON CONFLICT (name, version) DO NOTHING
    """
)

_LOAD_DEFINITION = text(
    """
    SELECT params_sha256 FROM public.kr_signal_definitions
    WHERE name = :name AND version = :version
    """
)

_INSERT_RUN = text(
    """
    INSERT INTO research.coin_signal_runs (
        session_date, computed_at, input_basis_at, last_good_receipt_at,
        definition_versions, backfilled, universe_basis, counts, undeterminable
    ) VALUES (
        :session_date, clock_timestamp(), :input_basis_at, :last_good_receipt_at,
        CAST(:definition_versions AS jsonb), :backfilled, :universe_basis,
        CAST(:counts AS jsonb), CAST(:undeterminable AS jsonb)
    )
    RETURNING id, computed_at
    """
)

_INSERT_EVENT = text(
    """
    INSERT INTO research.coin_signal_events (
        run_id, session_date, symbol, signal, stage, definition_version,
        signal_values, first_captured_at
    ) VALUES (
        :run_id, :session_date, :symbol, :signal, :stage, :definition_version,
        CAST(:signal_values AS jsonb), :first_captured_at
    )
    ON CONFLICT (session_date, signal, definition_version, symbol, stage)
    DO NOTHING
    """
)


SignalMarket = Literal["kr", "coin"]


def table_prefix(market: SignalMarket) -> str:
    return "research.coin_signal_" if market == "coin" else "public.kr_signal_"


def signal_statement(statement: TextClause, market: SignalMarket) -> TextClause:
    if market == "kr":
        return statement
    return text(statement.text.replace(table_prefix("kr"), table_prefix(market)))


class DefinitionDrift(RuntimeError):
    """The code's definition differs from the stored one of the same version."""


def _dumps(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


async def ensure_definitions(
    session: AsyncSession,
    definitions: Mapping[str, Definition],
    *,
    market: SignalMarket = "kr",
) -> None:
    """Insert missing definitions and refuse any whose stored content differs."""
    insert = signal_statement(_INSERT_DEFINITION, market)
    load = signal_statement(_LOAD_DEFINITION, market)
    for definition in definitions.values():
        await session.execute(
            insert,
            {
                "name": definition.name,
                "version": definition.version,
                "params": _dumps(definition.params),
                "params_sha256": definition.params_sha256,
                "basis": definition.basis,
                "inference": _dumps(definition.inference),
            },
        )
        stored = (
            await session.execute(
                load,
                {"name": definition.name, "version": definition.version},
            )
        ).scalar_one()
        if stored != definition.params_sha256:
            raise DefinitionDrift(
                f"{definition.name} {definition.version}: stored hash {stored} "
                f"differs from the code's {definition.params_sha256}; "
                "a definition change needs a new version"
            )


async def insert_run(
    session: AsyncSession,
    *,
    session_date: date,
    input_basis_at: datetime | None,
    last_good_receipt_at: datetime | None,
    definition_versions: Mapping[str, str],
    backfilled: bool,
    universe_basis: str,
    counts: Mapping[str, Any],
    undeterminable: Mapping[str, Any],
) -> tuple[int, datetime]:
    row = (
        await session.execute(
            _INSERT_RUN,
            {
                "session_date": session_date,
                "input_basis_at": input_basis_at,
                "last_good_receipt_at": last_good_receipt_at,
                "definition_versions": _dumps(dict(definition_versions)),
                "backfilled": backfilled,
                "universe_basis": universe_basis,
                "counts": _dumps(counts),
                "undeterminable": _dumps(undeterminable),
            },
        )
    ).one()
    return int(row.id), row.computed_at


async def insert_events(
    session: AsyncSession,
    *,
    run_id: int,
    session_date: date,
    first_captured_at: datetime,
    definition_versions: Mapping[str, str],
    events: Sequence[Event],
) -> int:
    """Insert events not already captured. Returns the number actually inserted."""
    inserted = 0
    statement = _INSERT_EVENT
    for event in events:
        result = await session.execute(
            statement,
            {
                "run_id": run_id,
                "session_date": session_date,
                "symbol": event.symbol,
                "signal": event.signal,
                "stage": event.stage,
                "definition_version": definition_versions[event.signal],
                "signal_values": _dumps(event.values),
                "first_captured_at": first_captured_at,
            },
        )
        inserted += int(result.rowcount or 0)
    return inserted


async def insert_provisional(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> int:
    if not rows:
        return 0
    payload = json.dumps(rows, default=lambda value: value.isoformat())
    result = await session.execute(
        text("""
            WITH inserted AS (
                INSERT INTO public.kr_signal_provisional (
                    session_date, evaluated_minute, symbol, venue, basis, signal,
                    definition_version, bar_minute, first_received_at, status, stage, reason,
                    baseline_exclusions
                )
                SELECT session_date, evaluated_minute, symbol, venue, basis, signal,
                       definition_version, bar_minute, first_received_at, status, stage, reason,
                       baseline_exclusions
                FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS p(
                    session_date date, evaluated_minute timestamptz, symbol text,
                    venue text, basis text, signal text, definition_version text,
                    bar_minute timestamptz, first_received_at timestamptz,
                    status text, stage text, reason text, baseline_exclusions jsonb
                )
                ON CONFLICT DO NOTHING
                RETURNING 1
            )
            SELECT count(*) FROM inserted
        """),
        {"payload": payload},
    )
    return int(result.scalar_one())
