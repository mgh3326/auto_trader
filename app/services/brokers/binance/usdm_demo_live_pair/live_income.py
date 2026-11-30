"""Read-only live income evidence for the pair report (hk 7516).

Uses the P4 readiness client, whose only order endpoint is never called here.
Commission and realized PnL are attributed to one live fill by a ±2 s window
around its ``updateTime`` (the income endpoint has no order id). Funding is
attributed to the holding window of a P4 entry, from the entry's update time to
its last exit. Incomplete or ambiguous income is reported as unknown.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action
from app.services.brokers.binance.usdm_demo_live_pair.report import group_live_positions

WINDOW_MS = 2_000
INCOME_PATH = "/fapi/v1/income"
INCOME_LIMIT = 1000


class IncomeReader(Protocol):
    async def request(self, path: str, *, fields: dict[str, str]) -> object: ...


class LiveIncomeUnavailable(ValueError):
    """Live income could not be read completely; the field stays unknown."""


async def _rows(
    reader: IncomeReader, symbol: str, kind: str, start_ms: int, end_ms: int
) -> list[dict[str, Any]]:
    body = await reader.request(
        INCOME_PATH,
        fields={
            "symbol": symbol,
            "incomeType": kind,
            "startTime": str(start_ms),
            "endTime": str(end_ms),
            "limit": str(INCOME_LIMIT),
        },
    )
    if not isinstance(body, list) or len(body) >= INCOME_LIMIT:
        raise LiveIncomeUnavailable("live income window incomplete")
    rows: list[dict[str, Any]] = []
    for row in body:
        if (
            not isinstance(row, dict)
            or row.get("incomeType") != kind
            or row.get("symbol") != symbol
            or row.get("asset") != "USDT"
        ):
            raise LiveIncomeUnavailable("live income row identity mismatch")
        try:
            Decimal(str(row["income"]))
        except (InvalidOperation, KeyError):
            raise LiveIncomeUnavailable("live income amount unparseable") from None
        rows.append(row)
    return rows


def _sum(rows: list[dict[str, Any]]) -> Decimal:
    return sum((Decimal(str(row["income"])) for row in rows), Decimal(0))


def holding_window(
    action: P4Action, actions: Sequence[P4Action]
) -> tuple[int, int] | None:
    """The entry's update time to its last exit, when ``action`` heads a group."""
    for group in group_live_positions(actions):
        if group[0].claim_key == action.claim_key:
            return group[0].live_update_time, group[-1].live_update_time
    return None


async def live_leg_evidence(
    reader: IncomeReader, action: P4Action, actions: Sequence[P4Action]
) -> dict[str, Any]:
    try:
        start = action.live_update_time - WINDOW_MS
        end = action.live_update_time + WINDOW_MS
        commission = await _rows(reader, action.symbol, "COMMISSION", start, end)
        realized = await _rows(reader, action.symbol, "REALIZED_PNL", start, end)
        result: dict[str, Any] = {
            "fee": str(-_sum(commission)),
            "realized_pnl": str(_sum(realized)),
            "evidence": "time_window_2s",
        }
        window = holding_window(action, actions)
        if window is not None:
            funding = await _rows(
                reader, action.symbol, "FUNDING_FEE", window[0], window[1]
            )
            result["funding"] = str(_sum(funding))
        return result
    except LiveIncomeUnavailable as exc:
        return {"evidence": f"unavailable:{exc}"}
