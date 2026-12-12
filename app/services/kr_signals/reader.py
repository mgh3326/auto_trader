"""Read model for ``GET /trading/api/kr-signals`` (hk 8600). SELECT only.

Rows come from the events table under the definition versions the date's latest
run used (or the latest run matching the requested version). A definition change
never rewrites or hides an older run's events. Each row says whether the symbol
is in the latest KR candidate-scoring run and with which rank.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kr_signals.definitions import SIGNALS, STAGES
from app.services.kr_signals.store import SignalMarket, signal_statement, table_prefix

_RUN_SQL = text(
    """
    WITH session_runs AS (
        SELECT id, session_date, computed_at, input_basis_at, last_good_receipt_at,
               definition_versions, backfilled, universe_basis, counts,
               count(*) OVER () AS run_count
        FROM research.kr_signal_runs
        WHERE session_date = :session_date
    )
    SELECT *
    FROM session_runs
    WHERE (
          CAST(:version AS text) IS NULL OR EXISTS (
              SELECT 1
              FROM jsonb_each_text(definition_versions) AS definition(signal, version)
              WHERE definition.version = :version
                AND (CAST(:signal AS text) IS NULL OR definition.signal = :signal)
          )
      )
    ORDER BY computed_at DESC, id DESC
    LIMIT 1
    """
)

_SCORING_SQL = text(
    """
    WITH latest AS (
        SELECT id, cutoff_at, stored_at, payload
        FROM review.candidate_scoring_runs
        WHERE market = 'kr'
        ORDER BY cutoff_at DESC, stored_at DESC, id DESC
        LIMIT 1
    )
    SELECT latest.id::text AS run_id, latest.cutoff_at, latest.stored_at,
           board.name AS board, e ->> 'symbol' AS symbol, e ->> 'rank' AS rank
    FROM latest
    LEFT JOIN LATERAL (
        VALUES ('buy', latest.payload -> 'buy'), ('sell', latest.payload -> 'sell')
    ) AS board(name, rows) ON TRUE
    LEFT JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(board.rows) = 'array'
             THEN board.rows ELSE '[]'::jsonb END
    ) AS e ON (e ->> 'symbol') = ANY(:symbols)
    """
)


def _iso(value: object) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def version_clause(
    versions: Mapping[str, str], explicit: str | None
) -> tuple[str, dict[str, Any]]:
    """SQL condition and params selecting events of the effective versions."""
    if explicit is not None:
        return "e.definition_version = :version", {"version": explicit}
    if not versions:
        return "FALSE", {}
    parts = []
    params: dict[str, Any] = {}
    for index, (signal, version) in enumerate(sorted(versions.items())):
        parts.append(f"(e.signal = :vs{index} AND e.definition_version = :vv{index})")
        params[f"vs{index}"] = signal
        params[f"vv{index}"] = version
    return "(" + " OR ".join(parts) + ")", params


def shape_counts(rows: Sequence[Any]) -> dict[str, dict[str, int]]:
    """``{signal: {stage: n}}`` with every known stage present (zero if none)."""
    counts: dict[str, dict[str, int]] = {
        signal: dict.fromkeys(STAGES[signal], 0) for signal in SIGNALS
    }
    for row in rows:
        counts.setdefault(row.signal, {})[row.stage] = int(row.n)
    return counts


def candidate_presence(
    rows: Sequence[Any], symbols: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Per symbol: in the latest scoring run, on which board, with which rank.

    A symbol on both boards reports the buy board. A rank that is not an integer
    (unranked row) is reported as ``None``; membership is still ``True``.
    """
    present: dict[str, dict[str, Any]] = {
        symbol: {"in_latest_run": False, "board": None, "rank": None}
        for symbol in symbols
    }
    for row in rows:
        if row.symbol is None or row.symbol not in present:
            continue
        rank: int | None
        try:
            rank = int(row.rank) if row.rank is not None else None
        except (TypeError, ValueError):
            rank = None
        current = present[row.symbol]
        if current["in_latest_run"] and current["board"] == "buy":
            continue
        present[row.symbol] = {
            "in_latest_run": True,
            "board": row.board,
            "rank": rank,
        }
    return present


def shape_run(row: Any) -> dict[str, Any]:
    return {
        "run_id": row.id,
        "session_date": _iso(row.session_date),
        "computed_at": _iso(row.computed_at),
        "input_basis_at": _iso(row.input_basis_at),
        "last_good_receipt_at": _iso(row.last_good_receipt_at),
        "definition_versions": row.definition_versions,
        "backfilled": bool(row.backfilled),
        "universe_basis": row.universe_basis,
        "counts": row.counts,
        "run_count": int(row.run_count),
    }


def shape_event(row: Any, candidate: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "basis": "confirmed",
        "symbol": row.symbol,
        "name": row.name,
        "exchange": row.exchange,
        "signal": row.signal,
        "stage": row.stage,
        "definition_version": row.definition_version,
        "values": row.signal_values,
        "first_captured_at": _iso(row.first_captured_at),
        "run_id": row.run_id,
        "backfilled": bool(row.backfilled),
        "candidate": dict(candidate),
    }


async def read_signals(
    session: AsyncSession,
    day: date,
    *,
    signal: str | None = None,
    stage: str | None = None,
    limit: int | None = 100,
    offset: int = 0,
    version: str | None = None,
    basis: str = "confirmed",
    market: SignalMarket = "kr",
) -> dict[str, Any]:
    if basis == "provisional":
        if market == "coin":
            raise ValueError("coin signals require confirmed basis")
        if limit is None:
            raise ValueError("provisional reads require a limit")
        return await read_provisional(
            session,
            day,
            signal=signal,
            stage=stage,
            limit=limit,
            offset=offset,
            version=version,
        )
    run_row = (
        await session.execute(
            signal_statement(_RUN_SQL, market),
            {"session_date": day, "version": version, "signal": signal},
        )
    ).first()
    run = shape_run(run_row) if run_row is not None else None
    versions: Mapping[str, str] = (
        run_row.definition_versions if run_row is not None else {}
    )
    condition, vparams = version_clause(versions, version)
    base_params: dict[str, Any] = {"session_date": day, **vparams}

    tables = table_prefix(market)
    identity = (
        "NULL AS name, 'Upbit' AS exchange"
        if market == "coin"
        else "u.name, u.exchange"
    )
    universe_join = (
        "LEFT JOIN public.kr_symbol_universe u ON u.symbol = e.symbol"
        if market == "kr"
        else ""
    )
    count_rows = (
        await session.execute(
            text(
                f"""
                SELECT e.signal, e.stage, count(*) AS n
                FROM {tables}events e
                WHERE e.session_date = :session_date AND {condition}
                GROUP BY e.signal, e.stage
                """
            ),
            base_params,
        )
    ).all()
    counts = shape_counts(count_rows)

    filters = ""
    params = dict(base_params)
    if signal is not None:
        filters += " AND e.signal = :signal"
        params["signal"] = signal
    if stage is not None:
        filters += " AND e.stage = :stage"
        params["stage"] = stage
    total = (
        await session.execute(
            text(
                f"""
                SELECT count(*) FROM {tables}events e
                WHERE e.session_date = :session_date AND {condition}{filters}
                """
            ),
            params,
        )
    ).scalar_one()
    event_rows = (
        await session.execute(
            text(
                f"""
                SELECT e.symbol, {identity}, e.signal, e.stage,
                       e.definition_version, e.signal_values, e.first_captured_at,
                       e.run_id, r.backfilled
                FROM {tables}events e
                JOIN {tables}runs r ON r.id = e.run_id
                {universe_join}
                WHERE e.session_date = :session_date AND {condition}{filters}
                ORDER BY CASE e.signal WHEN 'high52' THEN 1 WHEN 'vol' THEN 2
                                       ELSE 3 END,
                         e.stage, e.symbol
                LIMIT :limit OFFSET :offset
                """
            ),
            {**params, "limit": limit, "offset": offset},
        )
    ).all()
    symbols = sorted({row.symbol for row in event_rows})
    scoring_rows = (
        (await session.execute(_SCORING_SQL, {"symbols": symbols})).all()
        if market == "kr"
        else []
    )
    scoring_run = None
    if scoring_rows:
        head = scoring_rows[0]
        scoring_run = {
            "run_id": head.run_id,
            "cutoff_at": _iso(head.cutoff_at),
            "stored_at": _iso(head.stored_at),
        }
    presence = candidate_presence(scoring_rows, symbols)
    return {
        "run": run,
        "definition_version_filter": version,
        "counts": counts,
        "total": int(total),
        "limit": limit,
        "offset": offset,
        "candidate_scoring_run": scoring_run,
        "signals": [shape_event(row, presence[row.symbol]) for row in event_rows],
    }


_PROVISIONAL = text("""
    WITH latest AS (
        SELECT max(evaluated_minute) AS minute
        FROM research.kr_signal_provisional
        WHERE session_date = :day
          AND (CAST(:version AS text) IS NULL OR definition_version = :version)
    ), matches AS (
        SELECT p.*
        FROM research.kr_signal_provisional p, latest
        WHERE p.session_date = :day AND p.evaluated_minute = latest.minute
          AND (CAST(:version AS text) IS NULL OR p.definition_version = :version)
          AND (CAST(:signal AS text) IS NULL OR p.signal = :signal)
          AND (CAST(:stage AS text) IS NULL OR p.stage = :stage)
    )
    SELECT (SELECT count(*) FROM matches) AS total, latest.minute,
           COALESCE((
               SELECT jsonb_agg(to_jsonb(page) ORDER BY symbol, venue, definition_version)
               FROM (
                   SELECT * FROM matches
                   ORDER BY symbol, venue, definition_version
                   LIMIT :limit OFFSET :offset
               ) page
           ), '[]'::jsonb) AS signals
    FROM latest
""")


async def read_provisional(
    session: AsyncSession,
    day: date,
    *,
    signal: str | None,
    stage: str | None,
    limit: int,
    offset: int,
    version: str | None,
) -> dict[str, Any]:
    row = (
        await session.execute(
            _PROVISIONAL,
            {
                "day": day,
                "signal": signal,
                "stage": stage,
                "limit": limit,
                "offset": offset,
                "version": version,
            },
        )
    ).one()
    return {
        "basis": "provisional",
        "evaluated_minute": _iso(row.minute),
        "definition_version_filter": version,
        "total": row.total,
        "limit": limit,
        "offset": offset,
        "signals": row.signals,
    }
