"""DEFAULT-profile read of stored candidate rankings."""

from typing import Annotated, Any
from uuid import UUID

from pydantic import Field

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.services.candidate_scoring.attempts import candidates_with_status
from app.services.candidate_scoring.level_plans import attach_derived_plans
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.ranking import BOARDS
from app.services.candidate_scoring.runs import read_run


async def get_candidate_scoring(
    market: Market,
    run_id: UUID | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
) -> dict[str, Any]:
    """Read ranked boards and factors from a saved scoring run.

    Boards: buy, sell (reduce confirmed non-parking holdings), cash_raising
    (parking holdings as funding for ranked buys), futures_close and
    futures_short (the USD-M futures market). board_states explains held or empty boards.

    scoring_status says how fresh the market's board is: its latest stored run
    (session, cutoff, price_basis_at, last_input_received_at) and the latest
    build attempt, including a failure newer than that run.

    각 보드 행의 `level_plan`에는 해당 행의 매수·감축 계획만 간결하게 담고 `level_plan_reason`에는 부재 사유를 표시합니다.
    """
    if not settings.candidate_scoring_enabled:
        return {"error_code": "candidate_scoring_disabled"}
    async with AsyncSessionLocal() as db:
        run = await read_run(db, market, run_id)
        if run is None:
            return {"error_code": "candidate_scoring_run_not_found"}
        result = await candidates_with_status(db, market, run, limit)
        boards = {
            board: [dict(row) for row in result[board]]
            for board in BOARDS
            if isinstance(result.get(board), list)
        }
        result.update(boards)
        _, attached = await attach_derived_plans(db, run, boards)
        for board, rows in boards.items():
            for row, (plan, reason) in zip(rows, attached[board], strict=True):
                row["level_plan"] = _compact_plan(plan)
                row["level_plan_reason"] = reason
        return result


def _compact_plan(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    if plan is None:
        return None
    compact = {
        key: plan.get(key)
        for key in (
            "plan_id",
            "plan_version",
            "side",
            "row_kind",
            "state",
            "reason_code",
            "account_type",
            "mock_only",
            "trigger",
            "order_price",
            "quantity",
            "notional",
            "stop_price",
            "sell_target_price",
            "invalidation_price",
            "support_price",
            "resistance_price",
            "valid_until",
            "data_cutoff",
        )
    }
    compact["account_type"] = (
        "live"
        if not plan["mock_only"]
        else "demo"
        if plan["market"] == "binance"
        else "mock"
    )
    for field in ("trigger", "order_price"):
        value = compact[field]
        if value is not None:
            fields = (
                ("kind", "params")
                if field == "trigger"
                else ("method", "lower_bound", "upper_bound")
            )
            compact[field] = {key: value.get(key) for key in fields}
    compact["derived_after_cutoff"] = True
    if plan.get("side") == "reduce":
        long_horizon = plan.get("long_horizon") or {}
        held = plan.get("held")
        compact.update(
            judgement=long_horizon.get("judgement"),
            thesis_state=long_horizon.get("thesis_state"),
            next_review_date=long_horizon.get("next_review_date"),
            held=(
                {key: held.get(key) for key in ("decision", "reason")}
                if held is not None
                else None
            ),
        )
    return compact


def register_candidate_scoring(mcp: Any) -> None:
    mcp.tool()(get_candidate_scoring)
