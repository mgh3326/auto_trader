"""Alpaca PAPER-only strategy boundary, with explicit account and session checks."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime
from decimal import Decimal

from app.core.symbol import to_db_symbol
from app.services.brokers.alpaca.config import AlpacaPaperSettings
from app.services.brokers.alpaca.endpoints import PAPER_TRADING_BASE_URL
from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperOrderNotFound,
    AlpacaPaperRequestError,
)
from app.services.brokers.alpaca.schemas import Asset, Fill, Order, OrderRequest
from app.services.brokers.alpaca.service import AlpacaPaperBrokerService
from app.services.mock_strategy.us_signals import session_times


class PreDispatchRefusal(ValueError):
    """The US adapter proves it has not entered the order POST."""


class DispatchUncertain(RuntimeError):
    """The order POST boundary was entered; never grants resubmission."""


_FILL_PAGE_LIMIT = 100
_MAX_FILL_PAGES = 20


def require_enabled() -> None:
    from app.core.config import settings

    if (
        settings.mock_strategy_us_enabled is not True
        or settings.alpaca_paper_automated_submit_enabled is not True
    ):
        raise PreDispatchRefusal(
            "MOCK_STRATEGY_US_ENABLED and ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED required"
        )


class UsPaperBroker:
    def __init__(
        self,
        *,
        settings: AlpacaPaperSettings | None = None,
        transport=None,
        read_only: bool = False,
    ):
        self._read_only = read_only is True
        if not self._read_only:
            require_enabled()
        settings = settings or AlpacaPaperSettings.from_app_settings(profile="default")
        if settings.base_url != PAPER_TRADING_BASE_URL:
            raise PreDispatchRefusal("exact Alpaca paper endpoint required")
        if (
            not (settings.expected_account_id_suffix or "").strip()
            or not (settings.expected_account_number_suffix or "").strip()
        ):
            raise PreDispatchRefusal(
                "Alpaca paper expected account identity suffixes required"
            )
        self._service = AlpacaPaperBrokerService(settings=settings, transport=transport)
        self.account_ref: str | None = None

    @property
    def service(self) -> AlpacaPaperBrokerService:
        """The paper-only broker service this gated boundary already built."""
        return self._service

    async def refresh_account_ref(self) -> str:
        """Bind a read-only refresh to the physically configured paper account."""
        if not self._read_only:
            raise PreDispatchRefusal("read-only broker required")
        account = await self._service.get_account()
        if account.status != "ACTIVE":
            raise PreDispatchRefusal("paper account is not active")
        self.account_ref = (
            "alpaca_paper:" + hashlib.sha256(account.id.encode()).hexdigest()[:24]
        )
        return self.account_ref

    async def preflight(self, asof: date) -> str:
        require_enabled()
        await self.check_session(asof)
        account = await self._service.get_account()
        if (
            not {"trading_blocked", "account_blocked", "shorting_enabled"}
            <= account.model_fields_set
        ):
            raise PreDispatchRefusal("paper account trading permissions unavailable")
        if (
            account.status != "ACTIVE"
            or account.trading_blocked
            or account.account_blocked
        ):
            raise PreDispatchRefusal("paper account is not active for trading")
        self._shorting_enabled = account.shorting_enabled
        self.account_ref = (
            "alpaca_paper:" + hashlib.sha256(account.id.encode()).hexdigest()[:24]
        )
        return self.account_ref

    async def check_session(self, asof: date) -> None:
        require_enabled()
        clock = await self._service.get_clock()
        start, end, _ = session_times(asof)
        now = datetime.now(UTC)
        if (
            clock.timestamp.utcoffset() is None
            or abs((now - clock.timestamp).total_seconds()) > 60
        ):
            raise PreDispatchRefusal("paper market clock stale or invalid")
        if (
            not clock.is_open
            or not start <= clock.timestamp < end
            or not start <= now < end
        ):
            raise PreDispatchRefusal("current US regular session must match --asof")

    async def assets(self) -> dict[str, Asset]:
        return {
            a.symbol: a
            for a in await self._service.list_assets(
                status="active", asset_class="us_equity"
            )
        }

    async def lookup(self, client_order_id: str) -> Order | None:
        if self.account_ref is None:
            raise PreDispatchRefusal("paper preflight required")
        return await self._service.get_order_by_client_order_id(
            client_order_id, report_not_found=True
        )

    async def lookup_for_refresh(self, client_order_id: str) -> Order | None:
        """Resolve by journal client ID, then read the broker order resource."""
        if not self._read_only or self.account_ref is None:
            raise PreDispatchRefusal("read-only account binding required")
        try:
            located = await self._service.get_order_by_client_order_id(
                client_order_id, report_not_found=True
            )
        except AlpacaPaperOrderNotFound:
            return None
        if located is None:
            return None
        return await self._service.get_order(located.id)

    async def fills_for_order(self, order: Order) -> list[Fill]:
        """Read FILL activities for the order and keep only its broker order ID."""
        collected: dict[str, Fill] = {}
        page_token: str | None = None
        for _ in range(_MAX_FILL_PAGES):
            page = list(
                await self._service.list_fills(
                    after=order.submitted_at,
                    page_token=page_token,
                    page_size=_FILL_PAGE_LIMIT,
                    direction="desc",
                )
                or []
            )
            for fill in page:
                collected.setdefault(fill.id, fill)
            if len(page) < _FILL_PAGE_LIMIT:
                break
            next_token = page[-1].id
            if not next_token or next_token == page_token:
                raise AlpacaPaperRequestError("fill_pagination_token_missing")
            page_token = next_token
        else:
            raise AlpacaPaperRequestError("fill_pagination_limit_exceeded")
        return [fill for fill in collected.values() if fill.order_id == order.id]

    async def eligible(self, symbol: str, side: str, qty: Decimal | None) -> None:
        require_enabled()
        asset = await self._service.get_asset(symbol)
        if (
            asset.symbol != symbol
            or asset.asset_class != "us_equity"
            or asset.status != "active"
            or not asset.tradable
        ):
            raise PreDispatchRefusal("asset not tradable US equity")
        if side == "short" and not (
            self._shorting_enabled and asset.shortable and asset.easy_to_borrow
        ):
            raise PreDispatchRefusal(
                "short requires shorting enabled and easy-to-borrow asset"
            )
        # resting orders first, then the position: an order that fills between the two
        # reads shows up in the position read instead of slipping through
        if side == "short" and await self._service.list_open_orders(
            symbol=symbol, side="buy"
        ):
            # another executor's resting buy (level-plan mock, hk 8212) would cover
            # this short when it fills on the shared netted paper account
            raise PreDispatchRefusal("open buy order would net this short")
        position = await self._service.get_position(symbol)
        held = position.qty if position is not None else Decimal(0)
        if (side == "buy" and held < 0) or (side == "short" and held > 0):
            raise PreDispatchRefusal(
                "opposite account position would net another episode"
            )
        if side in {"sell", "cover"}:
            if (
                qty is None
                or qty <= 0
                or (side == "sell" and held < qty)
                or (side == "cover" and -held < qty)
            ):
                raise PreDispatchRefusal(
                    "close exceeds fresh same-direction account position"
                )
            if side == "sell" and (
                position is None
                or position.qty_available is None
                or position.qty_available < qty
            ):
                raise PreDispatchRefusal("close exceeds available paper quantity")

    async def verify_symbol_change(
        self, old: str, new: str, side: str, required: Decimal
    ) -> dict:
        """Read-only broker proof of an operator-declared ``old`` → ``new`` swap.

        ``side`` is the exit side (``sell`` closes a long, ``cover`` a short).
        Every condition must hold; the first miss raises PreDispatchRefusal.
        """
        try:
            return await self._verify_symbol_change(old, new, side, required)
        except PreDispatchRefusal:
            raise
        except Exception:
            raise PreDispatchRefusal("symbol change pre-dispatch read failed") from None

    async def _verify_symbol_change(
        self, old: str, new: str, side: str, required: Decimal
    ) -> dict:
        require_enabled()
        if side not in {"sell", "cover"} or not required.is_finite() or required <= 0:
            raise PreDispatchRefusal("symbol change needs a positive exit quantity")
        try:
            old_asset = await self._service.get_asset(old)
        except AlpacaPaperRequestError as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            old_state = "not_found"
        else:
            if old_asset.status == "active" and old_asset.tradable:
                raise PreDispatchRefusal("old symbol is still an active tradable asset")
            old_state = "inactive" if old_asset.status != "active" else "not_tradable"
        old_position = await self._service.get_position(old)
        if old_position is not None and old_position.qty != 0:
            raise PreDispatchRefusal("old symbol still has an account position")
        asset = await self._service.get_asset(new)
        if (
            to_db_symbol(asset.symbol).upper() != new
            or asset.asset_class != "us_equity"
            or asset.status != "active"
            or not asset.tradable
        ):
            raise PreDispatchRefusal("new symbol is not an active tradable US equity")
        position = await self._service.get_position(new)
        held = position.qty if position is not None else Decimal(0)
        if (side == "sell" and held <= 0) or (side == "cover" and held >= 0):
            raise PreDispatchRefusal("new symbol position direction differs")
        if abs(held) < required:
            raise PreDispatchRefusal("new symbol position below open episode quantity")
        return {
            "old_asset": old_state,
            "old_position_qty": "0",
            "new_position_qty": str(held),
            "required_qty": str(required),
        }

    async def _prepare(
        self, request: OrderRequest, *, side: str, asof: date, confirm: bool = False
    ) -> None:
        require_enabled()
        if confirm is not True:
            raise PreDispatchRefusal("confirm=True required")
        if self.account_ref is None:
            raise PreDispatchRefusal("paper preflight required")
        if (
            side not in {"buy", "sell", "short", "cover"}
            or request.side != ("sell" if side in {"sell", "short"} else "buy")
            or request.type != "market"
            or request.time_in_force != "day"
            or request.limit_price is not None
            or request.stop_price is not None
            or re.fullmatch(r"[A-Z][A-Z0-9.]{0,31}", request.symbol) is None
            or (request.qty is None) == (request.notional is None)
        ):
            raise PreDispatchRefusal("invalid US paper strategy order shape")
        for value in (request.qty, request.notional):
            if value is not None and (not value.is_finite() or value <= 0):
                raise PreDispatchRefusal("invalid paper size")
        if side == "short" and (
            request.qty is None or request.qty != request.qty.to_integral_value()
        ):
            raise PreDispatchRefusal("short requires whole shares")
        await self.eligible(request.symbol, side, request.qty)
        await self.check_session(asof)

    async def prepare(
        self, request: OrderRequest, *, side: str, asof: date, confirm: bool = False
    ) -> None:
        """Read-only guards, used before claim and again immediately before POST."""
        try:
            await self._prepare(request, side=side, asof=asof, confirm=confirm)
            return
        except PreDispatchRefusal:
            raise
        except Exception:
            pass
        # A failed read here is also proven pre-POST. Drop raw transport errors.
        raise PreDispatchRefusal("paper pre-dispatch read failed")

    async def submit(
        self, request: OrderRequest, *, side: str, asof: date, confirm: bool = False
    ) -> Order:
        await self.prepare(request, side=side, asof=asof, confirm=confirm)
        try:
            return await self._service.submit_order(request)
        except Exception:
            pass
        # Even a ValueError or a typed refusal originating past this boundary
        # cannot be mistaken for proof that no order reached the broker.
        raise DispatchUncertain("paper order dispatch outcome unknown")
