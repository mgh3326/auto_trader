"""Read-only view over TossReadClient: only the three KR trend reads are exposed."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from app.core.config import settings
from app.services.brokers.toss.client import TossReadClient
from app.services.brokers.toss.dto import TossTradingTrendPage


class KrShortCreditReadView:
    """The collector's only route to Toss; order and account methods stay unreachable."""

    def __init__(self, client: TossReadClient) -> None:
        self._client = client

    async def short_selling(
        self, symbol: str, *, count: int, until: date | None
    ) -> TossTradingTrendPage:
        return await self._client.stock_short_selling(
            symbol, count=count, until=_until_text(until)
        )

    async def securities_lending(
        self, symbol: str, *, count: int, until: date | None
    ) -> TossTradingTrendPage:
        return await self._client.stock_securities_lending(
            symbol, count=count, until=_until_text(until)
        )

    async def credit_trades(
        self, symbol: str, *, count: int, until: date | None
    ) -> TossTradingTrendPage:
        return await self._client.stock_credit_trades(
            symbol, count=count, until=_until_text(until)
        )

    async def aclose(self) -> None:
        await self._client.aclose()


def _until_text(until: date | None) -> str | None:
    return until.isoformat() if until is not None else None


def build_read_view(
    settings_obj: object = settings, *, on_send: Callable[[], None] | None = None
) -> KrShortCreditReadView:
    """Build the view; the Toss master gate and credentials are checked by the client."""
    client = TossReadClient.from_settings(settings_obj)
    if on_send is not None:
        client.observe_requests(on_send)
    return KrShortCreditReadView(client)
