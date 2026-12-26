from __future__ import annotations

import logging
from typing import Any, Literal

from app.core.symbol import looks_like_kr_equity_code
from app.core.timezone import now_kst
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling.market_data_quotes import (
    _fetch_quote_equity_kr,
    _fetch_quote_equity_us,
)
from app.mcp_server.tooling.portfolio_cash import get_available_capital_impl
from app.mcp_server.tooling.portfolio_holdings import _get_holdings_impl
from app.mcp_server.tooling.user_settings_tools import get_user_setting
from app.services.account_routing import (
    AccountRoutingInput,
    suggest_account_from_snapshot,
)
from app.services.brokers.toss.market_calendar import get_kr_toss_session_from_toss
from app.services.exchange_rate_service import get_usd_krw_rate
from app.services.kr_symbol_universe_service import get_kr_nxt_tradability
from app.services.nxt_preflight_krx_after import (
    evaluate_nxt_preflight_with_krx_after,
)

logger = logging.getLogger(__name__)


async def _resolve_price(
    symbol: str, market: Literal["kr", "us"], price: float | None
) -> tuple[float, str]:
    if price is not None:
        value = float(price)
        if value <= 0:
            raise CallerInputError("price must be positive")
        return value, "input"
    if market == "kr":
        quote = await _fetch_quote_equity_kr(symbol)
    else:
        quote = await _fetch_quote_equity_us(symbol)
    resolved = float(quote["price"])
    if resolved <= 0:
        raise ValueError("resolved quote price must be positive")
    return resolved, str(quote.get("source") or "quote")


def _normalize_market(market: str | None, symbol: str) -> Literal["kr", "us"]:
    raw = (market or "").strip().lower()
    if raw in {"kr", "equity_kr"}:
        return "kr"
    if raw in {"us", "equity_us"}:
        return "us"
    if raw:
        raise CallerInputError(
            "suggest_order_account supports market='kr' or market='us'"
        )
    return "kr" if looks_like_kr_equity_code(symbol) else "us"


async def suggest_order_account_impl(
    *,
    symbol: str,
    market: str | None = None,
    side: str = "buy",
    quantity: float,
    price: float | None = None,
    usd_krw: float | None = None,
) -> dict[str, Any]:
    if side.lower() != "buy":
        raise CallerInputError("suggest_order_account supports buy side only")
    if quantity <= 0:
        raise CallerInputError("quantity must be positive")
    normalized_market = _normalize_market(market, symbol)
    resolved_price, price_source = await _resolve_price(
        symbol, normalized_market, price
    )
    resolved_usd_krw = usd_krw
    if normalized_market == "us" and resolved_usd_krw is None:
        resolved_usd_krw = await get_usd_krw_rate()
    account_costs = await get_user_setting("account_costs")
    capital = await get_available_capital_impl(include_manual=False)
    holdings = await _get_holdings_impl(
        market=normalized_market,
        include_current_price=False,
        minimum_value=0,
    )
    result = suggest_account_from_snapshot(
        AccountRoutingInput(
            symbol=symbol,
            market=normalized_market,
            side=side,
            quantity=float(quantity),
            price=resolved_price,
            usd_krw=resolved_usd_krw,
            account_costs=account_costs,
            capital_snapshot=capital,
            holdings_snapshot=holdings,
        )
    )
    result["price_source"] = price_source
    if normalized_market == "kr":
        # Advisory-only NXT context. Fail-open: a DB/calendar hiccup (or a missing
        # kr_symbol_universe table) must never break account routing, per the
        # ROB-668 fail-open invariant.
        try:
            tradability = (await get_kr_nxt_tradability([symbol])).get(symbol)
            if tradability is not None:
                result.update(tradability.public_fields())
            moment = now_kst()
            session = await get_kr_toss_session_from_toss(moment)
            # #969: the same shared verdict as the Toss order tools, including
            # a symbol absent from the universe (read as not NXT-tradable).
            result["nxt_preflight"] = (
                await evaluate_nxt_preflight_with_krx_after(
                    symbol, session, tradability, now=moment
                )
            ).to_dict()
        except Exception as exc:  # noqa: BLE001 - advisory must never block routing
            logger.warning(
                "NXT advisory unavailable for %s, skipping (fail-open): %s",
                symbol,
                exc,
            )
    return result


__all__ = ["suggest_order_account_impl"]
