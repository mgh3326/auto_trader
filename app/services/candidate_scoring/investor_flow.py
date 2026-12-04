"""Point-in-time observations from immutable Toss investor rank lists."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.ranking import Observation
from app.services.collection_usage import record_collection_reader_hits

SOURCE = "research.toss_investor_ranking_snapshots"
_SNAPSHOTS = text(f"""
    WITH classified AS (
        SELECT id, investor, side, ranked_at, first_received_at, provisional,
               CASE
                   WHEN ranked_at < :day_start THEN 'prior'
                   WHEN ranked_at < :cutoff AND first_received_at < :cutoff
                       THEN 'usable'
                   ELSE 'unproven'
               END AS timing
        FROM {SOURCE}
        WHERE investor IN ('foreign', 'institution')
          AND ranked_at < :day_end
          AND (ranked_at >= :day_start OR first_received_at < :cutoff)
    ), latest AS (
        SELECT DISTINCT ON (investor, side, timing) *
        FROM classified
        ORDER BY investor, side, timing, ranked_at DESC
    )
    SELECT s.*, r.symbol, r.amount_krw
    FROM latest s
    LEFT JOIN research.toss_investor_ranking_rows r
      ON r.snapshot_id = s.id AND r.symbol IN :symbols
""").bindparams(bindparam("symbols", expanding=True))
_FIRST = text(f"""
    SELECT (min(ranked_at) AT TIME ZONE 'Asia/Seoul')::date
    FROM {SOURCE}
    WHERE investor IN ('foreign', 'institution')
      AND ranked_at < :cutoff AND first_received_at < :cutoff
""")
_KST = ZoneInfo("Asia/Seoul")
_Reason = Literal["not_collected", "time_unproven", "stale"]


def flow_decisions(
    rows: Sequence[Mapping[str, Any]], symbols: Sequence[str]
) -> tuple[dict[str, Observation], dict[str, _Reason], dict[str, bool], int]:
    """Require a reported signed net amount from each investor.

    Both side lists must be available for each investor. A signed net amount
    on one side supplies evidence on its own. An investor absent from both
    sides, or present on both (conflicting snapshots), has unknown net flow.
    """
    current = [row for row in rows if row["timing"] == "usable"]
    current_lists = {(row["investor"], row["side"]) for row in current}
    complete = len(current_lists) == 4
    loaded = {row["symbol"] for row in rows if row["symbol"] is not None}
    by_symbol: dict[str, list[Mapping[str, Any]]] = {}
    for row in current:
        if row["symbol"] is not None:
            by_symbol.setdefault(row["symbol"], []).append(row)

    observations: dict[str, Observation] = {}
    reasons: dict[str, _Reason] = {}
    provisional: dict[str, bool] = {}
    unproven = {row["symbol"] for row in rows if row["timing"] == "unproven"}
    prior = {row["symbol"] for row in rows if row["timing"] == "prior"}
    late_lists = {
        (row["investor"], row["side"]) for row in rows if row["timing"] == "unproven"
    }
    ranked_at = max((r["ranked_at"] for r in current), default=None)
    received_at = max((r["first_received_at"] for r in current), default=None)
    for symbol in symbols:
        entries = by_symbol.get(symbol, [])
        if (
            complete
            and len(entries) == 2
            and len({r["investor"] for r in entries}) == 2
        ):
            net = sum(
                (
                    r["amount_krw"] if r["side"] == "buy" else -r["amount_krw"]
                    for r in entries
                ),
                Decimal(0),
            )
            observations[symbol] = Observation(
                net,
                ranked_at,
                received_at,
                SOURCE,
            )
            provisional[symbol] = any(r["provisional"] for r in entries)
        elif symbol in unproven or (entries and late_lists - current_lists):
            reasons[symbol] = "time_unproven"
        elif symbol in prior and not complete:
            reasons[symbol] = "stale"
        else:
            reasons[symbol] = "not_collected"
    return observations, reasons, provisional, len(loaded)


async def read_investor_flow(
    db: AsyncSession, cutoff: datetime, symbols: Sequence[str]
) -> tuple[
    dict[str, Observation], dict[str, _Reason], dict[str, bool], int, date | None
]:
    await record_collection_reader_hits(
        "toss_investor_ranking_snapshots", "toss_investor_ranking_rows", kind="strategy"
    )
    start = cutoff.astimezone(_KST).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        (
            await db.execute(
                _SNAPSHOTS,
                {
                    "symbols": list(symbols),
                    "cutoff": cutoff,
                    "day_start": start,
                    "day_end": start + timedelta(days=1),
                },
            )
        )
        .mappings()
        .all()
    )
    first = (await db.execute(_FIRST, {"cutoff": cutoff})).scalar()
    observations, reasons, provisional, loaded = flow_decisions(rows, symbols)
    return observations, reasons, provisional, loaded, first
