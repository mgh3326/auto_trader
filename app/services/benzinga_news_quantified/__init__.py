"""Benzinga NewsQuantified ingestion into market_events (hk 7188).

One row per (article, symbol) with ``source = "benzinga"`` and
``category = "news_reaction"``: the news item's publish and receive times as the
provider wrote them and the price reaction measured around it.

Every run is gated: ``BENZINGA_CALENDARS_ENABLED`` must be exactly ``"true"``
and ``BENZINGA_API_KEY`` must hold the key. No scheduler, order or MCP path
reaches this package.
"""

from __future__ import annotations

__all__ = ["client", "ingestion", "normalizer"]
