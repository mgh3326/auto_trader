"""Track live-submit work that may outlive an individual HTTP request."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)
_LIVE_TASKS: set[asyncio.Future[Any]] = set()
_SHUTDOWN_CALLBACKS: dict[asyncio.Future[Any], Callable[[], object]] = {}
_STOPPING = False


def begin_live_shutdown() -> None:
    """Revoke unsent work synchronously, including before request draining."""
    global _STOPPING
    _STOPPING = True
    for callback in tuple(_SHUTDOWN_CALLBACKS.values()):
        callback()


def track_live_task[T](
    awaitable: Awaitable[T], *, before_shutdown: Callable[[], object] | None = None
) -> asyncio.Future[T]:
    task = asyncio.ensure_future(awaitable)
    _LIVE_TASKS.add(task)
    if before_shutdown is not None:
        _SHUTDOWN_CALLBACKS[task] = before_shutdown
        if _STOPPING:
            before_shutdown()

    def finished(done: asyncio.Future[Any]) -> None:
        _LIVE_TASKS.discard(done)
        _SHUTDOWN_CALLBACKS.pop(done, None)
        if done.cancelled():
            return
        exc = done.exception()
        if exc is not None:
            logger.error(
                "kis live background task failed: error_class=%s", type(exc).__name__
            )

    task.add_done_callback(finished)
    return task


async def settle_within[T](
    awaitable: Awaitable[T], *, seconds: float, grace: float
) -> T:
    """Cancel overdue cleanup and retain it if cancellation itself stalls."""
    task = track_live_task(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if done:
            return task.result()
        task.cancel()
        await asyncio.wait({task}, timeout=grace)
        raise TimeoutError("live post-send cleanup exceeded deadline")
    except asyncio.CancelledError:
        task.cancel()
        raise


async def drain_live_tasks(*, timeout: float = 8.0) -> None:
    """Give current live work a bounded shutdown interval."""
    begin_live_shutdown()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        tasks = {
            task for task in _LIVE_TASKS if task.get_loop() is loop and not task.done()
        }
        if not tasks:
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.wait(
            tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
        )
    pending = {
        task for task in _LIVE_TASKS if task.get_loop() is loop and not task.done()
    }
    for task in pending:
        callback = _SHUTDOWN_CALLBACKS.get(task)
        if callback is not None:
            callback()
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=0.1)
