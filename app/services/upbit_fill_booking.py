"""Book one finished Upbit order through the reconcile kernel (hk 11171).

The websocket receive loop awaits its callback for every message, so the booking
runs in one background task per order. The kernel keeps every evidence rule; this
module only decides when to call it again.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.mcp_server.tooling.live_order_ledger import live_reconcile_orders_impl
from app.services.fill_booking import CLOSE_TIMEOUT_SECONDS, FillBookingRunner

logger = logging.getLogger(__name__)

_CLOSED_ROW_ACTIONS = frozenset({"marked_cancelled", "noop_terminal"})
_FILLED_ACTIONS = frozenset({"booked", "noop_already_booked"})


def _row_is_finished(row: dict[str, Any]) -> bool:
    if row.get("error"):
        return False
    action = row.get("action")
    return action in _CLOSED_ROW_ACTIONS or (
        row.get("verdict") == "filled" and action in _FILLED_ACTIONS
    )


class UpbitFillBookingRunner(FillBookingRunner):
    def __init__(
        self,
        *,
        kernel: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        reconcile = kernel or live_reconcile_orders_impl
        super().__init__(
            kernel=lambda order_id: reconcile(
                market="crypto",
                broker="upbit",
                order_id=order_id,
                dry_run=False,
                rung_sweep=False,
            ),
            row_is_finished=_row_is_finished,
            label="Upbit",
            logger=logger,
            sleep=sleep,
            close_timeout=CLOSE_TIMEOUT_SECONDS,
        )
