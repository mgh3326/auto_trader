"""Fail-open Discord alerts for the live pilots (hk 7441).

Kinds: ``fill``, ``kill``, ``unresolved_leg``, ``exit_refused``. Everything
goes to the ops webhook ``settings.discord_webhook_alerts`` through the leaf
transport ``app/core/discord_transport.py`` — the same path
``autonomous_order_alerts`` uses. An unset webhook, a send failure, or a
missing event loop is a silent no-op: alerting never raises and never changes
a run's return code.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Any

import httpx

from app.core.discord_transport import send_discord_embed_single

logger = logging.getLogger(__name__)

ALERT_KINDS = ("fill", "kill", "unresolved_leg", "exit_refused")

_TIMEOUT_SECONDS = 5.0
_sent: set[tuple[str, str]] = set()
_pending: set[asyncio.Task[None]] = set()


async def finish_alerts[T](run: Awaitable[T]) -> T:
    """Drain queued delivery after a CLI completes its broker work."""
    try:
        return await run
    finally:
        tasks = [
            task for task in _pending if task.get_loop() is asyncio.get_running_loop()
        ]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=_TIMEOUT_SECONDS)
            for task in pending:
                task.cancel()


def _configured_webhook() -> str | None:
    from app.core.config import settings

    return settings.discord_webhook_alerts


def alert(
    kind: str,
    summary: str,
    *,
    event_key: str,
    fields: dict[str, Any] | None = None,
) -> bool:
    """Fire-and-forget ops alert. Returns False when suppressed/failed."""
    try:
        webhook = _configured_webhook()
        if not webhook or (kind, event_key) in _sent:
            return False
        _sent.add((kind, event_key))
        embed = {
            "title": f"[pilot-safety] {kind}",
            "description": summary,
            "fields": [
                {"name": str(k), "value": str(v), "inline": True}
                for k, v in (fields or {}).items()
            ][:25],
        }
        coro = _send(webhook, embed)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
        else:
            task = loop.create_task(coro)
            _pending.add(task)
            task.add_done_callback(_pending.discard)
        return True
    except Exception:
        logger.warning("pilot safety alert suppressed")
        return False


async def _send(webhook: str, embed: dict[str, Any]) -> None:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            await send_discord_embed_single(
                http_client=client, webhook_url=webhook, embed=embed
            )
    except Exception:
        logger.warning("pilot safety Discord send failed")
