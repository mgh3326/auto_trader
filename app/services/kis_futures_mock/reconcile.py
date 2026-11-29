"""Manual, read-only broker history fetch and optional ledger booking."""

from __future__ import annotations

from typing import Any

from . import constants as C
from .ledger_service import FuturesMockOrderLedgerService
from .place import default_deps


async def reconcile_futures_mock_day(
    *, trading_day: str, commit: bool
) -> dict[str, Any]:
    import os

    from app.core.db import AsyncSessionLocal

    C.assert_limits_locked()
    if commit and os.environ.get(C.ENABLED_ENV) != "true":
        return {"status": "refused", "reason": "env_gate_disabled"}
    deps = default_deps()
    client = deps.new_order_client()
    carry_history = carry_error = None
    try:
        # The day's own evidence is required; a failed read books nothing.
        history = await client.daily_history(
            account=deps.account_no(), trading_day=trading_day
        )
        async with AsyncSessionLocal() as db:
            plan = await FuturesMockOrderLedgerService(db).reconcile_day(
                trading_day=trading_day, history=history
            )
        carry_from = min(
            (item["carry_from"] for item in plan if "carry_from" in item),
            default=None,
        )
        if carry_from is not None:
            try:
                carry_history = await client.daily_history(
                    account=deps.account_no(),
                    trading_day=trading_day,
                    start_day=carry_from,
                )
            except Exception as exc:  # noqa: BLE001 - only the carried close waits
                carry_error = type(exc).__name__
    finally:
        await client.close()
    # Both reads are done before the committing session takes any lock; it
    # decides again from the rows it locks.
    async with AsyncSessionLocal() as db:
        orders = await FuturesMockOrderLedgerService(db).reconcile_day(
            trading_day=trading_day,
            history=history,
            commit=commit,
            carry_history=carry_history,
            carry_from=carry_from,
        )
    result = {
        "status": "accepted" if commit else "preview",
        "trading_day": trading_day,
        "orders": orders,
    }
    if carry_error is not None:
        result["carry_history_unavailable"] = carry_error
    return result
