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
from typing import Any

import httpx

from app.core.config import settings
from app.core.discord_transport import send_discord_embed_single

logger = logging.getLogger(__name__)

ALERT_KINDS = ("fill", "kill", "unresolved_leg", "exit_refused")

_TIMEOUT_SECONDS = 5.0
_sent: set[tuple[str, str]] = set()


def alert(
    kind: str,
    summary: str,
    *,
    event_key: str,
    fields: dict[str, Any] | None = None,
) -> bool:
    """Fire-and-forget ops alert. Returns False when suppressed/failed."""
    try:
        webhook = settings.discord_webhook_alerts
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
            loop.create_task(coro)
        return True
    except Exception:
        logger.exception("pilot_safety alert suppressed")
        return False


async def _send(webhook: str, embed: dict[str, Any]) -> None:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            await send_discord_embed_single(
                http_client=client, webhook_url=webhook, embed=embed
            )
    except Exception:
        logger.exception("pilot_safety discord send failed")
