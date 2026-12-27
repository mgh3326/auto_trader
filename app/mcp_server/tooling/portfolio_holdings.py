"""Portfolio tool registration for MCP."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

import pandas as pd

import app.services.brokers.upbit.client as upbit_service
from app.core.config import settings, validate_kis_mock_config
from app.core.db import AsyncSessionLocal
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.env_utils import _env_int
from app.mcp_server.tooling.account_modes import (
    apply_account_routing_metadata,
    normalize_account_mode,
    toss_live_mutations_enabled,
)
from app.mcp_server.tooling.concurrency import bounded_gather
from app.mcp_server.tooling.market_data_indicators import (
    _compute_crypto_realtime_rsi_from_frame,
    _compute_indicators,
    _fetch_ohlcv_for_indicators,
    _stored_equity_indicators,
)
from app.mcp_server.tooling.market_data_quotes import (
    _fetch_quote_equity_kr,
    _fetch_quote_equity_us,
    _kr_price_as_of_from_frame,
    fetch_us_live_last_price,
)
from app.mcp_server.tooling.portfolio_cash import (
    get_available_capital_impl as _get_available_capital_impl,
)
from app.mcp_server.tooling.portfolio_cash import (
    get_cash_balance_impl as _get_cash_balance_impl,
)
from app.mcp_server.tooling.portfolio_helpers import (
    build_holdings_summary as _build_holdings_summary,
)
from app.mcp_server.tooling.portfolio_helpers import (
    format_filter_threshold as _format_filter_threshold,
)
from app.mcp_server.tooling.portfolio_helpers import (
    is_position_symbol_match as _is_position_symbol_match,
)
from app.mcp_server.tooling.portfolio_helpers import (
    min_order_krw as _min_order_krw,
)
from app.mcp_server.tooling.portfolio_helpers import (
    position_to_output as _position_to_output,
)
from app.mcp_server.tooling.portfolio_helpers import (
    recalculate_profit_fields as _recalculate_profit_fields,
)
from app.mcp_server.tooling.portfolio_helpers import (
    value_for_minimum_filter as _value_for_minimum_filter,
)
from app.mcp_server.tooling.portfolio_ledger_lots import attach_ledger_lots
from app.mcp_server.tooling.shared import (
    DEFAULT_MINIMUM_VALUES as _DEFAULT_MINIMUM_VALUES,
)
from app.mcp_server.tooling.shared import (
    INSTRUMENT_TO_MARKET as _INSTRUMENT_TO_MARKET,
)
from app.mcp_server.tooling.shared import MCP_USER_ID as _MCP_USER_ID
from app.mcp_server.tooling.shared import (
    UPBIT_TICKER_BATCH_SIZE as _UPBIT_TICKER_BATCH_SIZE,
)
from app.mcp_server.tooling.shared import (
    canonical_account_id as _canonical_account_id,
)
from app.mcp_server.tooling.shared import (
    instrument_to_manual_market_type as _instrument_to_manual_market_type,
)
from app.mcp_server.tooling.shared import (
    logger,
)
from app.mcp_server.tooling.shared import (
    manual_market_to_instrument_type as _manual_market_to_instrument_type,
)
from app.mcp_server.tooling.shared import (
    match_account_filter as _match_account_filter,
)
from app.mcp_server.tooling.shared import (
    normalize_account_filter as _normalize_account_filter,
)
from app.mcp_server.tooling.shared import (
    normalize_position_symbol as _normalize_position_symbol,
)
from app.mcp_server.tooling.shared import (
    parse_holdings_market_filter as _parse_holdings_market_filter,
)
from app.mcp_server.tooling.shared import (
    resolve_market_type as _resolve_market_type,
)
from app.mcp_server.tooling.shared import (
    to_float as _to_float,
)
from app.mcp_server.tooling.shared import (
    to_optional_float as _to_optional_float,
)
from app.services.brokers.kis.client import KISClient
from app.services.crypto_voting_signals import CryptoVotingSignals, VotingResult
from app.services.daily_candles.read_service import cache_first_kr
from app.services.daily_candles.repository import DailyCandlesRepository
from app.services.invest_home_service import PortfolioSnapshotUnavailableError
from app.services.manual_holdings_service import ManualHoldingsService
from app.services.portfolio_snapshot import (
    deserialize_portfolio_snapshot,
    fetch_uncached_portfolio_snapshot_payload,
    portfolio_snapshot_scope,
    portfolio_snapshot_to_mcp_positions,
)
from app.services.portfolio_snapshot_cache import (
    get_shared_portfolio_snapshot_cache,
)
from app.services.protected_quantity_service import apply_position_protection
from app.services.screenshot_holdings_service import ScreenshotHoldingsService
from app.services.toss_portfolio_service import (
    TossPortfolioPosition,
    fetch_toss_portfolio_snapshot,
)
from app.services.toss_sellable_cache import get_shared_sellable_cache
from app.services.upbit_symbol_universe_service import (
    UpbitSymbolInactiveError,
    UpbitSymbolNotRegisteredError,
    UpbitSymbolUniverseLookupError,
    get_active_upbit_markets,
    get_upbit_korean_name_by_coin,
)

if TYPE_CHECKING:
    from fastmcp import FastMCP

PORTFOLIO_TOOL_NAMES: set[str] = {
    "get_holdings",
    "get_position",
    "get_cash_balance",
    "get_available_capital",
    "update_manual_holdings",
}

# Phase 2 strategy constants for crypto exit signals
CRYPTO_STOP_LOSS_PCT = -4.5
CRYPTO_MEAN_REVERSION_RSI_EXIT = 46.0

# ROB-357/ROB-532 provenance labels for non-KIS live holdings. The MCP
# ``account_mode`` selector vocabulary ({db_simulated, kis_mock, kis_live}) is a
# KIS/paper routing selector, so non-KIS live rows must not inherit the
# ``kis_live`` default and mislabel the source. These descriptive provenance
# values never participate in order routing.
UPBIT_LIVE_PROVENANCE = "upbit_live"
TOSS_API_PROVENANCE = "toss_api"

# ROB-469 PR2: bound per-call fan-out concurrency so a large portfolio can't explode
# the task count and stall the MCP event loop.
_CRYPTO_SIGNAL_CONCURRENCY = 4
_EQUITY_PRICE_CONCURRENCY = 5


def _provenance_account_mode(
    *, broker: str | None, source: str | None, routing_mode: str
) -> str:
    """Derive a per-account holdings provenance label (ROB-357).

    Upbit and Toss API holdings must surface their live source rather than
    inheriting the KIS-defaulted routing selector. KIS / paper / manual groups
    keep the resolved routing mode unchanged.
    """
    if broker == "upbit" or source == "upbit_api":
        return UPBIT_LIVE_PROVENANCE
    if broker == "toss" and source == "toss_api":
        return TOSS_API_PROVENANCE
    return routing_mode


def _account_order_routable(*, source: str | None, broker: str | None = None) -> bool:
    """Whether an account group's holdings are routable by an automated order tool.

    Manual holdings (toss/samsung/수동 입력, ``source="manual"``) are always
    reference-only. ROB-532 Toss API holdings were reference-only until the Toss
    order tools existed; ROB-549 gates them on
    ``TOSS_LIVE_ORDER_MUTATIONS_ENABLED`` so the sellability signal matches the
    registered toss_live order tools once mutations are armed. KIS / Upbit /
    paper sources sell via their own channels.

    ROB-562: If Toss API is enabled and mutations are enabled, Toss manual
    fallback holdings are ALSO routable to allow recovery from API outages.
    """
    if source == "toss_api":
        return toss_live_mutations_enabled()
    if source == "manual" and broker == "toss":
        return bool(getattr(settings, "toss_api_enabled", False)) and bool(
            toss_live_mutations_enabled()
        )
    return source not in {"manual"}


def _build_crypto_strategy_signal(
    position: dict[str, Any],
    *,
    rsi_14: float | None,
    voting_result: VotingResult | None = None,
) -> dict[str, Any] | None:
    """Build strategy signal for crypto positions based on Phase 2 rules.

    Priority:
    1. Stop-loss when profit_rate <= -4.5%
    2. Mean-reversion exit when profit_rate > 0 and RSI 14 > 46
    3. Bear vote exit when >=2 bear signals and in loss

    Args:
        position: Position dict with profit_rate
        rsi_14: Real-time RSI 14 value (optional)
        voting_result: Voting signals result (optional)

    Returns:
        Strategy signal dict or None if no signal
    """
    profit_rate = _to_optional_float(position.get("profit_rate"))
    if profit_rate is None:
        return None

    # Stop-loss takes priority
    if profit_rate <= CRYPTO_STOP_LOSS_PCT:
        signal = {
            "action": "sell",
            "reason": "stop_loss",
            "threshold_pct": CRYPTO_STOP_LOSS_PCT,
        }
        if voting_result:
            signal["bear_votes"] = voting_result.bear_votes
        return signal

    # Mean-reversion exit when profitable and RSI > 46
    if (
        profit_rate > 0
        and rsi_14 is not None
        and rsi_14 > CRYPTO_MEAN_REVERSION_RSI_EXIT
    ):
        signal = {
            "action": "sell",
            "reason": "mean_reversion_exit",
            "rsi_14": rsi_14,
        }
        if voting_result:
            signal["bear_votes"] = voting_result.bear_votes
        return signal

    # Bear vote exit (when >=2 bear signals and in loss)
    if voting_result and voting_result.sell_signal and profit_rate < 0:
        return {
            "action": "sell",
            "reason": "bear_vote_exit",
            "bear_votes": voting_result.bear_votes,
            "bear_flags": voting_result.bear_flags,
        }

    # No sell signal — return voting context for informational purposes
    if voting_result:
        return {
            "action": "hold",
            "reason": "voting_status",
            "bull_votes": voting_result.bull_votes,
            "bear_votes": voting_result.bear_votes,
            "buy_signal": voting_result.buy_signal,
            "sell_signal": voting_result.sell_signal,
        }

    return None


async def _resolve_crypto_instrument_ids_for_holdings(
    positions: list[dict[str, Any]],
) -> dict[str, int]:
    """Resolve one batched ``symbol -> instrument_id`` map for the holdings fan-out.

    Replaces the legacy per-position lookup that caused the N+1 against
    ``crypto_instruments``. Returns an empty dict when no crypto positions
    are in scope so the caller can short-circuit.
    """
    symbols = sorted(
        {
            str(position.get("symbol") or "").strip().upper()
            for position in positions
            if position.get("instrument_type") == "crypto" and position.get("symbol")
        }
    )
    if not symbols:
        return {}
    async with AsyncSessionLocal() as session:
        repo = DailyCandlesRepository(session=session)
        return await repo.resolve_crypto_instrument_ids(
            symbols=symbols,
            partition="upbit_krw",
        )


async def _compute_crypto_signals_for_position(
    position: dict[str, Any],
    *,
    instrument_id: int,
) -> tuple[float | None, VotingResult | None]:
    """Compute crypto RSI and voting signals for a position.

    Args:
        position: Position dict with symbol and current_price
        instrument_id: Pre-resolved ``crypto_instruments.id`` for this symbol.

    Returns:
        Tuple of (rsi_14, voting_result) or (None, None) if computation fails
    """
    symbol = str(position.get("symbol") or "").strip()
    current_price = _to_optional_float(position.get("current_price"))
    if not symbol or current_price is None or current_price <= 0:
        return None, None

    try:
        df = await _fetch_ohlcv_for_indicators(
            symbol,
            "crypto",
            count=50,
            crypto_instrument_id=instrument_id,
        )
    except Exception:
        return None, None

    if df.empty:
        return None, None

    # Compute RSI
    rsi = _compute_crypto_realtime_rsi_from_frame(df, current_price)

    # Compute voting signals
    voting_evaluator = CryptoVotingSignals()
    voting = voting_evaluator.evaluate(df)

    return rsi, voting


async def _collect_kis_positions(
    market_filter: str | None,
    *,
    is_mock: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if market_filter == "crypto":
        return [], []

    positions: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    kis = KISClient(is_mock=True) if is_mock else KISClient()

    if market_filter in (None, "equity_kr"):
        try:
            if is_mock:
                kr_stocks = await kis.fetch_my_stocks(is_mock=True)
            else:
                kr_stocks = await kis.fetch_my_stocks()
            for stock in kr_stocks:
                quantity = _to_float(stock.get("hldg_qty"))
                if quantity <= 0:
                    continue
                orderable_raw = stock.get("ord_psbl_qty")
                sellable_quantity = (
                    quantity
                    if orderable_raw in {None, ""}
                    else _to_float(orderable_raw)
                )

                positions.append(
                    {
                        "account": "kis",
                        "account_name": "기본 계좌",
                        "broker": "kis",
                        "source": "kis_api",
                        "instrument_type": "equity_kr",
                        "market": "kr",
                        "currency": "KRW",
                        "inventory_average_cost": _to_optional_float(
                            stock.get("pchs_avg_pric")
                        ),
                        "symbol": _normalize_position_symbol(
                            str(stock.get("pdno", "")),
                            "equity_kr",
                        ),
                        "name": stock.get("prdt_name") or stock.get("pdno"),
                        "quantity": quantity,
                        "sellable_quantity": sellable_quantity,
                        "broker_sellable_quantity": (
                            None if orderable_raw in {None, ""} else sellable_quantity
                        ),
                        "sellable_observed": orderable_raw not in {None, ""},
                        "avg_buy_price": _to_float(stock.get("pchs_avg_pric")),
                        "current_price": _to_float(stock.get("prpr"), default=0.0)
                        or None,
                        "evaluation_amount": _to_float(stock.get("evlu_amt")),
                        "profit_loss": _to_float(stock.get("evlu_pfls_amt")),
                        "profit_rate": _to_float(stock.get("evlu_pfls_rt")),
                    }
                )
        except Exception as exc:
            errors.append({"source": "kis", "market": "kr", "error": str(exc)})

    if market_filter in (None, "equity_us"):
        try:
            if is_mock:
                us_stocks = await kis.fetch_my_us_stocks(is_mock=True)
            else:
                us_stocks = await kis.fetch_my_us_stocks()
            for stock in us_stocks:
                quantity = _to_float(stock.get("ovrs_cblc_qty"))
                if quantity <= 0:
                    continue
                orderable_raw = stock.get("ord_psbl_qty")
                if orderable_raw in {None, ""}:
                    orderable_raw = stock.get("ovrs_ord_psbl_qty")
                sellable_quantity = (
                    quantity
                    if orderable_raw in {None, ""}
                    else _to_float(orderable_raw)
                )

                current_price_raw = stock.get("now_pric2")
                evaluation_amount_raw = stock.get("ovrs_stck_evlu_amt")
                profit_loss_raw = stock.get("frcr_evlu_pfls_amt")
                profit_rate_raw = stock.get("evlu_pfls_rt")
                current_price = _to_optional_float(current_price_raw)
                evaluation_amount = _to_optional_float(evaluation_amount_raw)
                profit_loss = _to_optional_float(profit_loss_raw)
                profit_rate = _to_optional_float(profit_rate_raw)

                positions.append(
                    {
                        "account": "kis",
                        "account_name": "기본 계좌",
                        "broker": "kis",
                        "source": "kis_api",
                        "instrument_type": "equity_us",
                        "market": "us",
                        "currency": "USD",
                        "inventory_average_cost": _to_optional_float(
                            stock.get("pchs_avg_pric")
                        ),
                        "symbol": _normalize_position_symbol(
                            str(stock.get("ovrs_pdno", "")),
                            "equity_us",
                        ),
                        "name": stock.get("ovrs_item_name") or stock.get("ovrs_pdno"),
                        "quantity": quantity,
                        "sellable_quantity": sellable_quantity,
                        "broker_sellable_quantity": (
                            None if orderable_raw in {None, ""} else sellable_quantity
                        ),
                        "sellable_observed": orderable_raw not in {None, ""},
                        "avg_buy_price": _to_float(stock.get("pchs_avg_pric")),
                        "current_price": (
                            current_price
                            if current_price is not None and current_price > 0
                            else None
                        ),
                        "evaluation_amount": evaluation_amount,
                        "profit_loss": profit_loss,
                        "profit_rate": profit_rate,
                        # KIS overseas balance rows do not carry a trustworthy
                        # per-symbol quote timestamp.  This snapshot provenance
                        # is replaced by the live quote refresh below when
                        # include_current_price=True.
                        "price_source": "kis_holdings_snapshot",
                        "price_asof": None,
                        "data_state": "unverified",
                        "profit_rate_price_source": "kis_holdings_snapshot",
                    }
                )
        except Exception as exc:
            errors.append({"source": "kis", "market": "us", "error": str(exc)})

    return positions, errors


async def _collect_upbit_positions(
    market_filter: str | None,
    *,
    include_inactive: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if market_filter not in (None, "crypto"):
        return [], []

    positions: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    try:
        coins = await upbit_service.fetch_my_coins()
        for coin in coins:
            currency = str(coin.get("currency", "")).upper().strip()
            if not currency or currency == "KRW":
                continue

            sellable_quantity = _to_float(coin.get("balance"))
            quantity = sellable_quantity + _to_float(coin.get("locked"))
            if quantity <= 0:
                continue

            unit_currency = str(coin.get("unit_currency", "KRW")).upper().strip()
            quote_currency = unit_currency or "KRW"
            symbol = _normalize_position_symbol(
                f"{quote_currency}-{currency}",
                "crypto",
            )
            try:
                korean_name = await get_upbit_korean_name_by_coin(
                    currency,
                    quote_currency=quote_currency,
                )
            except (UpbitSymbolNotRegisteredError, UpbitSymbolInactiveError):
                if not include_inactive:
                    continue
                korean_name = currency

            average_cost = _to_optional_float(coin.get("avg_buy_price"))
            positions.append(
                {
                    "account": "upbit",
                    "account_name": "기본 계좌",
                    "broker": "upbit",
                    "source": "upbit_api",
                    "instrument_type": "crypto",
                    "market": "crypto",
                    "currency": quote_currency,
                    "inventory_average_cost": (
                        average_cost
                        if average_cost is not None and average_cost > 0
                        else None
                    ),
                    "symbol": symbol,
                    "name": korean_name,
                    "quantity": quantity,
                    "sellable_quantity": sellable_quantity,
                    "broker_sellable_quantity": sellable_quantity,
                    "sellable_observed": True,
                    "avg_buy_price": _to_float(coin.get("avg_buy_price")),
                    "current_price": None,
                    "evaluation_amount": None,
                    "profit_loss": None,
                    "profit_rate": None,
                }
            )
    except UpbitSymbolUniverseLookupError:
        raise
    except Exception as exc:
        errors.append({"source": "upbit", "market": "crypto", "error": str(exc)})

    return positions, errors


async def _collect_manual_positions(
    *,
    user_id: int,
    market_filter: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    positions: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    try:
        manual_market = _instrument_to_manual_market_type(market_filter)
        async with AsyncSessionLocal() as db:
            service = ManualHoldingsService(db)
            holdings = await service.get_holdings_by_user(
                user_id=user_id,
                market_type=manual_market,
            )

        for holding in holdings:
            instrument_type = _manual_market_to_instrument_type(holding.market_type)
            symbol = _normalize_position_symbol(holding.ticker, instrument_type)
            quote = symbol.partition("-")[0]
            quantity = _to_float(holding.quantity)
            if quantity <= 0:
                continue

            broker = holding.broker_account.broker_type
            account_name = holding.broker_account.account_name
            account = _canonical_account_id(broker, account_name)

            positions.append(
                {
                    "account": account,
                    "account_name": account_name or "기본 계좌",
                    "broker": broker,
                    "source": "manual",
                    "instrument_type": instrument_type,
                    "market": _INSTRUMENT_TO_MARKET[instrument_type],
                    "currency": {
                        "equity_kr": "KRW",
                        "equity_us": "USD",
                        "crypto": quote if quote in {"KRW", "BTC", "USDT"} else "KRW",
                    }.get(instrument_type),
                    "symbol": symbol,
                    "name": holding.display_name or symbol,
                    "quantity": quantity,
                    "avg_buy_price": _to_float(holding.avg_price),
                    "current_price": None,
                    "evaluation_amount": None,
                    "profit_loss": None,
                    "profit_rate": None,
                }
            )
    except Exception as exc:
        errors.append({"source": "manual_holdings", "error": str(exc)})

    return positions, errors


def _same_toss_symbol(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        str(left.get("broker") or "").lower() == "toss"
        and str(right.get("broker") or "").lower() == "toss"
        and str(left.get("instrument_type") or "")
        == str(right.get("instrument_type") or "")
        and _normalize_position_symbol(
            str(left.get("symbol") or ""),
            str(left.get("instrument_type") or ""),
        )
        == _normalize_position_symbol(
            str(right.get("symbol") or ""),
            str(right.get("instrument_type") or ""),
        )
    )


def _toss_api_position_to_mcp(position: TossPortfolioPosition) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "account": position.account,
        "account_name": position.account_name,
        "broker": position.broker,
        "source": position.source,
        "instrument_type": position.instrument_type,
        "market": position.market,
        "currency": "KRW" if position.instrument_type == "equity_kr" else "USD",
        "symbol": position.symbol,
        "name": position.name,
        "quantity": float(position.quantity),
        "avg_buy_price": float(position.avg_buy_price),
        "current_price": float(position.current_price),
        "evaluation_amount": float(position.evaluation_amount)
        if position.evaluation_amount is not None
        else None,
        "profit_loss": float(position.profit_loss)
        if position.profit_loss is not None
        else None,
        "profit_rate": float(position.profit_rate)
        if position.profit_rate is not None
        else None,
        "sellable_quantity": None,
        "broker_sellable_quantity": None,
        "sellable_observed": False,
    }
    if position.sellable_quantity is not None:
        payload["sellable_quantity"] = float(position.sellable_quantity)
        payload["broker_sellable_quantity"] = float(position.sellable_quantity)
        payload["sellable_observed"] = True
    return payload


async def _collect_toss_api_positions(
    market_filter: str | None,
    *,
    need_sellable: bool = False,
    fresh_sellable: bool = False,
    use_shared_snapshot: bool | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    if not bool(getattr(settings, "toss_api_enabled", False)):
        return [], [], False
    if market_filter == "crypto":
        return [], [], False

    # C7 reads cache-aware raw sellable evidence for an L1 display projection.
    # It is never live-send authority: G2/G3 still read Toss directly at the
    # mutation boundary. need_cash=False keeps this path off the ACCOUNT-limited
    # buying_power fanout.
    sellable_cache = (
        None if fresh_sellable or not need_sellable else get_shared_sellable_cache()
    )
    try:
        snapshot = await fetch_toss_portfolio_snapshot(
            need_sellable=need_sellable,
            need_cash=False,
            sellable_cache=sellable_cache,
            **(
                {"use_shared_snapshot": use_shared_snapshot}
                if use_shared_snapshot is not None
                else {}
            ),
        )
    except Exception as exc:
        return (
            [],
            [{"source": "toss_api", "error": str(exc), "degraded": True}],
            False,
        )

    positions = [
        _toss_api_position_to_mcp(position)
        for position in snapshot.positions
        if market_filter is None or position.instrument_type == market_filter
    ]
    return positions, snapshot.errors, True


def _has_valid_kis_kr_snapshot(position: dict[str, Any]) -> bool:
    """KIS-account KR equity whose broker balance snapshot is complete.

    When True, get_holdings keeps the KIS-provided snapshot values
    (``current_price`` / ``evaluation_amount`` / ``profit_loss`` /
    ``profit_rate``) and skips the per-symbol live current-price refresh.

    ROB-902 established this for ``equity_kr``: the KIS domestic balance
    (``fetch_my_stocks``) already returns 현재가(``prpr``) / 평가금액 / 평가손익
    for every holding in ONE bulk call, so the per-symbol
    ``inquire-daily-itemchartprice`` refresh was a redundant N+1 (~41 KR HTTP
    calls per get_holdings invocation).

    ROB-1095 deliberately excludes ``equity_us``. KIS overseas balance rows
    have no usable per-symbol as-of timestamp, and production measurement found
    a numerically complete WDC snapshot lagging the live quote by 3.13%.
    """
    if position.get("source") != "kis_api":
        return False

    if str(position.get("instrument_type") or "") != "equity_kr":
        return False

    current_price = _to_optional_float(position.get("current_price"))
    evaluation_amount = _to_optional_float(position.get("evaluation_amount"))
    profit_loss = _to_optional_float(position.get("profit_loss"))
    profit_rate = _to_optional_float(position.get("profit_rate"))

    return (
        current_price is not None
        and current_price > 0
        and evaluation_amount is not None
        and evaluation_amount > 0
        and profit_loss is not None
        and profit_rate is not None
    )


def _position_needs_current_price_refresh(position: dict[str, Any]) -> bool:
    instrument_type = str(position.get("instrument_type") or "")
    if _has_valid_kis_kr_snapshot(position):
        return False

    return instrument_type in {"equity_kr", "equity_us", "crypto"}


def _apply_price_refresh(
    position: dict[str, Any],
    price: float,
    metadata: dict[str, Any] | None,
) -> None:
    """Apply an authoritative price and keep its PnL provenance together."""
    position["current_price"] = price
    _recalculate_profit_fields(position)
    if metadata is None:
        return

    position.update(metadata)
    if position.get("instrument_type") != "equity_kr":
        position["profit_rate_price_source"] = metadata.get("price_source")


def _mark_price_refresh_failed(position: dict[str, Any], error: str) -> None:
    """Surface that a retained KIS US balance snapshot could not be verified."""
    position["price_error"] = error
    if (
        position.get("source") == "kis_api"
        and position.get("instrument_type") == "equity_us"
    ):
        position["price_source"] = "kis_holdings_snapshot"
        position["price_asof"] = None
        position["data_state"] = "stale"
        position["data_state_reason"] = "live_price_refresh_failed"
        position["profit_rate_price_source"] = "kis_holdings_snapshot"


async def _prefetch_kr_candle_frames(kr_symbols: list[str]) -> None:
    """Batch the KR daily-candle DB read to one SELECT (hk 6376). Fail-open."""
    symbols = sorted({str(s).strip() for s in kr_symbols if str(s).strip()})
    if not symbols:
        return
    try:
        from app.services.daily_candles import read_service as _kr_read_service

        # DB-free unit contract: tests stub portfolio_holdings.cache_first_kr.
        # A stubbed per-symbol reader means the caller wants no DB.
        if cache_first_kr is not _kr_read_service.cache_first_kr:
            return
        from app.core.db import AsyncSessionLocal
        from app.services.daily_candles.repository import (
            DailyCandlesRepository,
            MarketKey,
        )

        if _kr_read_service.kr_daily_bar_may_be_forming(None):
            return

        async with AsyncSessionLocal() as session:
            repo = DailyCandlesRepository(session=session)
            batched = await repo.fetch_recent_batch(
                market=MarketKey.KR, symbols=symbols, partition="KRX", count=2
            )
            frames: dict[str, object | None] = {}
            for sym in symbols:
                rows = batched.get(sym, batched.get(sym.upper(), []))
                if len(rows) >= 2 and _kr_read_service.cache_is_fresh_equity(
                    rows, "XKRX", now=None, require_latest_closed=True
                ):
                    frames[sym] = _kr_read_service.rows_to_frame(rows)
                else:
                    frames[sym] = None
            # The map is read only by the get_holdings price lookup, so it is
            # built under the strict latest-closed rule (hk 7647 review).
            _kr_read_service.install_kr_batch_cache(frames, require_latest_closed=True)
    except Exception:
        logger.debug(
            "KR candle batch prefetch failed; per-symbol fallback", exc_info=True
        )
        try:
            from app.services.daily_candles import read_service as _rs

            _rs.clear_kr_batch_cache()
        except Exception:
            pass


async def _fetch_price_map_for_positions(
    positions: list[dict[str, Any]],
) -> tuple[
    dict[tuple[str, str], float],
    list[dict[str, Any]],
    dict[tuple[str, str], str],
    dict[tuple[str, str], dict[str, Any]],
]:
    price_map: dict[tuple[str, str], float] = {}
    price_errors: list[dict[str, Any]] = []
    error_map: dict[tuple[str, str], str] = {}
    metadata_map: dict[tuple[str, str], dict[str, Any]] = {}

    crypto_symbols = sorted(
        {
            _normalize_position_symbol(position["symbol"], "crypto")
            for position in positions
            if position["instrument_type"] == "crypto"
            and _position_needs_current_price_refresh(position)
        }
    )

    if crypto_symbols:
        valid_symbols = list(crypto_symbols)
        try:
            tradable_set = await get_active_upbit_markets(quote_currency=None)
            valid_symbols = [
                symbol for symbol in crypto_symbols if symbol.upper() in tradable_set
            ]
        except UpbitSymbolUniverseLookupError:
            raise
        except Exception as exc:
            price_errors.append(
                {
                    "source": "upbit",
                    "market": "crypto",
                    "stage": "current_price",
                    "error": f"failed to load tradable market list: {exc}",
                }
            )

        for offset in range(0, len(valid_symbols), _UPBIT_TICKER_BATCH_SIZE):
            batch_symbols = valid_symbols[offset : offset + _UPBIT_TICKER_BATCH_SIZE]
            try:
                prices = await upbit_service.fetch_multiple_current_prices(
                    batch_symbols
                )
                for symbol in batch_symbols:
                    price = prices.get(symbol)
                    if price is not None:
                        price_map[("crypto", symbol.upper())] = float(price)
                missing_symbols = [
                    symbol
                    for symbol in batch_symbols
                    if ("crypto", symbol.upper()) not in price_map
                ]
                for symbol in missing_symbols:
                    error_msg = "price missing in batch ticker response"
                    error_map[("crypto", symbol.upper())] = error_msg
                    price_errors.append(
                        {
                            "source": "upbit",
                            "market": "crypto",
                            "symbol": symbol,
                            "stage": "current_price",
                            "error": error_msg,
                        }
                    )
            except Exception as exc:
                for symbol in batch_symbols:
                    if ("crypto", symbol.upper()) in price_map:
                        continue
                    error_msg = str(exc)
                    error_map[("crypto", symbol.upper())] = error_msg
                    price_errors.append(
                        {
                            "source": "upbit",
                            "market": "crypto",
                            "symbol": symbol,
                            "stage": "current_price",
                            "error": error_msg,
                        }
                    )

        if price_errors:
            deduped: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for item in price_errors:
                key = (item.get("symbol", ""), item.get("stage", ""))
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(item)
            price_errors = deduped

    async def fetch_equity_price(
        instrument_type: str, symbol: str
    ) -> tuple[
        str,
        str,
        float | None,
        str | None,
        str | None,
        dict[str, Any] | None,
    ]:
        if instrument_type == "equity_kr":
            try:
                # hk 7647 review: the newest close here is a *price*, not a
                # candle frame. Keep the latest-closed-session rule so an
                # evening call falls through to a live quote instead of
                # valuing the position at yesterday's close with no as-of.
                cached = await cache_first_kr(symbol, 2, require_latest_closed=True)
                if (
                    cached is not None
                    and not cached.empty
                    and "close" in cached.columns
                ):
                    cached_price = _to_optional_float(cached["close"].iloc[-1])
                    if cached_price is not None and cached_price > 0:
                        as_of = _kr_price_as_of_from_frame(cached)
                        return (
                            instrument_type,
                            symbol,
                            cached_price,
                            None,
                            "db",
                            {
                                "price_source": "db",
                                "price_asof": as_of.isoformat()
                                if as_of is not None
                                else None,
                            },
                        )
            except Exception:
                logger.debug(
                    "KR daily DB enrichment failed for %s; falling back to KIS",
                    symbol,
                    exc_info=True,
                )
            try:
                quote = await _fetch_quote_equity_kr(symbol)
                price = quote.get("price")
                return (
                    instrument_type,
                    symbol,
                    float(price) if price is not None else None,
                    None,
                    "kis",
                    {
                        "price_source": quote.get("source") or "kis",
                        "price_asof": quote.get("price_as_of"),
                    },
                )
            except Exception as exc:
                error_msg = str(exc)
                logger.debug(
                    "Failed to fetch equity price for %s: %s", symbol, error_msg
                )
                return instrument_type, symbol, None, error_msg, "kis", None

        # ROB-1095: overseas balance ``now_pric2`` has no per-symbol as-of and
        # can lag the regular-session quote by several percent while remaining
        # numerically valid. Use the same venue-aware KIS-current -> Yahoo
        # fallback path as get_quote, then recalculate every price-derived field.
        try:
            quote = await _fetch_quote_equity_us(symbol)
            price = _to_optional_float(quote.get("price"))
            if price is None or price <= 0:
                raise RuntimeError("US live quote returned no price")

            metadata = {
                "price_source": (
                    quote.get("price_source") or quote.get("source") or "us_live_quote"
                ),
                "price_asof": quote.get("quote_asof"),
                "data_state": quote.get("data_state") or "unknown",
            }
            for key in ("data_state_reason", "session", "venue", "delayed"):
                if key in quote:
                    metadata[key] = quote[key]
            return (
                instrument_type,
                symbol,
                price,
                None,
                str(quote.get("source") or "kis+yahoo"),
                metadata,
            )
        except Exception as exc:
            error_msg = str(exc)
            logger.debug("Failed to fetch US live quote for %s: %s", symbol, error_msg)
            return (
                instrument_type,
                symbol,
                None,
                error_msg,
                "kis+yahoo",
                None,
            )

    equity_pairs = sorted(
        {
            (position["instrument_type"], position["symbol"])
            for position in positions
            if position["instrument_type"] in {"equity_kr", "equity_us"}
            and _position_needs_current_price_refresh(position)
        }
    )

    if equity_pairs:
        # hk 6376: one batched KR candle SELECT for the whole fan-out. The
        # per-symbol cache_first_kr calls below then hit the request cache
        # (0 statements), so output is identical with constant statements.
        await _prefetch_kr_candle_frames(
            [sym for it, sym in equity_pairs if it == "equity_kr"]
        )
        try:
            # ROB-1487: resolve the US exchanges for the whole fan-out up front. The
            # KIS quote arm otherwise opened its own AsyncSessionLocal per symbol —
            # at _EQUITY_PRICE_CONCURRENCY concurrent slots that overran
            # DB_POOL_SIZE and made the pool dial fresh connections (Sentry connect
            # spans) on every refresh.
            from app.services.us_symbol_universe_service import us_exchange_prefetch

            async with us_exchange_prefetch(
                [
                    sym
                    for instrument_type, sym in equity_pairs
                    if instrument_type == "equity_us"
                ]
            ):
                results = await bounded_gather(
                    _EQUITY_PRICE_CONCURRENCY,
                    [
                        lambda it=it, sym=sym: fetch_equity_price(it, sym)
                        for it, sym in equity_pairs
                    ],
                )
        finally:
            try:
                from app.services.daily_candles import read_service as _rs

                _rs.clear_kr_batch_cache()
            except Exception:
                pass
        for instrument_type, symbol, price, error, source, metadata in results:
            if price is not None:
                key = (instrument_type, symbol)
                price_map[key] = price
                if metadata is not None:
                    metadata_map[key] = metadata
            elif error is not None:
                error_map[(instrument_type, symbol)] = error
                price_errors.append(
                    {
                        "source": source
                        or ("yahoo" if instrument_type == "equity_us" else "kis"),
                        "market": "us" if instrument_type == "equity_us" else "kr",
                        "symbol": symbol,
                        "stage": "current_price",
                        "error": error,
                    }
                )

    return price_map, price_errors, error_map, metadata_map


async def _collect_whole_portfolio_positions(
    *,
    cache,
    user_id: int,
    inventory_only: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read the canonical whole-portfolio snapshot for general consumers."""

    scope = portfolio_snapshot_scope(
        user_id=user_id,
        include_paper=False,
        paper_sources=None,
    )

    async def fetch_payload() -> dict[str, Any]:
        return await fetch_uncached_portfolio_snapshot_payload(
            user_id=user_id,
            include_paper=False,
            paper_sources=None,
        )

    response = None
    last_error: Exception | None = None
    for _attempt in range(2):
        try:
            payload = await cache.get_or_fetch(scope, fetch_payload)
        except TimeoutError:
            # ROB-1310 BLOCKER-2: the bounded owner-wait hard bound must
            # surface as a sanitized typed availability outcome to MCP
            # holdings/briefing callers, not a raw TimeoutError.
            raise PortfolioSnapshotUnavailableError("owner_wait_exhausted") from None
        try:
            response = deserialize_portfolio_snapshot(payload)
            break
        except Exception as exc:
            last_error = exc
            await cache.delete(scope, expected_payload=payload)
    if response is None:
        raise ValueError(
            "portfolio snapshot recovery payload is invalid"
        ) from last_error

    positions = portfolio_snapshot_to_mcp_positions(response)
    errors = [
        {"source": warning.source, "error": warning.message, "degraded": True}
        for warning in response.meta.warnings
    ]
    if inventory_only:
        # Older cache entries lack classification. Holdings readers emit an
        # account when inventory was retrieved, even if enrichment degraded.
        available_sources = {account.source for account in response.accounts}
        for error, warning in zip(errors, response.meta.warnings, strict=True):
            error["stage"] = warning.holdings_kind or (
                "auxiliary" if warning.source in available_sources else "holdings"
            )
    return positions, errors


async def _collect_portfolio_positions(
    *,
    account: str | None,
    market: str | None,
    include_current_price: bool,
    account_name: str | None = None,
    user_id: int = _MCP_USER_ID,
    is_mock: bool = False,
    need_sellable: bool = False,
    fresh_sellable: bool = False,
    preserve_snapshot_metrics: bool = False,
    inventory_only: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, str | None]:
    # Short-circuit to paper handler when the caller asked for a paper account.
    from app.mcp_server.tooling.paper_portfolio_handler import (
        collect_paper_positions,
        is_paper_account_token,
        parse_paper_account_token,
    )

    market_filter = _parse_holdings_market_filter(market)
    account_filter = _normalize_account_filter(account)
    if is_mock:
        if account_filter not in (None, "kis"):
            raise CallerInputError(
                f"account={account_filter!r} is incompatible with "
                "account_mode='kis_mock'"
            )
        if market_filter == "crypto":
            raise CallerInputError(
                "market='crypto' is incompatible with account_mode='kis_mock'"
            )

    if is_paper_account_token(account):
        selector = parse_paper_account_token(account)
        positions, errors = await collect_paper_positions(
            selector=selector,
            market_filter=market_filter,
        )

        if account_name:
            account_name_filter = account_name.strip().lower()
            positions = [
                p
                for p in positions
                if account_name_filter in str(p.get("account_name", "")).lower()
            ]

        if include_current_price and positions:
            (
                price_map,
                price_errors,
                error_map,
                metadata_map,
            ) = await _fetch_price_map_for_positions(positions)
            errors.extend(price_errors)
            for position in positions:
                key = (position["instrument_type"], position["symbol"])
                needs_refresh = _position_needs_current_price_refresh(position)
                price = price_map.get(key)
                if price is not None and needs_refresh:
                    _apply_price_refresh(position, price, metadata_map.get(key))
                elif (error := error_map.get(key)) is not None and needs_refresh:
                    _mark_price_refresh_failed(position, error)
        elif not preserve_snapshot_metrics:
            for position in positions:
                position["current_price"] = None
                position["evaluation_amount"] = None
                position["profit_loss"] = None
                position["profit_rate"] = None
                for key in (
                    "price_source",
                    "price_asof",
                    "data_state",
                    "data_state_reason",
                    "profit_rate_price_source",
                    "session",
                    "venue",
                    "delayed",
                ):
                    position.pop(key, None)

        positions.sort(key=lambda p: (p["account"], p["market"], p["symbol"]))
        return positions, errors, market_filter, account

    positions: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    whole_snapshot_used = False
    snapshot_cache = get_shared_portfolio_snapshot_cache()
    # Schema v2 retains the C7 raw/tactical display fields.  General read
    # callers may therefore share the bounded whole-portfolio cache even when
    # they request sellability; only an explicit send-adjacent fresh read must
    # bypass it.
    if not is_mock and not fresh_sellable and snapshot_cache.usable:
        positions, errors = await _collect_whole_portfolio_positions(
            cache=snapshot_cache,
            user_id=user_id,
            **({"inventory_only": True} if inventory_only else {}),
        )
        whole_snapshot_used = True

    if not whole_snapshot_used:
        tasks: list[Any] = []
        if market_filter != "crypto":
            if is_mock:
                tasks.append(_collect_kis_positions(market_filter, is_mock=True))
            else:
                tasks.append(_collect_kis_positions(market_filter))
        if not is_mock:
            if market_filter in (None, "crypto"):
                tasks.append(_collect_upbit_positions(market_filter))
            tasks.append(
                _collect_manual_positions(user_id=user_id, market_filter=market_filter)
            )

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                if isinstance(result, UpbitSymbolUniverseLookupError):
                    raise result
                errors.append({"source": "holdings", "error": str(result)})
                continue
            source_positions, source_errors = cast(
                tuple[list[dict[str, Any]], list[dict[str, Any]]],
                result,
            )
            positions.extend(source_positions)
            errors.extend(source_errors)

    toss_api_positions: list[dict[str, Any]] = []
    toss_api_succeeded = False
    if (
        not whole_snapshot_used
        and not is_mock
        and bool(getattr(settings, "toss_api_enabled", False))
    ):
        (
            toss_api_positions,
            toss_api_errors,
            toss_api_succeeded,
        ) = await _collect_toss_api_positions(
            market_filter, need_sellable=need_sellable, fresh_sellable=fresh_sellable
        )
        positions.extend(toss_api_positions)
        errors.extend(toss_api_errors)

    if toss_api_succeeded and toss_api_positions:
        positions = [
            position
            for position in positions
            if not (
                position.get("source") == "manual"
                and str(position.get("broker") or "").lower() == "toss"
                and any(
                    _same_toss_symbol(position, toss_position)
                    for toss_position in toss_api_positions
                )
            )
        ]

    if market_filter:
        positions = [
            position
            for position in positions
            if position["instrument_type"] == market_filter
        ]

    if account_filter:
        positions = [
            position
            for position in positions
            if _match_account_filter(position, account_filter)
        ]

    if account_name:
        account_name_filter = account_name.strip().lower()
        positions = [
            position
            for position in positions
            if account_name_filter in str(position.get("account_name", "")).lower()
        ]

    if include_current_price and positions:
        (
            price_map,
            price_errors,
            error_map,
            metadata_map,
        ) = await _fetch_price_map_for_positions(positions)
        errors.extend(price_errors)
        for position in positions:
            key = (position["instrument_type"], position["symbol"])
            needs_price_refresh = _position_needs_current_price_refresh(position)
            price = price_map.get(key)
            if price is not None and needs_price_refresh:
                _apply_price_refresh(position, price, metadata_map.get(key))
            else:
                error = error_map.get(key)
                if error is not None and needs_price_refresh:
                    _mark_price_refresh_failed(position, error)
    elif not preserve_snapshot_metrics:
        for position in positions:
            position["current_price"] = None
            position["evaluation_amount"] = None
            position["profit_loss"] = None
            position["profit_rate"] = None
            for key in (
                "price_source",
                "price_asof",
                "data_state",
                "data_state_reason",
                "profit_rate_price_source",
                "session",
                "venue",
                "delayed",
            ):
                position.pop(key, None)

    positions.sort(
        key=lambda position: (
            position["account"],
            position["market"],
            position["symbol"],
        )
    )
    return positions, errors, market_filter, account_filter


async def _apply_protection_to_live_positions(
    positions: list[dict[str, Any]], *, is_mock: bool
) -> list[dict[str, Any]]:
    """Apply C7's L1 projection without changing total broker quantities."""

    if is_mock:
        return positions

    # hk 6376: one SELECT per (account_scope, market) for the whole fan-out.
    # The per-position apply_position_protection calls below then hit the
    # request cache (0 statements), so output is identical with constant
    # statements. Call counts are unchanged for existing tests.
    try:
        from app.services import protected_quantity_service as _pqs

        _prefetch_keys: list[Any] = []
        for _pos in positions:
            _broker = str(_pos.get("broker") or "").lower()
            _source = str(_pos.get("source") or "").lower()
            _it = str(_pos.get("instrument_type") or "")
            _mkt = str(_pos.get("market") or "")
            _scope: str | None = None
            if (
                _broker == "kis"
                and _source == "kis_api"
                and _it in {"equity_kr", "equity_us"}
            ):
                _scope = "kis_live"
            elif _broker == "upbit" and _source == "upbit_api" and _it == "crypto":
                _scope = "upbit_live"
            elif (
                _broker == "toss"
                and _source == "toss_api"
                and _it in {"equity_kr", "equity_us"}
            ):
                _scope = "toss_live"
            if _scope is not None:
                try:
                    _prefetch_keys.append(
                        _pqs.normalize_protection_key(
                            account_scope=_scope,
                            market=_mkt,
                            symbol=str(_pos.get("symbol") or ""),
                        )
                    )
                except Exception:
                    continue
        if _prefetch_keys:
            await _pqs.prefetch_protection_heads(_prefetch_keys)
    except Exception:
        logger.debug(
            "protection head prefetch failed; per-symbol fallback", exc_info=True
        )

    protected_positions: list[dict[str, Any]] = []
    try:
        for position in positions:
            broker = str(position.get("broker") or "").lower()
            source = str(position.get("source") or "").lower()
            instrument_type = str(position.get("instrument_type") or "")
            market = str(position.get("market") or "")
            if (
                broker == "kis"
                and source == "kis_api"
                and instrument_type
                in {
                    "equity_kr",
                    "equity_us",
                }
            ):
                account_scope = "kis_live"
            elif (
                broker == "upbit"
                and source == "upbit_api"
                and instrument_type == "crypto"
            ):
                account_scope = "upbit_live"
            elif (
                broker == "toss"
                and source == "toss_api"
                and instrument_type
                in {
                    "equity_kr",
                    "equity_us",
                }
            ):
                account_scope = "toss_live"
            else:
                protected_positions.append(position)
                continue
            protected_positions.append(
                await apply_position_protection(
                    position,
                    account_scope=account_scope,
                    market=market,
                    symbol=str(position.get("symbol") or ""),
                )
            )
    finally:
        try:
            from app.services import protected_quantity_service as _pqs2

            _pqs2.clear_protection_batch_caches()
        except Exception:
            pass
    return protected_positions


async def _get_indicators_impl(
    symbol: str,
    indicators: list[str],
    market: str | None = None,
    preloaded_df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    symbol = (symbol or "").strip()
    if not symbol:
        raise CallerInputError("symbol is required")
    if not indicators:
        raise CallerInputError("indicators list is required and cannot be empty")

    market_type, symbol = _resolve_market_type(symbol, market)
    source_map = {"crypto": "upbit", "equity_kr": "kis", "equity_us": "yahoo"}
    source = source_map[market_type]

    try:
        # Use preloaded OHLCV data if provided, otherwise fetch
        if preloaded_df is not None and not preloaded_df.empty:
            df = preloaded_df
        else:
            df = await _fetch_ohlcv_for_indicators(symbol, market_type, count=250)
        if df.empty:
            raise ValueError(f"No data available for symbol '{symbol}'")

        close_fallback_price = (
            float(df["close"].iloc[-1]) if "close" in df.columns else None
        )
        current_price = close_fallback_price
        current_price_source = "ohlcv_close"
        if market_type == "crypto":
            try:
                prices = await upbit_service.fetch_multiple_current_prices([symbol])
                ticker_price = prices.get(symbol)
                if ticker_price is not None:
                    current_price = float(ticker_price)
            except Exception:
                current_price = close_fallback_price
        elif market_type == "equity_us":
            live = await fetch_us_live_last_price(symbol)
            if live is not None:
                current_price = live
                current_price_source = "yahoo_live"

        stored = await _stored_equity_indicators(df, symbol, indicators)
        indicator_results = _compute_indicators(
            df, [item for item in indicators if item not in stored], market_type
        )
        indicator_results.update(stored)

        if market_type == "crypto" and any(
            str(ind).strip().lower() == "rsi" for ind in indicators
        ):
            realtime_rsi = _compute_crypto_realtime_rsi_from_frame(df, current_price)
            if realtime_rsi is not None:
                indicator_results.setdefault("rsi", {})["14"] = realtime_rsi

        result = {
            "symbol": symbol,
            "price": current_price,
            "instrument_type": market_type,
            "source": source,
            "indicators": indicator_results,
        }
        if market_type == "equity_us":
            result["current_price_source"] = current_price_source
            result["current_price_stale"] = current_price_source != "yahoo_live"
        return result
    except Exception as exc:
        return {
            "error": str(exc),
            "source": source,
            "symbol": symbol,
            "instrument_type": market_type,
        }


async def _get_holdings_impl(
    *,
    account: str | None = None,
    market: str | None = None,
    include_current_price: bool = True,
    minimum_value: float | None = None,
    account_name: str | None = None,
    is_mock: bool = False,
    routing_account_mode: str = "kis_live",
    fresh_sellable: bool = False,
    inventory_only: bool = False,
) -> dict[str, Any]:
    """Read shared holdings, with the HTTP inventory projection on opt-in."""
    if minimum_value is not None and minimum_value < 0:
        raise CallerInputError("minimum_value must be >= 0")

    (
        positions,
        errors,
        resolved_market_filter,
        resolved_account_filter,
    ) = await _collect_portfolio_positions(
        account=account,
        market=market,
        include_current_price=include_current_price,
        account_name=account_name,
        is_mock=is_mock,
        # C7: get_holdings is an order-planning surface.  It obtains the raw
        # Toss sellable value through the existing cache-aware read path, then
        # exposes a tactical projection below; raw broker DTOs remain untouched.
        need_sellable=not is_mock and not inventory_only,
        fresh_sellable=fresh_sellable,
        **({"inventory_only": True} if inventory_only else {}),
    )

    if not inventory_only:
        positions = await _apply_protection_to_live_positions(
            positions,
            is_mock=is_mock,
        )

    filtered_count = 0
    filter_reason: str | None = None

    for position in positions:
        position["dust"] = False

    if include_current_price:
        for position in positions:
            if position.get("instrument_type") != "crypto":
                continue
            symbol = str(position.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            value = _value_for_minimum_filter(position)
            if value <= 0:
                # Price/evaluation unavailable → keep conservative default (not dust).
                position["dust"] = False
                continue
            threshold = _min_order_krw(symbol)
            position["dust"] = value < threshold

    if inventory_only:
        filter_reason = "minimum_value filter disabled"
    elif include_current_price and minimum_value is not None:
        threshold = float(minimum_value)
        filter_reason = f"minimum_value < {_format_filter_threshold(threshold)}"
        filtered_positions: list[dict[str, Any]] = []
        for position in positions:
            value = _value_for_minimum_filter(position)
            if value < threshold:
                filtered_count += 1
                continue
            filtered_positions.append(position)
        positions = filtered_positions
    elif include_current_price and minimum_value is None:
        threshold_map = _DEFAULT_MINIMUM_VALUES.copy()
        filter_reason_parts = []
        for instrument_type, threshold in threshold_map.items():
            filter_reason_parts.append(
                f"{instrument_type} < {_format_filter_threshold(threshold)}"
            )
        filter_reason = ", ".join(filter_reason_parts)
        filtered_positions = []
        for position in positions:
            value = _value_for_minimum_filter(position)
            instrument_type = position.get("instrument_type")
            threshold = threshold_map.get(instrument_type, 0.0)
            if value < threshold:
                filtered_count += 1
                continue
            filtered_positions.append(position)
        positions = filtered_positions
    elif not include_current_price:
        filter_reason = "minimum_value filter skipped (include_current_price=False)"
    else:
        filter_reason = "minimum_value filter disabled"

    # Strategy enrichment can populate the daily-candle store on a miss.
    if include_current_price and not inventory_only:
        crypto_positions = [
            p
            for p in positions
            if p.get("instrument_type") == "crypto"
            and p.get("current_price") is not None
        ]
        if crypto_positions:
            # Fail-open (ROB-830 defect 2): a batch resolver DB error must
            # not take down the whole get_holdings response. Degrade to "no
            # instrument ids resolved" rather than propagating the error —
            # indicator-independent signals below still get computed and
            # holdings are still returned.
            try:
                crypto_instrument_ids = (
                    await _resolve_crypto_instrument_ids_for_holdings(crypto_positions)
                )
            except Exception as exc:
                logger.warning(
                    "Batch crypto instrument id resolution failed; "
                    "falling back to indicator-independent signals only: %s",
                    exc,
                )
                crypto_instrument_ids = {}

            # Fail-open: skip symbols missing from crypto_instruments for
            # indicator-*dependent* enrichment (RSI/voting) so we never
            # fabricate that data for unseeded holdings.
            computable_positions = [
                position
                for position in crypto_positions
                if str(position.get("symbol") or "").strip().upper()
                in crypto_instrument_ids
            ]
            non_computable_positions = [
                position
                for position in crypto_positions
                if str(position.get("symbol") or "").strip().upper()
                not in crypto_instrument_ids
            ]

            # ROB-830 defect 1: stop-loss is an indicator-*independent*
            # safety signal (profit_rate only) and must still fire for
            # positions we can't enrich with RSI/voting (missing instrument
            # id, or resolver failure above). Mirrors the pre-batch behavior
            # where a per-position lookup failure fell back to
            # rsi_14=None/voting_result=None instead of dropping the signal.
            for position in non_computable_positions:
                signal = _build_crypto_strategy_signal(
                    position, rsi_14=None, voting_result=None
                )
                if signal:
                    position["strategy_signal"] = signal

            async def _compute_for(
                position: dict[str, Any], iid: int
            ) -> tuple[float | None, VotingResult | None]:
                return await _compute_crypto_signals_for_position(
                    position, instrument_id=iid
                )

            if computable_positions:
                try:
                    signal_results = await bounded_gather(
                        _CRYPTO_SIGNAL_CONCURRENCY,
                        [
                            lambda p=position, iid=crypto_instrument_ids[str(position.get("symbol") or "").strip().upper()]: (
                                _compute_for(p, iid)
                            )
                            for position in computable_positions
                        ],
                        return_exceptions=True,
                    )
                    for position, signal_result in zip(
                        computable_positions, signal_results, strict=False
                    ):
                        if isinstance(signal_result, Exception):
                            rsi_14 = None
                            voting_result = None
                        else:
                            rsi_14, voting_result = signal_result
                        signal = _build_crypto_strategy_signal(
                            position, rsi_14=rsi_14, voting_result=voting_result
                        )
                        if signal:
                            position["strategy_signal"] = signal
                except Exception as exc:
                    logger.debug("Failed to compute crypto strategy signals: %s", exc)

    grouped_accounts: dict[str, dict[str, Any]] = {}
    for position in positions:
        account_id = position["account"]
        grouped = grouped_accounts.setdefault(
            account_id,
            {
                "account": account_id,
                "broker": position["broker"],
                "account_name": position["account_name"],
                # ROB-357 — per-account provenance label so an Upbit group
                # never inherits the KIS routing default.
                "account_mode": _provenance_account_mode(
                    broker=position.get("broker"),
                    source=position.get("source"),
                    routing_mode=routing_account_mode,
                ),
                # ROB-420 — authoritative sellability: manual (toss/samsung)
                # holdings are reference-only and not routable by order tools.
                "order_routable": _account_order_routable(
                    source=position.get("source"),
                    broker=position.get("broker"),
                ),
                "positions": [],
            },
        )
        # ROB-541 — stamp the resolved routing mode so the per-position
        # account_mode (added by position_to_output) matches the GROUP label
        # exactly, including kis_mock scopes.
        position.setdefault("routing_mode", routing_account_mode)
        output = _position_to_output(position)
        if inventory_only:
            output["currency"] = position.get("currency")
            output["avg_buy_price"] = position.get(
                "inventory_average_cost", position.get("avg_buy_price")
            )
        grouped["positions"].append(output)

    accounts = [grouped_accounts[key] for key in sorted(grouped_accounts.keys())]
    summary = _build_holdings_summary(positions, include_current_price)
    reported_minimum_value = minimum_value
    if not inventory_only and minimum_value is None:
        reported_minimum_value = _DEFAULT_MINIMUM_VALUES.copy()

    return {
        "filters": {
            "account": resolved_account_filter,
            "account_name": account_name,
            "market": _INSTRUMENT_TO_MARKET.get(resolved_market_filter),
            "include_current_price": include_current_price,
            "minimum_value": reported_minimum_value,
        },
        "filtered_count": filtered_count,
        "filter_reason": filter_reason,
        "total_accounts": len(accounts),
        "total_positions": len(positions),
        "summary": summary,
        "accounts": accounts,
        "errors": errors,
    }


def _summary_top_movers(
    positions: list[dict[str, Any]], *, limit: int = 5
) -> list[dict[str, Any]]:
    candidates: list[tuple[float, dict[str, Any]]] = []
    for position in positions:
        profit_rate = _to_optional_float(position.get("profit_rate"))
        if profit_rate is None:
            continue
        candidates.append((abs(profit_rate), position))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [
        {
            "symbol": position.get("symbol"),
            "account": position.get("account"),
            "profit_rate": position.get("profit_rate"),
            "profit_loss": position.get("profit_loss"),
            "evaluation_amount": position.get("evaluation_amount"),
        }
        for _, position in candidates[:limit]
    ]


async def _get_portfolio_summary_impl(
    *,
    account: str | None = None,
    market: str | None = None,
    include_current_price: bool = False,
    account_name: str | None = None,
    user_id: int = _MCP_USER_ID,
    is_mock: bool = False,
    routing_account_mode: str = "kis_live",
) -> dict[str, Any]:
    """Return bounded holdings metadata for briefing/calendar consumers.

    ``include_current_price`` is accepted for call-site compatibility but this
    read model intentionally never performs per-symbol quote enrichment. The
    broker balance snapshot's own metrics are retained when available.
    """
    del include_current_price
    (
        positions,
        errors,
        resolved_market_filter,
        resolved_account_filter,
    ) = await _collect_portfolio_positions(
        account=account,
        market=market,
        include_current_price=False,
        account_name=account_name,
        user_id=user_id,
        is_mock=is_mock,
        need_sellable=False,
        preserve_snapshot_metrics=True,
    )

    grouped_accounts: dict[str, dict[str, Any]] = {}
    held_pairs: list[tuple[str, str]] = []
    for position in positions:
        account_id = str(position["account"])
        grouped = grouped_accounts.setdefault(
            account_id,
            {
                "account": account_id,
                "broker": position.get("broker"),
                "account_name": position.get("account_name"),
                "account_mode": _provenance_account_mode(
                    broker=position.get("broker"),
                    source=position.get("source"),
                    routing_mode=routing_account_mode,
                ),
                "order_routable": _account_order_routable(
                    source=position.get("source"),
                    broker=position.get("broker"),
                ),
                "position_count": 0,
            },
        )
        grouped["position_count"] += 1
        held_pairs.append((str(position["market"]), str(position["symbol"])))

    accounts = [grouped_accounts[key] for key in sorted(grouped_accounts)]
    return {
        "filters": {
            "account": resolved_account_filter,
            "account_name": account_name,
            "market": _INSTRUMENT_TO_MARKET.get(resolved_market_filter),
            "include_current_price": False,
        },
        "total_accounts": len(accounts),
        "total_positions": len(positions),
        # Snapshot metrics are retained without triggering a quote fanout.
        "summary": _build_holdings_summary(positions, True),
        "top_movers": _summary_top_movers(positions),
        "accounts": accounts,
        "held_pairs": held_pairs,
        "errors": errors,
    }


async def _get_position_impl(
    *,
    symbol: str,
    market: str | None = None,
    account_mode: str | None = None,
    account_type: str | None = None,
    paper_account: str | None = None,
) -> dict[str, Any]:
    """Implementation for get_position tool.

    ``account_type``:
        - "real": existing behaviour — scan live brokerage + manual holdings.
        - "paper": scan paper trading accounts only. ``paper_account`` selects
          a specific named paper account; None means all active paper accounts.
    """
    symbol = (symbol or "").strip()
    if not symbol:
        raise CallerInputError("symbol is required")

    routing = normalize_account_mode(
        account_mode=account_mode,
        account_type=account_type,
    )

    parsed_market = _parse_holdings_market_filter(market)
    if parsed_market == "equity_us":
        query_symbol = _normalize_position_symbol(symbol, "equity_us")
    elif parsed_market == "equity_kr":
        query_symbol = _normalize_position_symbol(symbol, "equity_kr")
    elif parsed_market == "crypto":
        query_symbol = _normalize_position_symbol(symbol, "crypto")
    else:
        query_symbol = symbol.strip().upper()

    if routing.is_db_simulated:
        token = "paper" if not paper_account else f"paper:{paper_account}"
        positions, errors, _, _ = await _collect_portfolio_positions(
            account=token,
            market=market,
            include_current_price=True,
            need_sellable=False,
        )
    else:
        if routing.is_kis_mock:
            missing = validate_kis_mock_config()
            if missing:
                raise RuntimeError(
                    "KIS mock account is disabled or missing required "
                    "configuration: " + ", ".join(missing)
                )
        positions, errors, _, _ = await _collect_portfolio_positions(
            account=None,
            market=market,
            include_current_price=True,
            is_mock=routing.is_kis_mock,
            need_sellable=False,
        )

    matched_positions = [
        position
        for position in positions
        if _is_position_symbol_match(
            position_symbol=position["symbol"],
            query_symbol=query_symbol,
            instrument_type=position["instrument_type"],
        )
    ]

    if not matched_positions:
        return apply_account_routing_metadata(
            {
                "symbol": query_symbol,
                "market": _INSTRUMENT_TO_MARKET.get(parsed_market),
                "has_position": False,
                "status": "미보유",
                "position_count": 0,
                "positions": [],
                "errors": errors,
            },
            routing,
        )

    matched_positions.sort(
        key=lambda position: (
            position["account"],
            position["market"],
            position["symbol"],
        )
    )

    # ROB-541 — stamp the resolved routing mode so the per-position
    # account_mode (added by position_to_output) matches the routing scope
    # exactly, including kis_mock. Mirrors _get_holdings_impl (~1150).
    for position in matched_positions:
        position.setdefault("routing_mode", routing.account_mode)

    return apply_account_routing_metadata(
        {
            "symbol": query_symbol,
            "market": _INSTRUMENT_TO_MARKET.get(parsed_market),
            "has_position": True,
            "status": "보유",
            "position_count": len(matched_positions),
            "accounts": sorted({position["account"] for position in matched_positions}),
            "positions": [
                {
                    "account": position["account"],
                    "broker": position["broker"],
                    "account_name": position["account_name"],
                    **_position_to_output(position),
                }
                for position in matched_positions
            ],
            "errors": errors,
        },
        routing,
    )


async def _update_manual_holdings_impl(
    *,
    holdings: list[dict[str, Any]],
    broker: str = "toss",
    account_name: str = "기본 계좌",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Implementation for update_manual_holdings tool."""
    if not holdings:
        return {
            "success": False,
            "error": "holdings list is required",
            "dry_run": dry_run,
        }

    try:
        async with AsyncSessionLocal() as db:
            service = ScreenshotHoldingsService(db)
            user_id = _env_int("MCP_USER_ID", 1)
            result = await service.resolve_and_update(
                user_id=user_id,
                holdings_data=holdings,
                broker=broker,
                account_name=account_name,
                dry_run=dry_run,
            )
            return result
    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
            "dry_run": dry_run,
            "broker": broker,
            "account_name": account_name,
        }


def _register_portfolio_tools_impl(mcp: FastMCP) -> None:
    @mcp.tool(
        name="get_holdings",
        description=(
            "Get holdings grouped by account. Supports account filter "
            "(kis/upbit/toss/samsung_pension/isa/paper/paper:<이름>) and market "
            "filter (kr/us/crypto). Cash balances are excluded. minimum_value "
            "filters out low-value positions when include_current_price=True. "
            "When minimum_value is None (default), per-currency thresholds are "
            "applied: KRW=5000, USD=10. Explicit number uses uniform threshold. "
            "Response includes filtered_count, filter_reason, per-symbol "
            "price lookup errors, and broker-level API errors (potentially "
            "marked degraded=true during outages). "
            "Use account_mode={'db_simulated','kis_mock','kis_live'} "
            "(preferred); account_type aliases are deprecated and emit warnings. "
            "Live positions expose broker_sellable_quantity, tactical "
            "sellable_quantity, protected_quantity, protection_state, and "
            "sellable_observed. The deprecated fresh_sellable flag is retained "
            "for compatibility. Live order tools still perform their own fresh "
            "broker preflight. "
            "include_ledger_lots=True (default False, output unchanged) adds a "
            "read-only ledger_lots block to KIS live KR and US positions: FIFO lots from "
            "authoritative execution_ledger rows (not the broker avg cost), "
            "freshness, a quantity cross-check against the broker quantity, and "
            "own-open-buy evidence; ledger_state='unknown' whenever it cannot be "
            "trusted. No broker call; external (KIS app) orders stay unverifiable. "
        ),
    )
    async def get_holdings(
        account: str | None = None,
        market: str | None = None,
        include_current_price: bool = True,
        minimum_value: float | None = None,
        account_name: str | None = None,
        account_mode: str | None = None,
        account_type: str | None = None,
        fresh_sellable: bool = False,
        include_ledger_lots: bool = False,
    ) -> dict[str, Any]:
        routing = normalize_account_mode(
            account_mode=account_mode,
            account_type=account_type,
        )
        if routing.is_db_simulated and account is None:
            account = "paper"
        if routing.is_kis_mock:
            missing = validate_kis_mock_config()
            if missing:
                raise RuntimeError(
                    "KIS mock account is disabled or missing required "
                    "configuration: " + ", ".join(missing)
                )
        response = apply_account_routing_metadata(
            await _get_holdings_impl(
                account=account,
                market=market,
                include_current_price=include_current_price,
                minimum_value=minimum_value,
                account_name=account_name,
                is_mock=routing.is_kis_mock,
                routing_account_mode=routing.account_mode,
                fresh_sellable=fresh_sellable,
            ),
            routing,
        )
        if include_ledger_lots:
            # #963 — opt-in, DB-only, never fails the response (see module).
            await attach_ledger_lots(
                response,
                kis_live_routing=not (routing.is_kis_mock or routing.is_db_simulated),
            )
        # ROB-357 — a crypto/Upbit-scoped read carries no meaningful KIS routing
        # selector. When the caller did not explicitly choose a KIS/paper mode,
        # surface the Upbit-live provenance at the top level instead of echoing
        # the ``kis_live`` default. Order routing is untouched.
        explicit_selector = account_mode is not None or account_type is not None
        crypto_scoped = (
            _parse_holdings_market_filter(market) == "crypto"
            or (account or "").strip().lower() == "upbit"
        )
        if not explicit_selector and crypto_scoped:
            response["account_mode"] = UPBIT_LIVE_PROVENANCE
        toss_api_scoped = (account or "").strip().lower() == "toss" and any(
            position.get("source") == "toss_api"
            for account_group in response.get("accounts", [])
            for position in account_group.get("positions", [])
        )
        if not explicit_selector and toss_api_scoped:
            response["account_mode"] = TOSS_API_PROVENANCE
        return response

    @mcp.tool(
        name="get_position",
        description=(
            "Check whether a symbol is currently held and return detailed "
            "positions across all accounts. account_type='real' (default) scans "
            "live brokerage and manual holdings; account_type='paper' scans "
            "paper trading accounts, optionally scoped by paper_account. "
            "Use account_mode={'db_simulated','kis_mock','kis_live'} "
            "(preferred); account_type aliases are deprecated and emit warnings. "
            "Returns status='미보유' when no position exists."
        ),
    )
    async def get_position(
        symbol: str,
        market: str | None = None,
        account_mode: str | None = None,
        account_type: str | None = None,
        paper_account: str | None = None,
    ) -> dict[str, Any]:
        return await _get_position_impl(
            symbol=symbol,
            market=market,
            account_mode=account_mode,
            account_type=account_type,
            paper_account=paper_account,
        )

    @mcp.tool(
        name="update_manual_holdings",
        description=(
            "Update manual holdings from parsed securities app screenshot data. "
            "Uses upsert by default and supports action='remove' for sold holdings."
        ),
    )
    async def update_manual_holdings(
        holdings: list[dict[str, Any]],
        broker: str = "toss",
        account_name: str = "기본 계좌",
        dry_run: bool = True,
    ) -> dict[str, Any]:
        return await _update_manual_holdings_impl(
            holdings=holdings,
            broker=broker,
            account_name=account_name,
            dry_run=dry_run,
        )

    @mcp.tool(
        name="get_cash_balance",
        description=(
            "Query available cash balances from all accounts. "
            "Supports Upbit (KRW), KIS domestic (KRW), KIS overseas (USD), "
            "and paper trading accounts (account='paper' or 'paper:<name>'). "
            "Returns detailed balance information including orderable amounts. "
            "Use account_mode={'db_simulated','kis_mock','kis_live'} "
            "(preferred); account_type aliases are deprecated and emit warnings."
        ),
    )
    async def get_cash_balance(
        account: str | None = None,
        account_mode: str | None = None,
        account_type: str | None = None,
    ) -> dict[str, Any]:
        routing = normalize_account_mode(
            account_mode=account_mode,
            account_type=account_type,
        )
        if routing.is_db_simulated and account is None:
            account = "paper"
        if routing.is_kis_mock:
            missing = validate_kis_mock_config()
            if missing:
                raise RuntimeError(
                    "KIS mock account is disabled or missing required "
                    "configuration: " + ", ".join(missing)
                )
        return apply_account_routing_metadata(
            await _get_cash_balance_impl(
                account=account,
                is_mock=routing.is_kis_mock,
            ),
            routing,
        )

    @mcp.tool(
        name="get_available_capital",
        description=(
            "Query orderable capital across KIS, Upbit, manual cash, and "
            "paper trading accounts (account='paper' or 'paper:<name>'). "
            "Converts USD orderable cash to KRW and can optionally exclude "
            "manual cash. Manual cash is stored via set_user_setting/"
            "get_user_setting with key='manual_cash'; it is not added for "
            "paper account queries. Manual cash older than 3 days is flagged "
            "stale_warning=true as a freshness warning only: the stored "
            "amount still counts in summary.total_orderable_krw and the "
            "deployment-cap parking term (parking_balance_source="
            "operator_value_stale_warning). Only an invalid stored amount is "
            "excluded (invalid_amount=true, surfaced in errors[]). "
            "Use account_mode={'db_simulated','kis_mock','kis_live'} "
            "(preferred); account_type aliases are deprecated and emit warnings."
        ),
    )
    async def get_available_capital(
        account: str | None = None,
        account_mode: str | None = None,
        account_type: str | None = None,
        include_manual: bool = True,
    ) -> dict[str, Any]:
        routing = normalize_account_mode(
            account_mode=account_mode,
            account_type=account_type,
        )
        if routing.is_db_simulated and account is None:
            account = "paper"
        if routing.is_kis_mock:
            missing = validate_kis_mock_config()
            if missing:
                raise RuntimeError(
                    "KIS mock account is disabled or missing required "
                    "configuration: " + ", ".join(missing)
                )
        return apply_account_routing_metadata(
            await _get_available_capital_impl(
                account=account,
                include_manual=include_manual,
                is_mock=routing.is_kis_mock,
            ),
            routing,
        )


__all__ = [
    "PORTFOLIO_TOOL_NAMES",
    "_register_portfolio_tools_impl",
    "_collect_portfolio_positions",
    "_get_indicators_impl",
    "_get_holdings_impl",
    "_get_portfolio_summary_impl",
    "_get_position_impl",
    "_update_manual_holdings_impl",
]
