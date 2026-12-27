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

logger = logging.getLogger(__name__)

# The first wait lets the process that placed a market order finish its own
# inline booking; each later one is counted from the previous attempt.
ATTEMPT_DELAYS_SECONDS = (5.0, 15.0, 60.0)
CLOSE_TIMEOUT_SECONDS = 20.0

_CLOSED_ROW_ACTIONS = frozenset({"marked_cancelled", "noop_terminal"})
_FILLED_ACTIONS = frozenset({"booked", "noop_already_booked"})


def _row_is_finished(row: dict[str, Any]) -> bool:
    if row.get("error"):
        return False
    action = row.get("action")
    return action in _CLOSED_ROW_ACTIONS or (
        row.get("verdict") == "filled" and action in _FILLED_ACTIONS
    )


def _log_finished(order_id: str, action: str | None) -> None:
    logger.info("Upbit fill booking finished: order_id=%s action=%s", order_id, action)


def _warn_unbooked(
    order_id: str, row: dict[str, Any], *, error: str | None = None
) -> None:
    logger.warning(
        "Upbit fill booking needs a check: order_id=%s verdict=%s action=%s "
        "reason_code=%s error=%s",
        order_id,
        row.get("verdict"),
        row.get("action"),
        row.get("reason_code"),
        error,
    )


class UpbitFillBookingRunner:
    """One booking task per order; kernel calls run one at a time."""

    def __init__(
        self,
        *,
        kernel: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._kernel = kernel or live_reconcile_orders_impl
        self._sleep = sleep
        self._kernel_lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task[bool]] = {}
        self._calling: str | None = None
        self._closing = False

    def submit(self, order_id: str) -> None:
        """Start booking one order. Never awaits and never raises."""
        if self._closing or not order_id:
            return
        active = self._tasks.get(order_id)
        if active is not None and not active.done():
            return
        task = asyncio.create_task(
            self._book(order_id), name=f"upbit-fill-booking-{order_id}"
        )
        self._tasks[order_id] = task
        task.add_done_callback(lambda done: self._forget(order_id, done))

    def _forget(self, order_id: str, task: asyncio.Task[bool]) -> None:
        if self._tasks.get(order_id) is task:
            del self._tasks[order_id]

    async def _call_kernel(self, order_id: str) -> dict[str, Any]:
        return await self._kernel(
            market="crypto",
            broker="upbit",
            order_id=order_id,
            dry_run=False,
            rung_sweep=False,
        )

    async def _book(self, order_id: str) -> bool:
        """Try one order up to three times. False means shutdown cut it short."""
        seen: dict[str, Any] | None = None  # the row as an attempt last saw it
        row: dict[str, Any] | None = None
        error: str | None = None
        failed = False
        for delay in ATTEMPT_DELAYS_SECONDS:
            if self._closing:
                return False
            await self._sleep(delay)
            row, error, failed = None, None, False
            try:
                async with self._kernel_lock:
                    if self._closing:
                        return False
                    self._calling = order_id
                    try:
                        result = await self._call_kernel(order_id)
                    finally:
                        self._calling = None
                if result.get("success"):
                    row = next(
                        (
                            item
                            for item in result["reconciled"]
                            if item.get("order_id") == order_id
                        ),
                        None,
                    )
                else:
                    failed = True
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                error, failed = type(exc).__name__, True

            if failed:
                continue
            if row is None:
                if seen is None:
                    continue
                # A booked partial cancel closes its row and may still need review.
                if seen.get("action") == "booked" and seen.get(
                    "requires_manual_review"
                ):
                    _warn_unbooked(order_id, seen)
                else:
                    _log_finished(order_id, "row_closed")
                return True
            seen = row
            if _row_is_finished(row):
                if row.get("requires_manual_review"):
                    _warn_unbooked(order_id, row)
                else:
                    _log_finished(order_id, row.get("action"))
                return True

        if row is None and not failed:
            # Placed outside auto_trader, or booked before this event.
            _log_finished(order_id, "no_open_row")
        else:
            _warn_unbooked(order_id, row or {}, error=error)
        return True

    async def close(self) -> None:
        """Stop accepting orders; let a running kernel call finish within the limit."""
        self._closing = True
        pending = {key: task for key, task in self._tasks.items() if not task.done()}
        running = None
        for order_id, task in pending.items():
            if order_id == self._calling:
                running = task
            else:
                task.cancel()
        if running is not None:
            await asyncio.wait({running}, timeout=CLOSE_TIMEOUT_SECONDS)
            running.cancel()  # does nothing when it has finished
        results = await asyncio.gather(*pending.values(), return_exceptions=True)
        unfinished = [
            order_id
            for order_id, result in zip(pending, results, strict=True)
            if result is not True
        ]
        if unfinished:
            logger.warning(
                "Upbit fill booking stopped with unfinished orders: order_ids=%s",
                ",".join(unfinished),
            )
