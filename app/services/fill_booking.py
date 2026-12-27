"""Retry single-order booking outside the event receiver."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

# The first wait lets the process that placed a market order finish its own
# inline booking; each later one is counted from the previous attempt.
ATTEMPT_DELAYS_SECONDS = (5.0, 15.0, 60.0)
CLOSE_TIMEOUT_SECONDS = 20.0


class FillBookingRunner:
    """One booking task per order; kernel calls run one at a time."""

    def __init__(
        self,
        *,
        kernel: Callable[[str], Awaitable[dict[str, Any]]],
        row_is_finished: Callable[[dict[str, Any]], bool],
        label: str,
        logger: logging.Logger,
        check_all_rows: bool = False,
        capacity: int | None = None,
        close_timeout: float = CLOSE_TIMEOUT_SECONDS,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._kernel = kernel
        self._row_is_finished = row_is_finished
        self._label = label
        self._logger = logger
        self._check_all_rows = check_all_rows
        self._capacity = capacity
        self._close_timeout = close_timeout
        self._sleep = sleep
        self._kernel_lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task[bool]] = {}
        self._calling: str | None = None
        self._closing = False

    def submit(
        self, order_id: str
    ) -> Literal["accepted", "already_running", "refused"]:
        """Start booking one order. Never awaits and never raises."""
        if self._closing or not order_id:
            return "refused"
        active = self._tasks.get(order_id)
        if active is not None and not active.done():
            return "already_running"
        if self._capacity is not None and len(self._tasks) >= self._capacity:
            if sum(not task.done() for task in self._tasks.values()) >= self._capacity:
                return "refused"
        task = asyncio.create_task(
            self._book(order_id), name=f"{self._label.lower()}-fill-booking-{order_id}"
        )
        self._tasks[order_id] = task
        task.add_done_callback(lambda done: self._forget(order_id, done))
        return "accepted"

    def _forget(self, order_id: str, task: asyncio.Task[bool]) -> None:
        if self._tasks.get(order_id) is task:
            del self._tasks[order_id]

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
                        result = await self._kernel(order_id)
                    finally:
                        self._calling = None
                if result.get("success"):
                    for item in result["reconciled"]:
                        if item.get("order_id") != order_id:
                            continue
                        if row is None or item.get("requires_manual_review"):
                            row = item
                        if not self._check_all_rows or not self._row_is_finished(item):
                            row = item
                            break
                else:
                    failed = True
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                error, failed = type(exc).__name__, True

            if failed:
                continue
            if row is None:
                if seen is None:
                    continue
                # A Toss anomaly can leave the open rows before review.
                action = seen.get("action")
                if action == "requires_manual_review" or (
                    action == "booked" and seen.get("requires_manual_review")
                ):
                    self._warn_unbooked(order_id, seen)
                else:
                    self._log_finished(order_id, "row_closed")
                return True
            seen = row
            if self._row_is_finished(row):
                if row.get("requires_manual_review"):
                    self._warn_unbooked(order_id, row)
                else:
                    self._log_finished(order_id, row.get("action"))
                return True

        if row is None and not failed:
            # Placed outside auto_trader, or booked before this event.
            self._log_finished(order_id, "no_open_row")
        else:
            self._warn_unbooked(order_id, row or {}, error=error)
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
            await asyncio.wait({running}, timeout=self._close_timeout)
            running.cancel()  # does nothing when it has finished
        results = await asyncio.gather(*pending.values(), return_exceptions=True)
        unfinished = [
            order_id
            for order_id, result in zip(pending, results, strict=True)
            if result is not True
        ]
        if unfinished:
            self._logger.warning(
                f"{self._label} fill booking stopped with unfinished orders: order_ids=%s",
                ",".join(unfinished),
            )

    def _log_finished(self, order_id: str, action: str | None) -> None:
        self._logger.info(
            f"{self._label} fill booking finished: order_id=%s action=%s",
            order_id,
            action,
        )

    def _warn_unbooked(
        self, order_id: str, row: dict[str, Any], *, error: str | None = None
    ) -> None:
        self._logger.warning(
            f"{self._label} fill booking needs a check: order_id=%s verdict=%s action=%s "
            "reason_code=%s error=%s",
            order_id,
            row.get("verdict"),
            row.get("action"),
            row.get("reason_code"),
            error,
        )
