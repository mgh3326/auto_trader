"""Read model for ``GET /trading/api/kr-swing/signals`` (hk 8231).

SELECT only. Each signal carries its outcome rows as stored; a signal with no
horizon-20 row yet is ``observing`` and is never shown as a result.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SIGNALS_SQL = text(
    """
    SELECT s.id, s.rule_version, s.session_date, s.symbol, s.grp, s.display_only,
           s.close, s.conditions, s.capture_time, s.capture_source,
           s.first_enterable_at, s.universe_basis,
           o.kind, o.horizon, o.fill_status, o.entry_session, o.entry_price,
           o.exit_session, o.net_return, o.mfe, o.mae, o.touch_result,
           o.touch_session
    FROM research.kr_swing_signals s
    LEFT JOIN research.kr_swing_outcomes o ON o.signal_id = s.id
    WHERE s.session_date = :session_date
    ORDER BY s.symbol, s.grp, s.id, o.kind, o.horizon
    """
)


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _iso(value: object) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else _text(value)


def group_rows(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """Fold the joined rows into one record per signal, in stored order."""
    signals: dict[int, dict[str, Any]] = {}
    for row in rows:
        record = signals.get(row.id)
        if record is None:
            record = {
                "signal_id": row.id,
                "rule_version": row.rule_version,
                "session_date": _iso(row.session_date),
                "symbol": row.symbol,
                "group": row.grp,
                "display_only": bool(row.display_only),
                "close": _text(row.close),
                "conditions": row.conditions,
                "capture_time": _iso(row.capture_time),
                "capture_source": row.capture_source,
                "first_enterable_at": _iso(row.first_enterable_at),
                "universe_basis": row.universe_basis,
                "outcomes": [],
            }
            signals[row.id] = record
        if row.kind is not None:
            record["outcomes"].append(
                {
                    "kind": row.kind,
                    "horizon": row.horizon,
                    "fill_status": row.fill_status,
                    "entry_session": _iso(row.entry_session),
                    "entry_price": _text(row.entry_price),
                    "exit_session": _iso(row.exit_session),
                    "net_return": _text(row.net_return),
                    "mfe": _text(row.mfe),
                    "mae": _text(row.mae),
                    "touch_result": row.touch_result,
                    "touch_session": _iso(row.touch_session),
                }
            )
    for record in signals.values():
        finished = any(item["kind"] == "first_touch" for item in record["outcomes"])
        record["status"] = "completed" if finished else "observing"
    return list(signals.values())


async def read_signals(session: AsyncSession, day: date) -> list[dict[str, Any]]:
    result = await session.execute(_SIGNALS_SQL, {"session_date": day})
    return group_rows(result.all())
