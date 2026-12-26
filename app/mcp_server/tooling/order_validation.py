"""Order validation, price lookup, and preview logic."""

from __future__ import annotations

import datetime
import json
import math
import time
from dataclasses import dataclass
from typing import Any, Final

import app.services.brokers.upbit.client as upbit_service
import app.services.market_data as market_data_service
from app.core.config import settings
from app.core.symbol import to_upbit_symbol
from app.core.timezone import now_kst
from app.mcp_server.caller_identity import get_caller_agent_id, get_caller_source
from app.mcp_server.caller_input_errors import CallerInputError
from app.mcp_server.tooling.kis_mock_ledger import _get_kis_mock_shadow_exposure
from app.mcp_server.tooling.market_data_quotes import (
    _fetch_quote_equity_kr,
    _fetch_quote_equity_us,
)
from app.mcp_server.tooling.market_session import (
    DATA_STATE_PREMARKET_UNAVAILABLE,
    kr_market_data_state,
)
from app.mcp_server.tooling.portfolio_cash import (
    get_cash_balance_impl,
)
from app.mcp_server.tooling.shared import logger
from app.mcp_server.tooling.shared import to_float as _to_float
from app.services.brokers.kis import (
    KISClient,
)
from app.services.brokers.kis.domestic_orders import _domestic_exchange_route
from app.services.brokers.kis.overseas_cash import (
    KIS_OVERSEAS_USD_BALANCE_ORDERABLE_MISMATCH,
    KISOverseasUsdCashUnavailable,
)
from app.services.brokers.upbit.client import (
    parse_upbit_account_row as _parse_upbit_account_row,
)
from app.services.order_proposals.cash_funding_exemption import CashFundingVerdict
from app.services.order_proposals.mandate_quote import parse_kis_book, resolve_book_at
from app.services.order_proposals.parking_sell_exemption import ParkingSellContext
from app.services.protected_quantity_service import apply_holdings_protection


def _create_kis_client(*, is_mock: bool) -> KISClient:
    if is_mock:
        return KISClient(is_mock=True)
    return KISClient()


async def _call_kis(method: Any, *args: Any, is_mock: bool, **kwargs: Any) -> Any:
    if is_mock:
        return await method(*args, **kwargs, is_mock=True)
    return await method(*args, **kwargs)


_TRADER_AGENT_ID_DEFAULT = "6b2192cc-14fa-4335-b572-2fe1e0cb54a7"

# ROB-912 — marketable sell(지정가<현재가)은 유리 체결이므로 허용, fat-finger 딥디스카운트만 차단. 2%는 trim_preplace ultra_near 티어(≤2%)와 대칭.
SELL_MARKETABLE_MAX_DISCOUNT: Final[float] = 0.02
# Marketable parking buys mirror the sell-side fat-finger band on the upside.
BUY_MARKETABLE_MAX_PREMIUM: Final[float] = 0.02
# hk 8071 — a limit buy above the last trade may reach the
# fresh best ask, never above last * (1 + BUY_MARKETABLE_MAX_PREMIUM). The ask
# must be at most this old when read (same 5s bound as the proposal gate).
BUY_ASK_MAX_AGE_SECONDS: Final[float] = 5.0
BUY_ASK_MAX_FUTURE_SKEW_SECONDS: Final[float] = 2.0
_SECTOR_WEIGHTS_CACHE_TTL_SECONDS: Final[float] = 30.0
_SECTOR_WEIGHTS_CACHE: dict[bool, tuple[float, dict[str, Any]]] = {}


@dataclass(frozen=True)
class DefensiveTrimContext:
    approval_issue_id: str
    requester_agent_id: str
    approval_verified_at: datetime.datetime


@dataclass(frozen=True)
class ScalpingExitContext:
    """Mock-only authorization to sell a scalping position below both the
    avg*1.01 floor and the current-price guard (stop-loss / take-profit /
    time-stop). Only constructible for is_mock=True orders gated by
    KIS_MOCK_SCALPING_ENABLED. Never threaded from any live/generic path.
    """

    strategy_id: str
    reason: str  # "stop_loss" | "take_profit" | "time_stop"


@dataclass(frozen=True)
class LossCutContext:
    """ROB-800 — sanctioned live loss-cut authorization.

    Constructed only by _validate_loss_cut_preconditions after ALL four
    preconditions pass. When present, evaluate_sell_price_guards exempts the
    avg*1.01 floor and relaxes the current-price guard to a band
    (price >= current * (1 - max_slip)). Never threaded from any other path.
    """

    retrospective_id: int
    exit_reason: str
    approval_issue_id: str
    requester_agent_id: str
    max_slip: float
    approval_verified_at: datetime.datetime


@dataclass(frozen=True)
class CashFundingContext:
    """§S177 proof token constructed from an exempt funding verdict only.

    It exempts the avg-cost floor for a cash-proxy *limit* sell but deliberately
    does not alter the marketable-discount fat-finger band.
    """

    scope_currency: str
    max_quantity: str

    @classmethod
    def from_verdict(cls, verdict: CashFundingVerdict) -> CashFundingContext:
        if (
            not verdict.exempt
            or verdict.scope_currency is None
            or verdict.max_quantity is None
        ):
            raise ValueError("cash funding context requires an exempt verdict")
        return cls(
            scope_currency=verdict.scope_currency,
            max_quantity=str(verdict.max_quantity),
        )


def evaluate_sell_price_guards(
    *,
    price: float,
    current_price: float,
    avg_price: float,
    defensive_trim_ctx: DefensiveTrimContext | None,
    scalping_exit_ctx: ScalpingExitContext | None,
    allow_loss_sell: bool = False,
    loss_cut_ctx: LossCutContext | None = None,
    cash_funding_ctx: CashFundingContext | None = None,
    parking_sell_ctx: ParkingSellContext | None = None,
) -> str | None:
    """Single source of truth for limit-sell price guards.

    Returns an error message if the price violates a guard, else None.

    Matrix:
      - scalping_exit_ctx present  -> both guards bypassed (mock scalping exit).
      - allow_loss_sell True       -> both guards bypassed (ROB-461 kis_mock equity
                                       practice: 손절 / stop-loss / loss rebalancing).
      - defensive_trim_ctx present -> floor bypassed, current-price guard enforced.
      - cash_funding_ctx present   -> avg-cost floor bypassed; marketable band remains.
      - neither                    -> both guards enforced.

    loss_cut_ctx  - When present: floor exempt; current-price guard relaxed to band
                    price >= current * (1 - max_slip). Aggregated from all four
                    preconditions (exit_reason, retrospective_id, approval_issue_id,
                    caller allowlist). Mutual exclusion with defensive_trim_ctx is
                    NOT enforced here — that's the caller's contract in
                    _place_order_impl.
    """
    if (
        sum(x is not None for x in (loss_cut_ctx, cash_funding_ctx, parking_sell_ctx))
        > 1
    ):
        # Both tokens are safety exceptions with incompatible evidence models;
        # accepting both would make precedence a permission surface.
        raise ValueError("loss_cut_ctx and cash_funding_ctx are mutually exclusive")
    if scalping_exit_ctx is not None:
        return None
    # ROB-461 — kis_mock is a practice sandbox with no real money, so a loss-sell
    # (below avg*1.01, possibly below current) must be allowed there. The caller
    # scopes this to is_mock AND equity (never crypto/live); see _preview_sell /
    # _validate_sell_side. Operator-requested: mock must let 손절/스톱로스 be practiced.
    if allow_loss_sell:
        return None
    if parking_sell_ctx is not None and (
        not math.isfinite(current_price)
        or not math.isfinite(price)
        or current_price <= 0
        or price > current_price
    ):
        return "Parking sell limit price must be marketable at the fresh current price"
    if loss_cut_ctx is not None:
        # ROB-800 — sanctioned loss_cut: floor exempt, current-price guard
        # relaxed to a downward slip band. Fat-finger deep discounts stay blocked.
        band_floor = current_price * (1.0 - loss_cut_ctx.max_slip)
        if current_price > 0 and price < band_floor:
            return (
                f"loss_cut sell price {price} below slip band floor "
                f"{band_floor:.4f} (current {current_price} * "
                f"(1 - {loss_cut_ctx.max_slip}))"
            )
        return None
    min_sell_price = avg_price * 1.01
    if (
        price < min_sell_price
        and defensive_trim_ctx is None
        and cash_funding_ctx is None
        and parking_sell_ctx is None
    ):
        return (
            f"Sell price {price} below minimum "
            f"(avg_buy_price * 1.01 = {min_sell_price:.0f})"
        )
    if current_price > 0:
        band_floor = current_price * (1.0 - SELL_MARKETABLE_MAX_DISCOUNT)
        if price < band_floor:
            return (
                f"Sell price {price} below marketable band floor "
                f"{band_floor:.4f} (current {current_price} * "
                f"(1 - {SELL_MARKETABLE_MAX_DISCOUNT}))"
            )
    return None


def evaluate_market_sell_loss_guard(
    *,
    current_price: float,
    avg_price: float,
    allow_loss_sell: bool = False,
    cash_funding_ctx: CashFundingContext | None = None,
) -> str | None:
    """ROB-518: live market sells must not realize a loss by mistake.

    A market sell executes at ~current_price, so the avg*1.01 floor that guards
    limit sells is applied against the current price here. Mock equity keeps the
    ROB-461 allow_loss_sell bypass (손절 practice). defensive_trim/scalping_exit
    are limit-only by precondition and can never reach the market path. Unknown
    cost basis (avg_price <= 0) stays fail-open, matching the limit-guard
    semantics. ``cash_funding_ctx`` is accepted only so callers cannot drop the
    context while switching order types; it grants no market-order exemption.
    """
    _ = cash_funding_ctx
    if allow_loss_sell:
        return None
    if avg_price <= 0:
        return None
    min_sell_price = avg_price * 1.01
    if current_price < min_sell_price:
        return (
            f"Live market sell blocked: current price {current_price} below "
            f"minimum (avg_buy_price * 1.01 = {round(min_sell_price, 4)}). "
            "Loss-selling is disabled on live accounts (ROB-518); use a "
            "defensive_trim limit order for a sanctioned trim."
        )
    return None


async def compute_sector_cluster_weights(
    *, market: str, account_ctx: dict[str, Any]
) -> dict[str, Any]:
    """Best-effort sector weights from stored holdings, closes and FX only.

    This is advisory preview data. Missing/stale stored evidence raises to the
    caller, which reports ``unknown`` and fails open. The short cache lets the
    dry-run preview and its send-adjacent revalidation share one DB projection.
    """
    from datetime import UTC, timedelta

    from sqlalchemy import bindparam, text

    from app.core.db import AsyncSessionLocal
    from app.services.candidate_scoring.policy import load_policy
    from app.services.trading_policy_service import sector_cluster_for

    cache_key = bool(account_ctx.get("is_mock", False))
    if cache_key:
        raise ValueError("mock holdings snapshot unavailable")
    cached = _SECTOR_WEIGHTS_CACHE.get(cache_key)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _SECTOR_WEIGHTS_CACHE_TTL_SECONDS:
        return dict(cached[1])

    snapshot_sql = text("""
        WITH snapshots AS (
            SELECT account, market, observed_at, holdings, reasons, fx, 0 AS priority
            FROM review.account_value_snapshots
            WHERE market IN ('kr', 'us', 'crypto')
              AND observed_at >= :fresh_after
            UNION ALL
            SELECT s.account, s.market, s.observed_at, s.holdings, s.reasons,
                   '{}'::jsonb AS fx, 1 AS priority
            FROM review.candidate_scoring_holdings AS s
            JOIN review.candidate_scoring_holdings_publications AS p
              ON p.snapshot_id = s.id
            WHERE s.market IN ('kr', 'us', 'crypto')
              AND s.observed_at >= :fresh_after
              AND p.published_at >= :fresh_after
        ), latest AS (
            SELECT DISTINCT ON (account, market)
                   account, market, observed_at, holdings, reasons, fx
            FROM snapshots
            ORDER BY account, market, observed_at DESC, priority DESC
        ), fx AS (
            SELECT DISTINCT ON (account) account, fx, reasons, observed_at
            FROM review.account_value_snapshots
            WHERE market = 'account' AND observed_at >= :fresh_after
            ORDER BY account, observed_at DESC
        )
        SELECT l.account, l.market, l.observed_at, l.holdings, l.reasons,
               f.fx AS account_fx, f.reasons AS account_reasons
        FROM latest AS l
        LEFT JOIN fx AS f USING (account)
    """)
    fresh_after = datetime.datetime.now(UTC) - timedelta(
        days=load_policy().holdings_stale_after_days
    )
    async with AsyncSessionLocal() as db:
        rows = (
            (await db.execute(snapshot_sql, {"fresh_after": fresh_after}))
            .mappings()
            .all()
        )
        if not rows:
            raise ValueError("stored holdings snapshot missing")

        holdings: list[dict[str, Any]] = []
        usd_krw = 0.0
        for row in rows:
            reasons = set(row["reasons"] or [])
            if reasons & {
                "holdings_read_failed",
                "invalid_broker_balance",
                "invalid_broker_holding",
                "duplicate_holding_symbol",
                "account_identity_unknown",
                "holdings_completeness_unknown",
            }:
                raise ValueError("stored holdings snapshot incomplete")
            account_fx = row.get("account_fx") or {}
            stored_rate = account_fx.get("USD/KRW", {}).get("rate")
            if stored_rate and usd_krw == 0.0:
                usd_krw = float(stored_rate)
            if row["market"] == "us" and (
                "fx_unknown" in (row.get("account_reasons") or []) or not stored_rate
            ):
                raise ValueError("stored USD/KRW rate missing")
            for item in row["holdings"] or []:
                qty = float(item.get("quantity") or 0)
                if qty <= 0:
                    continue
                holdings.append(
                    {
                        "account": row["account"],
                        "market": row["market"],
                        "symbol": str(item["symbol"]),
                        "quantity": qty,
                        "usd_krw": float(
                            account_fx.get("USD/KRW", {}).get("rate") or 0
                        ),
                    }
                )
        if not holdings:
            raise ValueError("stored portfolio is empty")

        closes: dict[tuple[str, str], float] = {}
        for position_market in ("kr", "us", "crypto"):
            symbols = sorted(
                {p["symbol"] for p in holdings if p["market"] == position_market}
            )
            if not symbols:
                continue
            if position_market == "kr":
                stmt = text("""
                    SELECT DISTINCT ON (symbol) symbol, close
                    FROM public.kr_candles_1d
                    WHERE venue = 'KRX' AND symbol IN :symbols AND time >= :fresh_after
                    ORDER BY symbol, time DESC
                """).bindparams(bindparam("symbols", expanding=True))
                params = {"symbols": symbols, "fresh_after": fresh_after}
            elif position_market == "us":
                stmt = text("""
                    SELECT DISTINCT ON (symbol) symbol, close
                    FROM public.us_candles_1d
                    WHERE symbol IN :symbols AND time >= :fresh_after
                    ORDER BY symbol, time DESC
                """).bindparams(bindparam("symbols", expanding=True))
                params = {"symbols": symbols, "fresh_after": fresh_after}
            else:
                stmt = text("""
                    SELECT DISTINCT ON (i.venue_symbol) i.venue_symbol AS symbol, c.close
                    FROM public.crypto_candles_1d AS c
                    JOIN public.crypto_instruments AS i ON i.id = c.instrument_id
                    WHERE i.venue = 'upbit' AND i.product = 'spot'
                      AND i.quote_asset = 'KRW' AND i.venue_symbol IN :symbols
                      AND c.is_closed AND c.time >= :fresh_after
                    ORDER BY i.venue_symbol, c.time DESC
                """).bindparams(bindparam("symbols", expanding=True))
                params = {"symbols": symbols, "fresh_after": fresh_after}
            for close_row in (await db.execute(stmt, params)).mappings():
                closes[(position_market, close_row["symbol"])] = float(
                    close_row["close"]
                )

    clusters: dict[str, float] = {}
    total = 0.0
    # Positions with no inline sector label need a universe lookup; defer them
    # so a portfolio of already-labelled holdings never opens a DB session.
    pending_lookups: list[tuple[str, str, float]] = []
    for pos in holdings:
        close = closes.get((pos["market"], pos["symbol"]))
        if close is None or close <= 0:
            raise ValueError(f"stored daily close missing for {pos['symbol']}")
        value = pos["quantity"] * close
        if pos["market"] == "us":
            value *= pos["usd_krw"]
        total += value
        pos_market = pos["market"] if pos["market"] in ("kr", "us") else None
        if pos_market:
            pending_lookups.append((pos["symbol"], pos_market, value))

    if pending_lookups:
        async with AsyncSessionLocal() as db:
            for symbol_val, pos_market, value in pending_lookups:
                label = await _lookup_symbol_sector_label(
                    db, symbol=symbol_val, market=pos_market
                )
                cluster = sector_cluster_for(label)
                if cluster is not None:
                    clusters[cluster] = clusters.get(cluster, 0.0) + value
    result = {"clusters": clusters, "total_krw": total, "usd_krw": usd_krw}
    _SECTOR_WEIGHTS_CACHE[cache_key] = (now, result)
    return dict(result)


async def resolve_symbol_cluster(*, symbol: str, market: str) -> str | None:
    """Resolve a symbol's sector cluster via the universe→symbol_sectors join.

    ROB-646 — best-effort; returns ``None`` on unknown symbol or missing sector.
    May raise on DB errors; the orchestrator fails open.
    """
    from app.core.db import AsyncSessionLocal
    from app.services.trading_policy_service import sector_cluster_for

    async with AsyncSessionLocal() as db:
        label = await _lookup_symbol_sector_label(db, symbol=symbol, market=market)
    return sector_cluster_for(label)


async def evaluate_sector_concentration(
    *,
    symbol: str,
    market: str,
    order_estimated_value: float | None,
    order_currency: str,
    account_ctx: dict[str, Any],
    _weights_provider: Any = compute_sector_cluster_weights,
    _cluster_resolver: Any = resolve_symbol_cluster,
) -> dict[str, Any]:
    """ROB-646 — fail-open sector-cluster concentration check for buy previews.

    Never raises, never blocks. ``verdict == "over"`` produces a soft ``warning``
    field only — Task 5 wires this into the buy-preview path without flipping any
    ``success`` flag. The broad ``except Exception`` catch-all is required by the
    fail-open contract; do not narrow it.
    """
    try:
        if market == "crypto":
            return {
                "verdict": "unknown",
                "fail_open": True,
                "reason": "crypto (no sectors)",
            }
        from app.services.trading_policy_service import get_policy_for

        policy = get_policy_for(market, "buy")
        cap = policy["thresholds"]["portfolio.sector_cluster_cap_pct"]["value"]

        cluster = await _cluster_resolver(symbol=symbol, market=market)
        if cluster is None:
            return {
                "verdict": "unknown",
                "fail_open": True,
                "reason": f"no sector-cluster mapping for {symbol}",
            }

        weights = await _weights_provider(market=market, account_ctx=account_ctx)
        total = float(weights.get("total_krw") or 0.0)
        if total <= 0:
            return {
                "verdict": "unknown",
                "fail_open": True,
                "reason": "empty portfolio total",
            }
        current_value = float(weights.get("clusters", {}).get(cluster, 0.0))
        current_pct = current_value / total * 100.0

        order_krw = _order_value_to_krw(
            order_estimated_value, order_currency, weights.get("usd_krw")
        )
        if order_krw is None:
            projected_pct = current_pct
        else:
            projected_pct = (current_value + order_krw) / (total + order_krw) * 100.0

        result: dict[str, Any] = {
            "verdict": "over" if projected_pct > float(cap) else "within",
            "cluster": cluster,
            "cap_pct": cap,
            "current_pct": round(current_pct, 2),
            "projected_pct": round(projected_pct, 2),
            "fail_open": False,
        }
        if result["verdict"] == "over":
            result["warning"] = (
                f"{cluster} projected {result['projected_pct']}% exceeds "
                f"sector-cluster cap {cap}%"
            )
        return result
    except Exception as exc:  # noqa: BLE001 — fail-open by contract
        return {"verdict": "unknown", "fail_open": True, "reason": str(exc)}


def _log_defensive_trim_bypass(
    *,
    symbol: str,
    market_type: str,
    price: float,
    current_price: float,
    avg_price: float,
    min_sell_price: float,
    defensive_trim_ctx: DefensiveTrimContext,
    phase: str,
) -> None:
    logger.warning(
        "defensive_trim_bypass_active: sell floor bypassed",
        extra={
            "symbol": symbol,
            "market_type": market_type,
            "price": price,
            "current_price": current_price,
            "avg_price": avg_price,
            "avg_buy_price": avg_price,
            "min_sell_price": min_sell_price,
            "min_floor": min_sell_price,
            "approval_issue_id": defensive_trim_ctx.approval_issue_id,
            "requester_agent_id": defensive_trim_ctx.requester_agent_id,
            "phase": phase,
        },
    )


def _log_scalping_exit_bypass(
    *,
    symbol: str,
    market_type: str,
    price: float,
    current_price: float,
    avg_price: float,
    scalping_exit_ctx: ScalpingExitContext,
    phase: str,
) -> None:
    logger.warning(
        "kis_mock_scalping_exit_bypass: sell guards bypassed",
        extra={
            "account_mode": "kis_mock",
            "symbol": symbol,
            "market_type": market_type,
            "price": price,
            "current_price": current_price,
            "avg_price": avg_price,
            "strategy_id": scalping_exit_ctx.strategy_id,
            "reason": scalping_exit_ctx.reason,
            "phase": phase,
        },
    )


def _log_mock_loss_sell_bypass(
    *,
    symbol: str,
    market_type: str,
    price: float,
    current_price: float,
    avg_price: float,
    phase: str,
) -> None:
    """ROB-461 — audit a plain kis_mock equity loss-sell bypassing the price guards."""
    logger.warning(
        "kis_mock_loss_sell_bypass: sell price guards bypassed (mock practice)",
        extra={
            "account_mode": "kis_mock",
            "symbol": symbol,
            "market_type": market_type,
            "price": price,
            "current_price": current_price,
            "avg_price": avg_price,
            "phase": phase,
        },
    )


async def _validate_defensive_trim_preconditions(
    *,
    defensive_trim: bool,
    approval_issue_id: str | None,
    side: str,
    order_type: str,
) -> DefensiveTrimContext | None:
    """Validate defensive_trim gates using middleware-extracted caller identity."""
    if not defensive_trim:
        return None
    raise CallerInputError(
        "defensive_trim_direct_path_disabled_use_order_proposal_create"
    )


_LOSS_CUT_EXIT_REASONS = frozenset({"stop_loss", "thesis_change"})
_LOSS_CUT_RETRO_TRIGGER_TYPES = frozenset({"stop_loss", "thesis_change"})
_LOSS_CUT_RETRO_MAX_AGE_HOURS = 72


async def _get_retrospective_by_id_for_loss_cut(retrospective_id: int):
    """Open a read-only session and fetch the retrospective row (ROB-800)."""
    from app.core.db import AsyncSessionLocal
    from app.services.trade_journal.trade_retrospective_service import (
        get_retrospective_by_id,
    )

    async with AsyncSessionLocal() as db:
        return await get_retrospective_by_id(db, retrospective_id)


async def _validate_loss_cut_preconditions(
    *,
    exit_intent: str | None,
    retrospective_id: int | None,
    exit_reason: str | None,
    approval_issue_id: str | None,
    side: str,
    order_type: str,
    is_mock: bool,
    symbol: str,
    proposal_flow: bool = False,
) -> tuple[LossCutContext | None, list[str]]:
    """ROB-800 — fail-closed loss_cut gate. Collects EVERY violation so a
    dry_run preview can return them all in one response. Returns (None, []) when
    not a loss_cut request.
    """
    if exit_intent != "loss_cut":
        return None, []
    if not proposal_flow:
        return None, ["loss_cut_direct_path_disabled_use_order_proposal_create"]

    errors: list[str] = []

    if side != "sell":
        errors.append("loss_cut requires side='sell'")
    if order_type != "limit":
        errors.append("loss_cut requires order_type='limit' (market orders blocked)")
    if is_mock:
        errors.append("loss_cut is live-only; use allow_loss_sell for mock practice")

    resolved_exit_reason = (exit_reason or "").strip()
    if resolved_exit_reason not in _LOSS_CUT_EXIT_REASONS:
        errors.append(
            "loss_cut requires structured exit_reason in "
            f"{sorted(_LOSS_CUT_EXIT_REASONS)}"
        )

    caller_agent_id = get_caller_agent_id()
    allowlist = getattr(
        settings, "loss_cut_allowed_agent_ids", [_TRADER_AGENT_ID_DEFAULT]
    )
    if not caller_agent_id:
        errors.append(
            "caller identity unavailable — loss_cut requires authenticated caller"
        )
    elif caller_agent_id not in allowlist:
        errors.append(
            f"caller agent {caller_agent_id} not permitted for loss_cut "
            "(add to LOSS_CUT_ALLOWED_AGENT_IDS)"
        )

    retro = None
    if retrospective_id is None:
        errors.append(
            "loss_cut requires retrospective_id (no retrospective, no loss_cut)"
        )
    else:
        try:
            retro = await _get_retrospective_by_id_for_loss_cut(retrospective_id)
        except Exception:
            retro = None
        if retro is None:
            errors.append(f"retrospective_id {retrospective_id} not found")
        else:
            if (retro.symbol or "").strip().upper() != symbol.strip().upper():
                errors.append(
                    f"retrospective_id {retrospective_id} symbol {retro.symbol} "
                    f"does not match order symbol {symbol}"
                )
            if retro.trigger_type not in _LOSS_CUT_RETRO_TRIGGER_TYPES:
                errors.append(
                    f"retrospective trigger_type {retro.trigger_type} not in "
                    f"{sorted(_LOSS_CUT_RETRO_TRIGGER_TYPES)}"
                )
            created = retro.created_at
            if created is not None:
                if created.tzinfo is None:
                    created = created.replace(tzinfo=datetime.UTC)
                age = datetime.datetime.now(datetime.UTC) - created
                if age > datetime.timedelta(hours=_LOSS_CUT_RETRO_MAX_AGE_HOURS):
                    errors.append(
                        f"retrospective_id {retrospective_id} is stale "
                        f"(> {_LOSS_CUT_RETRO_MAX_AGE_HOURS}h old)"
                    )

    resolved_approval_issue_id = (
        approval_issue_id.strip() if isinstance(approval_issue_id, str) else ""
    )
    if not resolved_approval_issue_id:
        errors.append("loss_cut requires approval_issue_id")

    if errors:
        return None, errors

    return (
        LossCutContext(
            retrospective_id=retrospective_id,  # type: ignore[arg-type]
            exit_reason=resolved_exit_reason,
            approval_issue_id=resolved_approval_issue_id,
            requester_agent_id=caller_agent_id,  # type: ignore[arg-type]
            max_slip=_loss_cut_max_slip_value(),
            approval_verified_at=datetime.datetime.now(datetime.UTC),
        ),
        [],
    )


def _loss_cut_max_slip_value() -> float:
    from app.services.trading_policy_service import loss_cut_max_slip

    return loss_cut_max_slip()


_SCALPING_EXIT_REASONS = frozenset({"stop_loss", "take_profit", "time_stop"})


def _resolve_scalping_exit_context(
    *,
    scalping_exit: bool,
    strategy_id: str | None,
    reason: str | None,
    side: str,
    order_type: str,
    is_mock: bool,
) -> ScalpingExitContext | None:
    """Fail-closed resolution of a mock scalping exit authorization.

    Returns None when not requested. Raises ValueError on any condition that
    would let a live/generic order acquire the bypass.
    """
    if not scalping_exit:
        return None
    if not settings.kis_mock_scalping_enabled:
        raise ValueError("scalping_exit requires KIS_MOCK_SCALPING_ENABLED=true")
    if not is_mock:
        raise CallerInputError("scalping_exit is only available for kis_mock orders")
    if side != "sell":
        raise CallerInputError("scalping_exit requires side='sell'")
    if order_type != "limit":
        raise CallerInputError("scalping_exit requires order_type='limit'")
    if not strategy_id:
        raise CallerInputError("scalping_exit requires strategy_id")
    resolved_reason = reason or "stop_loss"
    if resolved_reason not in _SCALPING_EXIT_REASONS:
        raise CallerInputError(f"invalid scalping_exit reason: {resolved_reason}")
    return ScalpingExitContext(strategy_id=strategy_id, reason=resolved_reason)


async def _premarket_nxt_price_for_kr(symbol: str) -> float | None:
    """ROB-463: live NXT price for a KR equity during pre-market, else None.

    Returns None (so the caller falls back to the KRX quote) when it is not the
    KR pre-market session, when the symbol has no NXT book, or on any fetch error
    — the order path must never be blocked by this best-effort price source.
    Priced as the NXT 예상체결가 (expected_price) when present, else the best
    bid/ask mid (or whichever single side exists).
    """
    if kr_market_data_state() != DATA_STATE_PREMARKET_UNAVAILABLE:
        return None
    try:
        book = await market_data_service.get_orderbook(symbol, "kr", venue="nxt")
    except Exception as exc:  # best-effort; never block the order on pricing
        logger.warning("NXT pre-market price fetch failed for %s: %s", symbol, exc)
        return None
    if book is None or book.is_empty_book:
        return None
    if book.expected_price:
        return float(book.expected_price)
    best_ask = book.asks[0].price if book.asks else None
    best_bid = book.bids[0].price if book.bids else None
    if best_ask and best_bid:
        return (best_ask + best_bid) / 2.0
    single = best_ask or best_bid
    return float(single) if single else None


async def _fresh_best_ask_for_buy(
    symbol: str, market_type: str, *, is_mock: bool
) -> float | None:
    """Read the execution venue's ask when its freshness can be established."""
    try:
        if market_type == "equity_kr":
            route = await _domestic_exchange_route(symbol, is_mock=is_mock)
            market_code = "UN" if route == "SOR" else "J"
            # The mock account must read the mock host's book: the buy ceiling
            # check belongs to the venue the order executes on.
            output1, output2 = await KISClient(
                is_mock=is_mock
            ).inquire_orderbook_snapshot(symbol, market_code)
            received_at = now_kst()
            book = parse_kis_book(output1, output2=output2)
            best_ask = book.best_ask
            as_of = resolve_book_at(
                book.broker_book_time, book.broker_book_date, received_at
            )
        elif market_type == "crypto":
            snapshot = await market_data_service.get_orderbook(symbol, "crypto")
            if snapshot is None or snapshot.is_empty_book or not snapshot.asks:
                return None
            best_ask = snapshot.asks[0].price
            as_of = snapshot.as_of
        else:
            # KIS's US day-market book does not cover ordinary US orders.
            return None
    except Exception as exc:
        logger.warning("Buy ask read failed for %s: %s", symbol, type(exc).__name__)
        return None
    if best_ask is None or not math.isfinite(best_ask) or best_ask <= 0:
        return None
    if as_of is None or as_of.utcoffset() is None:
        return None
    age_seconds = (now_kst() - as_of).total_seconds()
    if (
        age_seconds > BUY_ASK_MAX_AGE_SECONDS
        or age_seconds < -BUY_ASK_MAX_FUTURE_SKEW_SECONDS
    ):
        return None
    return float(best_ask)


async def _get_current_price_for_order(symbol: str, market_type: str) -> float | None:
    if market_type == "crypto":
        prices = await upbit_service.fetch_multiple_current_prices(
            [symbol], use_cache=False
        )
        return prices.get(symbol)
    if market_type == "equity_kr":
        # ROB-463: during KR pre-market, the KRX quote is the prior close — using
        # it as "current price" falsely rejected valid pre-market buys. Prefer the
        # live NXT orderbook price when available; otherwise fall back to KRX.
        nxt_price = await _premarket_nxt_price_for_kr(symbol)
        if nxt_price is not None:
            return nxt_price
        quote = await _fetch_quote_equity_kr(symbol)
        return float(quote.get("price")) if quote.get("price") else None

    quote = await _fetch_quote_equity_us(symbol)
    return float(quote.get("price")) if quote.get("price") else None


def _no_holdings_sell_message(symbol: str, market_type: str, is_mock: bool) -> str:
    """Disambiguate a sell-side holdings miss (ROB-420).

    For equities the order tools route only to the KIS subaccount, so a miss may
    mean the symbol is held in another (reference-only) broker subaccount rather
    than not held at all. Crypto routes to Upbit, so keep an Upbit-specific note.
    """
    if market_type == "crypto":
        return f"No holdings found for {symbol} on Upbit"
    channel = "kis_mock" if is_mock else "kis_live"
    if bool(getattr(settings, "toss_api_enabled", False)):
        return (
            f"No sellable holdings for {symbol} in the KIS subaccount that "
            f"{channel} routes to. Toss API and manual Samsung/legacy holdings "
            "are reference-only until their own live-order tools are enabled. "
            "Check get_holdings 'order_routable'/'account_mode'."
        )
    else:
        return (
            f"No sellable holdings for {symbol} in the KIS subaccount that "
            f"{channel} routes to. Holdings in other broker subaccounts "
            f"(e.g. toss/samsung) are reference-only and cannot be sold via this "
            f"channel — check get_holdings 'order_routable'/'account_mode'."
        )


def _order_value_to_krw(
    value: float | None, currency: str, usd_krw: Any
) -> float | None:
    """ROB-646 — convert an order's estimated value to KRW (best-effort).

    Returns ``None`` when the value is ``None`` or the currency is unsupported /
    FX rate unavailable. The caller (``evaluate_sector_concentration``) treats
    ``None`` as "skip the order from the projection" (fail-open).
    """
    if value is None:
        return None
    cur = (currency or "").upper()
    if cur in ("KRW", "₩", ""):
        return float(value)
    if cur in ("USD", "$"):
        rate = float(usd_krw or 0.0)
        return float(value) * rate if rate > 0 else None
    return None


async def _lookup_symbol_sector_label(
    db: Any, *, symbol: str, market: str
) -> str | None:
    """ROB-646 — return a symbol's sector label via the universe→symbol_sectors join.

    Best-effort read over existing tables. Returns ``None`` on unknown symbol,
    unknown market, or missing sector. Migration 0 — reads only.
    """
    from sqlalchemy import select

    from app.models.symbol_sectors import SymbolSector

    if market == "kr":
        from app.models.kr_symbol_universe import KRSymbolUniverse as Univ
    elif market == "us":
        from app.core.symbol import to_db_symbol
        from app.models.us_symbol_universe import USSymbolUniverse as Univ

        symbol = to_db_symbol(symbol)
    else:
        return None
    stmt = (
        select(SymbolSector.name_kr, SymbolSector.name_en)
        .join(Univ, Univ.sector_id == SymbolSector.id)
        .where(Univ.symbol == symbol)
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    if not row:
        return None
    return row[0] or row[1]


async def _get_holdings_for_order(
    symbol: str, market_type: str, is_mock: bool = False
) -> dict[str, Any] | None:
    async def _with_protection(
        holdings: dict[str, Any], *, account_scope: str, market: str
    ) -> dict[str, Any]:
        # C1 deliberately decorates only the live read.  The mock baseline
        # remains byte-for-byte on its existing quantity semantics.
        return await apply_holdings_protection(
            holdings,
            account_scope=account_scope,
            market=market,
            symbol=symbol,
            is_mock=is_mock,
        )

    if market_type == "crypto":
        coins = await upbit_service.fetch_my_coins()
        currency = to_upbit_symbol(symbol).partition("-")[2]
        for coin in coins:
            if coin.get("currency") == currency:
                parsed = _parse_upbit_account_row(coin)
                return await _with_protection(
                    {
                        "quantity": parsed["orderable_quantity"],
                        "total_quantity": parsed["total_quantity"],
                        "locked": parsed["locked"],
                        "avg_price": parsed["avg_buy_price"],
                        "sellable_observed": True,
                    },
                    account_scope="upbit_live",
                    market="crypto",
                )
        return None

    kis = _create_kis_client(is_mock=is_mock)
    if market_type == "equity_kr":
        stocks = await _call_kis(kis.fetch_my_stocks, is_mock=is_mock)
        for stock in stocks:
            stock_code = str(stock.get("pdno", "")).strip().upper()
            if stock_code != symbol.upper():
                continue
            total_quantity = _to_float(stock.get("hldg_qty"), default=0.0)
            orderable_raw = stock.get("ord_psbl_qty")
            orderable_quantity = (
                total_quantity
                if orderable_raw in {None, ""}
                else _to_float(orderable_raw, default=0.0)
            )
            return await _with_protection(
                {
                    "quantity": orderable_quantity,
                    "broker_sellable_quantity": (
                        None if orderable_raw in {None, ""} else orderable_quantity
                    ),
                    "total_quantity": total_quantity,
                    "locked": max(total_quantity - orderable_quantity, 0.0),
                    "avg_price": _to_float(stock.get("pchs_avg_pric"), default=0.0),
                    "sellable_observed": orderable_raw not in {None, ""},
                },
                account_scope="kis_live",
                market="kr",
            )
        return None

    us_stocks = await _call_kis(kis.fetch_my_us_stocks, is_mock=is_mock)
    for stock in us_stocks:
        stock_code = str(stock.get("ovrs_pdno", "")).strip().upper()
        if stock_code != symbol.upper():
            continue
        total_quantity = _to_float(stock.get("ovrs_cblc_qty"), default=0.0)
        orderable_raw = stock.get("ord_psbl_qty")
        if orderable_raw in {None, ""}:
            orderable_raw = stock.get("ovrs_ord_psbl_qty")
        orderable_quantity = (
            total_quantity
            if orderable_raw in {None, ""}
            else _to_float(orderable_raw, default=0.0)
        )
        return await _with_protection(
            {
                "quantity": orderable_quantity,
                "broker_sellable_quantity": (
                    None if orderable_raw in {None, ""} else orderable_quantity
                ),
                "total_quantity": total_quantity,
                "locked": max(total_quantity - orderable_quantity, 0.0),
                "avg_price": _to_float(stock.get("pchs_avg_pric"), default=0.0),
                "sellable_observed": orderable_raw not in {None, ""},
            },
            account_scope="kis_live",
            market="us",
        )
    return None


async def _live_kis_orderable(account_token: str) -> float:
    """live KIS 주문가능(orderable) — 단일 소스 = get_available_capital의 소스.

    ``account_token``: "kis_domestic" (KRW) | "kis_overseas" (USD).
    ROB-596 이후 ``get_cash_balance_impl``은 브로커 주문가능 필드(이미 미체결 매수를
    net한 실시간 값)를 추가 차감 없이 그대로 반환한다(double-count 방지). 따라서
    precheck가 get_available_capital과 동일한 orderable을 본다.
    """
    result = await get_cash_balance_impl(account=account_token, is_mock=False)
    for acc in result.get("accounts", []):
        if acc.get("account") == account_token:
            if (
                account_token == "kis_overseas"
                and acc.get("unavailable_reason")
                == KIS_OVERSEAS_USD_BALANCE_ORDERABLE_MISMATCH
            ):
                raise KISOverseasUsdCashUnavailable(
                    KIS_OVERSEAS_USD_BALANCE_ORDERABLE_MISMATCH
                )
            return float(acc.get("orderable") or 0.0)
    raise RuntimeError(f"{account_token} orderable not found in cash balance")


async def _live_kis_balance_breakdown(
    market_type: str, orderable: float
) -> dict[str, Any] | None:
    """ROB-625 — 잔액부족 에러 진단용 KIS 필드 breakdown (read-only, graceful).

    cash(현금)와 orderable(주문가능)이 어느 KIS 필드에서 왔는지, 둘 중 무엇이 주문을
    막았는지 운영자가 에러메시지만으로 판별하게 한다. equity_us 우선 구현(ROB-625
    재현 케이스). 조회 실패/미지원이면 ``None`` 을 반환해 잔액체크 자체는 절대 막지
    않는다. 잔액부족 에러 경로에서만 1회 호출되므로 추가 조회 비용은 무시 가능.

    ``orderable`` 은 차단 결정에 이미 쓰인 값을 그대로 받아 breakdown에 노출한다.
    재조회 스냅샷에서 다시 읽지 않으므로, 한 에러 detail 안에서 결정값(balance)과
    breakdown의 orderable이 race로 어긋나는 일이 없다.
    """
    if market_type != "equity_us":
        return None
    try:
        result = await get_cash_balance_impl(account="kis_overseas", is_mock=False)
    except Exception as exc:  # graceful: 진단 실패가 주문 가드를 깨면 안 됨
        logger.warning("balance breakdown 조회 실패 (graceful degrade): %s", exc)
        return None
    for acc in result.get("accounts", []):
        if acc.get("account") == "kis_overseas":
            return {
                # cash는 frcr_dncl_amt1 우선, 없으면 frcr_dncl_amt_2 폴백이라 값의
                # 출처를 단정할 수 없으므로 라벨에 두 필드를 모두 명시한다.
                "cash_balance": acc.get("balance"),
                "cash_field": "frcr_dncl_amt1/frcr_dncl_amt_2",
                "orderable": orderable,
                "orderable_field": "frcr_gnrl_ord_psbl_amt",
                "source": "kis_overseas.inquire_overseas_margin",
            }
    return None


def _format_balance_breakdown_suffix(breakdown: dict[str, Any], currency: str) -> str:
    """ROB-625 — KIS 필드 breakdown을 사람이 읽을 에러 접미사로 변환."""
    value_fmt = "{:,.2f}" if currency == "USD" else "{:,.0f}"

    def _fmt(value: Any) -> str:
        return value_fmt.format(value) if isinstance(value, (int, float)) else "unknown"

    return (
        " KIS field breakdown: "
        f"cash_balance({breakdown['cash_field']})={_fmt(breakdown.get('cash_balance'))}, "
        f"orderable({breakdown['orderable_field']})={_fmt(breakdown.get('orderable'))}, "
        f"source={breakdown['source']}."
    )


async def _get_balance_for_order(market_type: str, is_mock: bool = False) -> float:
    if market_type == "crypto":
        coins = await upbit_service.fetch_my_coins()
        for coin in coins:
            if coin.get("currency") == "KRW":
                return float(coin.get("balance", 0))
        return 0.0

    if market_type == "equity_kr":
        if is_mock:
            kis = _create_kis_client(is_mock=is_mock)
            cash_summary = await _call_kis(
                kis.inquire_domestic_cash_balance,
                is_mock=is_mock,
            )
            return float(cash_summary.get("stck_cash_ord_psbl_amt") or 0)
        # ROB-419/596 — live: broker orderable via the single source
        # (== get_available_capital). ROB-596 removed the extra pending-buy
        # subtraction; the broker field is already net (no double-count).
        return await _live_kis_orderable("kis_domestic")

    if not is_mock:
        # ROB-419/596 — live US: broker orderable via the single source
        # (already net of pending buys; no extra subtraction).
        return await _live_kis_orderable("kis_overseas")

    # ROB-951: mock US is deliberately isolated from the live path above.
    # VTTS3007R's ord_psbl_frcr_amt is verified USD orderable cash. Missing or
    # failed responses raise so _check_balance_and_warn retains its fail-closed
    # handling; never coerce a failed read to zero.
    kis = _create_kis_client(is_mock=is_mock)
    buyable_amount = await kis.inquire_mock_overseas_buyable_amount()
    orderable = buyable_amount.get("ovrs_ord_psbl_amt")
    if orderable is None:
        raise RuntimeError("VTTS3007R response missing verified USD orderable cash")
    return float(orderable)


async def _record_order_history(
    symbol: str,
    side: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    amount: float,
    reason: str,
    dry_run: bool,
    error: str | None = None,
    defensive_trim: bool = False,
    approval_issue_id: str | None = None,
    requester_agent_id: str | None = None,
    caller_source: str | None = None,
) -> None:
    try:
        import redis.asyncio as redis_async

        redis_url = getattr(settings, "redis_url", None)
        if not redis_url:
            return

        redis = await redis_async.from_url(redis_url)
        recorded_at = now_kst()
        today = recorded_at.strftime("%Y-%m-%d")
        timestamp = recorded_at.strftime("%Y-%m-%d %H:%M:%S")

        key = f"order_history:{today}"
        record = {
            "timestamp": timestamp,
            "symbol": symbol,
            "side": side,
            "order_type": order_type,
            "quantity": quantity,
            "price": price,
            "amount": amount,
            "reason": reason,
            "dry_run": dry_run,
            "error": error,
            "defensive_trim": defensive_trim,
            "approval_issue_id": approval_issue_id,
            "requester_agent_id": requester_agent_id,
            "caller_source": caller_source or get_caller_source(),
        }

        await redis.rpush(key, json.dumps(record))
        await redis.expire(key, 86400)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Preview helpers (extracted from the monolithic _preview_order)
# ---------------------------------------------------------------------------


async def _preview_buy(
    *,
    symbol: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    current_price: float,
    market_type: str,
    allow_marketable_parking_buy: bool = False,
    is_mock: bool = False,
) -> dict[str, Any]:
    """Build a dry-run preview dict for a buy order."""
    result: dict[str, Any] = {
        "symbol": symbol,
        "side": "buy",
        "order_type": order_type,
        "current_price": current_price,
    }

    if order_type == "market":
        result["price"] = current_price
        if price is not None:
            estimated_value = _to_float(price, default=0.0)
        elif quantity is not None:
            estimated_value = current_price * quantity
        else:
            balance = await _get_balance_for_order(market_type)
            if market_type == "crypto":
                min_market_buy_amount = _to_float(
                    getattr(settings, "upbit_buy_amount", 0), default=0.0
                )
            else:
                min_market_buy_amount = 0.0
            estimated_value = (
                balance if balance >= min_market_buy_amount else min_market_buy_amount
            )

        if estimated_value <= 0:
            result["error"] = "order amount must be greater than 0"
            return result

        result["quantity"] = estimated_value / current_price
        result["estimated_value"] = estimated_value
        result["fee"] = estimated_value * 0.0005
        return result

    # Limit buy
    result["price"] = price
    if price is None:
        result["error"] = "price is required for limit buy orders"
        return result
    if price > current_price and not allow_marketable_parking_buy:
        ask = await _fresh_best_ask_for_buy(symbol, market_type, is_mock=is_mock)
        band_ceiling = current_price * (1.0 + BUY_MARKETABLE_MAX_PREMIUM)
        if ask is None:
            reason = (
                "KIS US order path has no proven ask source"
                if market_type == "equity_us"
                else "fresh best ask unavailable"
            )
            result["error"] = (
                f"Buy price {price} exceeds current price {current_price} "
                f"(reference=last; {reason})"
            )
            return result
        if ask <= band_ceiling:
            ceiling, reference = ask, "ask"
        else:
            ceiling, reference = band_ceiling, "last"
        if price > ceiling:
            if reference == "ask":
                result["error"] = (
                    f"Buy price {price} above fresh best ask {ask} "
                    f"(reference=ask; current price {current_price})"
                )
            else:
                result["error"] = (
                    f"Buy price {price} above marketable band ceiling "
                    f"{band_ceiling:.4f} (reference=last: current {current_price} * "
                    f"(1 + {BUY_MARKETABLE_MAX_PREMIUM}))"
                )
            return result
        result["price_reference"] = "ask"
        result["ask_price"] = ask
    if allow_marketable_parking_buy:
        band_ceiling = current_price * (1.0 + BUY_MARKETABLE_MAX_PREMIUM)
        if price > band_ceiling:
            result["error"] = (
                f"Buy price {price} above marketable band ceiling "
                f"{band_ceiling:.4f} (current {current_price} * "
                f"(1 + {BUY_MARKETABLE_MAX_PREMIUM}))"
            )
            return result
    if quantity is None:
        result["error"] = "quantity is required for limit buy orders"
        return result

    estimated_value = price * quantity
    result["quantity"] = quantity
    result["estimated_value"] = estimated_value
    result["fee"] = estimated_value * 0.0005
    return result


async def _preview_sell(
    *,
    symbol: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    current_price: float,
    market_type: str,
    defensive_trim_ctx: DefensiveTrimContext | None = None,
    is_mock: bool = False,
    scalping_exit_ctx: ScalpingExitContext | None = None,
    loss_cut_ctx: LossCutContext | None = None,
    cash_funding_ctx: CashFundingContext | None = None,
    parking_sell_ctx: ParkingSellContext | None = None,
) -> dict[str, Any]:
    """Build a dry-run preview dict for a sell order."""
    result: dict[str, Any] = {
        "symbol": symbol,
        "side": "sell",
        "order_type": order_type,
        "current_price": current_price,
    }

    holdings = await _get_holdings_for_order(symbol, market_type, is_mock=is_mock)
    if not holdings:
        result["error"] = _no_holdings_sell_message(symbol, market_type, is_mock)
        return result

    avg_price = holdings["avg_price"]
    if loss_cut_ctx is not None and holdings.get("sellable_observed") is not True:
        result["error"] = "Fresh orderable quantity is required for a loss_cut preview."
        return result
    sellable_quantity = _to_float(holdings.get("quantity"), default=0.0)
    total_quantity = _to_float(
        holdings.get("total_quantity"), default=sellable_quantity
    )
    result["observed_sellable_qty"] = sellable_quantity
    result["observed_total_qty"] = total_quantity
    result["observed_locked_qty"] = _to_float(
        holdings.get("locked"), default=max(total_quantity - sellable_quantity, 0.0)
    )
    if quantity is not None and quantity > sellable_quantity:
        result["error"] = (
            f"Requested sell quantity {quantity} exceeds orderable balance "
            f"{sellable_quantity}."
        )
        return result
    if order_type == "market":
        # ROB-518 — market sells used to skip the price guards entirely, letting
        # a live sell realize a loss in one call. Same allow_loss_sell scope as
        # the limit path (mock equity only; crypto/live stay guarded).
        allow_loss_sell = is_mock and market_type in ("equity_kr", "equity_us")
        guard_error = evaluate_market_sell_loss_guard(
            current_price=current_price,
            avg_price=avg_price,
            allow_loss_sell=allow_loss_sell,
            cash_funding_ctx=cash_funding_ctx,
        )
        if guard_error is not None:
            result["error"] = guard_error
            return result
        if allow_loss_sell and current_price < avg_price * 1.01:
            _log_mock_loss_sell_bypass(
                symbol=symbol,
                market_type=market_type,
                price=current_price,
                current_price=current_price,
                avg_price=avg_price,
                phase="preview",
            )
        order_quantity = sellable_quantity
        execution_price = current_price
        result["price"] = execution_price
    else:
        if price is None:
            result["error"] = "price is required for limit sell orders"
            return result
        # defensive_trim is live-only (Trader-agent + approval); allow_loss_sell is
        # mock-only (is_mock=True, equity). Orthogonal by design. If they ever
        # coexist, allow_loss_sell wins (it early-returns first in the guard), so the
        # logging elif chain below also gates defensive_trim on `not allow_loss_sell`.
        allow_loss_sell = is_mock and market_type in ("equity_kr", "equity_us")
        guard_error = evaluate_sell_price_guards(
            price=price,
            current_price=current_price,
            avg_price=avg_price,
            defensive_trim_ctx=defensive_trim_ctx,
            scalping_exit_ctx=scalping_exit_ctx,
            allow_loss_sell=allow_loss_sell,
            loss_cut_ctx=loss_cut_ctx,
            cash_funding_ctx=cash_funding_ctx,
            parking_sell_ctx=parking_sell_ctx,
        )
        if guard_error is not None:
            result["error"] = guard_error
            return result
        if scalping_exit_ctx is not None and price < avg_price * 1.01:
            _log_scalping_exit_bypass(
                symbol=symbol,
                market_type=market_type,
                price=price,
                current_price=current_price,
                avg_price=avg_price,
                scalping_exit_ctx=scalping_exit_ctx,
                phase="preview",
            )
        elif (
            not allow_loss_sell
            and price < avg_price * 1.01
            and defensive_trim_ctx is not None
        ):
            _log_defensive_trim_bypass(
                symbol=symbol,
                market_type=market_type,
                price=price,
                current_price=current_price,
                avg_price=avg_price,
                min_sell_price=avg_price * 1.01,
                defensive_trim_ctx=defensive_trim_ctx,
                phase="preview",
            )
        elif allow_loss_sell and (price < avg_price * 1.01 or price < current_price):
            _log_mock_loss_sell_bypass(
                symbol=symbol,
                market_type=market_type,
                price=price,
                current_price=current_price,
                avg_price=avg_price,
                phase="preview",
            )
        order_quantity = sellable_quantity if quantity is None else quantity
        execution_price = price
        result["price"] = execution_price
        # ROB-477: informational fill-risk surface. A sell limit above the
        # current price can miss the fill entirely if the market reverses.
        if current_price > 0 and price > current_price:
            distance_usd = price - current_price
            result.setdefault("warnings", []).append("sell_limit_above_market")
            result["fill_distance"] = {
                "distance_usd": round(distance_usd, 4),
                "distance_pct": round(distance_usd / current_price * 100.0, 4),
            }

    if defensive_trim_ctx is not None:
        result["defensive_trim"] = True
        result["approval_issue_id"] = defensive_trim_ctx.approval_issue_id

    if loss_cut_ctx is not None:
        result["exit_intent"] = "loss_cut"
        result["loss_cut_slip_band"] = current_price * (1.0 - loss_cut_ctx.max_slip)
        result["retrospective_id"] = loss_cut_ctx.retrospective_id
    if cash_funding_ctx is not None:
        result["exit_intent"] = "cash_funding"
        result["cash_funding_currency"] = cash_funding_ctx.scope_currency
        result["cash_funding_max_quantity"] = cash_funding_ctx.max_quantity
    if parking_sell_ctx is not None:
        result["parking_sell_exempt"] = True

    estimated_value = execution_price * order_quantity
    realized_pnl = (execution_price - avg_price) * order_quantity

    result["quantity"] = order_quantity
    result["estimated_value"] = estimated_value
    result["fee"] = estimated_value * 0.0005
    result["realized_pnl"] = realized_pnl
    result["avg_buy_price"] = avg_price
    return result


async def _preview_order(
    symbol: str,
    side: str,
    order_type: str,
    quantity: float | None,
    price: float | None,
    current_price: float,
    market_type: str,
    defensive_trim_ctx: DefensiveTrimContext | None = None,
    is_mock: bool = False,
    scalping_exit_ctx: ScalpingExitContext | None = None,
    loss_cut_ctx: LossCutContext | None = None,
    cash_funding_ctx: CashFundingContext | None = None,
    parking_sell_ctx: ParkingSellContext | None = None,
    allow_marketable_parking_buy: bool = False,
) -> dict[str, Any]:
    """Validate order and return a dry-run simulation dict.

    Delegates to _preview_buy / _preview_sell for clarity.
    """
    if side == "buy":
        return await _preview_buy(
            symbol=symbol,
            order_type=order_type,
            quantity=quantity,
            price=price,
            current_price=current_price,
            market_type=market_type,
            allow_marketable_parking_buy=allow_marketable_parking_buy,
            is_mock=is_mock,
        )
    return await _preview_sell(
        symbol=symbol,
        order_type=order_type,
        quantity=quantity,
        price=price,
        current_price=current_price,
        market_type=market_type,
        defensive_trim_ctx=defensive_trim_ctx,
        is_mock=is_mock,
        scalping_exit_ctx=scalping_exit_ctx,
        loss_cut_ctx=loss_cut_ctx,
        cash_funding_ctx=cash_funding_ctx,
        parking_sell_ctx=parking_sell_ctx,
    )


# ---------------------------------------------------------------------------
# Helpers extracted from _place_order_impl
# ---------------------------------------------------------------------------


def _resolve_buy_quantity(
    *,
    amount: float | None,
    quantity: float | None,
    order_type: str,
    market_type: str,
    price: float | None,
    current_price: float,
) -> tuple[float | None, float | None]:
    """Convert amount to quantity for buy orders.

    Returns (resolved_quantity, resolved_price).
    resolved_price may be updated for crypto market buys.
    """
    if amount is None:
        return quantity, price

    if order_type == "market" and market_type == "crypto":
        return quantity, amount

    if order_type == "limit" and price is not None:
        qty = amount / price
        if market_type != "crypto":
            qty = int(qty)
        return qty, price

    if current_price <= 0:
        raise ValueError("Failed to get current price for amount conversion")
    qty = amount / current_price
    if qty <= 0:
        raise ValueError(
            f"Calculated quantity {qty} is <= 0. "
            f"Check amount ({amount}) and current price ({current_price})"
        )
    if market_type != "crypto":
        qty = int(qty)
        if qty == 0:
            raise ValueError(
                f"Calculated quantity {qty} is 0. "
                f"Amount {amount} is insufficient for 1 unit at price {current_price}"
            )
    return qty, price


async def _validate_sell_side(
    *,
    symbol: str,
    normalized_symbol: str,
    market_type: str,
    quantity: float | None,
    order_type: str,
    price: float | None,
    current_price: float,
    order_error_fn: Any,
    defensive_trim_ctx: DefensiveTrimContext | None = None,
    is_mock: bool = False,
    dry_run: bool = False,
    scalping_exit_ctx: ScalpingExitContext | None = None,
    loss_cut_ctx: LossCutContext | None = None,
    cash_funding_ctx: CashFundingContext | None = None,
    parking_sell_ctx: ParkingSellContext | None = None,
) -> tuple[float, float, dict[str, Any] | None]:
    """Validate sell-side: check holdings, locked, price constraints.

    Returns (order_quantity, avg_price, error_dict_or_None).
    """
    holdings = await _get_holdings_for_order(
        normalized_symbol,
        market_type,
        is_mock=is_mock,
    )
    if not holdings:
        return (
            0.0,
            0.0,
            order_error_fn(_no_holdings_sell_message(symbol, market_type, is_mock)),
        )

    available_quantity = _to_float(holdings.get("quantity"), default=0.0)
    locked_quantity = _to_float(holdings.get("locked"), default=0.0)

    if is_mock and market_type in ("equity_kr", "equity_us"):
        exposure = await _get_kis_mock_shadow_exposure(
            normalized_symbol=normalized_symbol,
            market_type=market_type,
        )
        if exposure.get("confidence") != "db_shadow_pending":
            message = (
                "KIS mock DB shadow pending confidence unknown; cannot verify "
                "sellable quantity without risking duplicate sell allocation."
            )
            if not dry_run:
                return 0.0, 0.0, order_error_fn(message)
            logger.warning(
                "KIS mock sell preview proceeding without shadow exposure: %s", message
            )
        reserved_qty = _to_float(exposure.get("sell_reserved_quantity"), default=0.0)
        if reserved_qty > 0:
            available_quantity = max(0.0, available_quantity - reserved_qty)
            locked_quantity += reserved_qty

    if quantity is not None and quantity > available_quantity:
        protected_quantity = _to_float(holdings.get("protected_quantity"), default=0.0)
        protection_context = (
            f" protected={protected_quantity}." if protected_quantity > 0 else "."
        )
        return (
            0.0,
            0.0,
            order_error_fn(
                f"Requested sell quantity {quantity} exceeds orderable balance {available_quantity}. "
                f"locked={locked_quantity} (in open orders, not sellable){protection_context}"
            ),
        )

    order_quantity = available_quantity if quantity is None else quantity
    avg_price = _to_float(holdings.get("avg_price"), default=0.0)

    if order_type == "market":
        # ROB-518 — mirror the preview-side market loss guard on the execution
        # path (single behavior regardless of entry point).
        allow_loss_sell = is_mock and market_type in ("equity_kr", "equity_us")
        guard_error = evaluate_market_sell_loss_guard(
            current_price=current_price,
            avg_price=avg_price,
            allow_loss_sell=allow_loss_sell,
            cash_funding_ctx=cash_funding_ctx,
        )
        if guard_error is not None:
            return 0.0, 0.0, order_error_fn(guard_error)
        if allow_loss_sell and current_price < avg_price * 1.01:
            _log_mock_loss_sell_bypass(
                symbol=normalized_symbol,
                market_type=market_type,
                price=current_price,
                current_price=current_price,
                avg_price=avg_price,
                phase="execution",
            )

    if order_type == "limit" and price is not None:
        # defensive_trim is live-only (Trader-agent + approval); allow_loss_sell is
        # mock-only (is_mock=True, equity). Orthogonal by design. If they ever
        # coexist, allow_loss_sell wins (it early-returns first in the guard), so the
        # logging elif chain below also gates defensive_trim on `not allow_loss_sell`.
        allow_loss_sell = is_mock and market_type in ("equity_kr", "equity_us")
        guard_error = evaluate_sell_price_guards(
            price=price,
            current_price=current_price,
            avg_price=avg_price,
            defensive_trim_ctx=defensive_trim_ctx,
            scalping_exit_ctx=scalping_exit_ctx,
            allow_loss_sell=allow_loss_sell,
            loss_cut_ctx=loss_cut_ctx,
            cash_funding_ctx=cash_funding_ctx,
            parking_sell_ctx=parking_sell_ctx,
        )
        if guard_error is not None:
            return 0.0, 0.0, order_error_fn(guard_error)
        if scalping_exit_ctx is not None and price < avg_price * 1.01:
            _log_scalping_exit_bypass(
                symbol=normalized_symbol,
                market_type=market_type,
                price=price,
                current_price=current_price,
                avg_price=avg_price,
                scalping_exit_ctx=scalping_exit_ctx,
                phase="execution",
            )
        elif (
            not allow_loss_sell
            and price < avg_price * 1.01
            and defensive_trim_ctx is not None
        ):
            _log_defensive_trim_bypass(
                symbol=normalized_symbol,
                market_type=market_type,
                price=price,
                current_price=current_price,
                avg_price=avg_price,
                min_sell_price=avg_price * 1.01,
                defensive_trim_ctx=defensive_trim_ctx,
                phase="execution",
            )
        elif allow_loss_sell and (price < avg_price * 1.01 or price < current_price):
            _log_mock_loss_sell_bypass(
                symbol=normalized_symbol,
                market_type=market_type,
                price=price,
                current_price=current_price,
                avg_price=avg_price,
                phase="execution",
            )

    return order_quantity, avg_price, None


def _kis_mock_us_orderable_unsupported() -> bool:
    """KIS 모의투자가 해외(USD) orderable-cash 서비스를 제공하지 않는지 여부.

    폐기 근거(ROB-951): `inquire_overseas_margin`(OPSQ0002 "없는 서비스 코드",
    2026-05-27 live smoke)만이 mock US cash 경로였을 때 이 가드가 매수를 차단했다.
    2026-07-17 probe로 `VTTS3007R`이 mock 호스트에서 USD orderable cash를 반환함이
    확인되어 `inquire_mock_overseas_buyable_amount()`로 배선됐고, capability_matrix의
    `kis_mock.account_cash_read`가 True로 flip되면서 이 가드는 완화된 상태다.
    capability_matrix가 권위 소스이므로 여기 하드코딩된 판단은 없다 — 배선이
    되돌려지면 matrix flip만으로 가드가 다시 닫힌다.
    """
    from app.services.us_dual_paper.capability_matrix import get_capability_matrix

    return get_capability_matrix().get("kis_mock", {}).get("account_cash_read") is False


async def _check_balance_and_warn(
    *,
    market_type: str,
    normalized_symbol: str,
    side: str,
    order_amount: float,
    dry_run: bool,
    order_error_fn: Any,
    is_mock: bool = False,
) -> tuple[str | None, dict[str, Any] | None]:
    """Pre-check cash balance for buy orders.

    Returns (warning_message_or_None, error_dict_or_None).
    If error_dict is not None, the caller should return it immediately.
    """
    # ROB-417 — KIS 모의투자는 해외 orderable-cash 서비스가 없어(OPSQ0002) US mock
    # 매수의 주문가능현금을 검증할 수 없다. capability_matrix 기반으로 KIS 호출 전
    # 결정적으로 fail-closed 처리하고, 구조적 미지원을 mock_unsupported로 명시한다.
    if (
        is_mock
        and market_type == "equity_us"
        and side == "buy"
        and _kis_mock_us_orderable_unsupported()
    ):
        message = (
            "US mock buy unsupported: KIS 모의투자 provides no overseas "
            "orderable-cash service (OPSQ0002), so orderable cash cannot be "
            "verified. Use alpaca_paper for US paper buys; kis_mock supports KR."
        )
        if dry_run:
            return f"Preview warning: {message}", None
        err = order_error_fn(message)
        err["mock_unsupported"] = True
        err["capability"] = "kis_mock_us_orderable_cash_unsupported"
        return None, err

    try:
        balance = await _get_balance_for_order(market_type, is_mock=is_mock)
    except KISOverseasUsdCashUnavailable as balance_exc:
        message = (
            "KIS overseas USD cash unavailable: reported balance/orderable "
            "mismatch; refusing to submit without verified orderable cash."
        )
        error = order_error_fn(message)
        error["orderable_cash_unavailable"] = True
        error["unavailable_reason"] = balance_exc.reason
        return None, error
    except Exception as balance_exc:
        error_detail = str(balance_exc) or balance_exc.__class__.__name__
        logger.error(
            "balance_precheck 조회 실패: stage=balance_query, market_type=%s, symbol=%s, side=%s, error=%s",
            market_type,
            normalized_symbol,
            side,
            error_detail,
        )
        if is_mock and market_type in ("equity_kr", "equity_us"):
            message = (
                "KIS mock balance precheck unavailable for "
                f"{normalized_symbol}: {error_detail}"
            )
            if dry_run:
                return (
                    "Preview warning: "
                    f"{message}; dry_run=True so no order was submitted.",
                    None,
                )
            return (
                None,
                order_error_fn(
                    f"{message}; refusing to submit without verified orderable cash."
                ),
            )
        raise

    if is_mock and market_type in ("equity_kr", "equity_us"):
        exposure = await _get_kis_mock_shadow_exposure(market_type=market_type)
        if exposure.get("confidence") != "db_shadow_pending":
            message = (
                "KIS mock DB shadow pending confidence unknown; cannot verify "
                "orderable cash without risking duplicate buy allocation."
            )
            if not dry_run:
                return None, order_error_fn(message)
            return f"Preview warning: {message}", None
        reserved_amount = _to_float(exposure.get("buy_reserved_amount"), default=0.0)
        if reserved_amount > 0:
            balance = max(0.0, balance - reserved_amount)

    # §177차 (2026-09-07) — what this comparison does and does not net out.
    #
    # `balance` is the broker's own orderable figure. For a KIS live account
    # the broker has ALREADY deducted the reserve of every buy order it has
    # accepted on this account, so an accepted-but-unfilled sibling order is
    # netted out here exactly once; this precheck must NOT subtract pending
    # broker-side buys again or it would double-count them. (The KIS *mock*
    # branch above is the deliberate exception: its DB shadow reserve exists
    # because the mock broker does not net it for us.)
    #
    # 🔴 What the broker figure cannot see is a proposal that is still waiting
    # for a human tap — nothing has reached the broker, so nothing is reserved.
    # Approving those in sequence spends the same balance one card at a time,
    # and the balance only moves once each approval is accepted. That is the
    # 2026-09-07 shape: three KIS adds proposed (1,567,800 + 823,500 +
    # 202,500), the first two approved and reserved, the third rejected here
    # against a remaining 188,451. This precheck is correct in that moment and
    # deliberately unchanged; the gap it exposes is a VISIBILITY gap at
    # proposal-create time, which `sequential_approval_shortfall`
    # (app/services/order_proposals/buying_power.py) reports as an advisory.
    # Nothing about the comparison below moved.
    if balance >= order_amount:
        return None, None

    logger.warning(
        "balance_precheck 경고: stage=insufficient_balance_precheck, market_type=%s, symbol=%s, side=%s, balance=%s, order_amount=%s",
        market_type,
        normalized_symbol,
        side,
        balance,
        order_amount,
    )

    # ROB-625 Phase 3 — 진단 가시성: 어떤 KIS 필드가 주문을 막았는지(cash vs orderable)
    # 노출한다. equity_us 우선, graceful None. live 경로에서만 의미가 있으므로
    # is_mock 이면 생략한다.
    breakdown = None
    if not is_mock:
        breakdown = await _live_kis_balance_breakdown(market_type, balance)

    currency = {"crypto": "KRW", "equity_kr": "KRW", "equity_us": "USD"}.get(
        market_type, "USD"
    )

    messages = {
        "crypto": (
            f"Insufficient KRW balance: {balance:,.0f} KRW < {order_amount:,.0f} KRW. "
            "Please deposit KRW from your bank account to Upbit, then retry."
        ),
        "equity_kr": (
            f"Insufficient KRW balance: {balance:,.0f} KRW < {order_amount:,.0f} KRW. "
            "Please deposit funds to your KIS domestic account, then retry."
        ),
        "equity_us": (
            f"Insufficient USD balance: {balance:,.2f} USD < {order_amount:,.2f} USD. "
            "Please deposit USD to your KIS overseas account, then retry."
        ),
    }
    message = messages.get(market_type, messages["equity_us"])
    if breakdown is not None:
        message += _format_balance_breakdown_suffix(breakdown, currency)

    # ROB-625 Phase 2 — dry_run도 live와 동일하게 잔액부족을 차단한다("dry_run 통과 →
    # live 거부" 갭 제거). 차단 플래그 + 구조화된 detail을 첨부하고, 호출자
    # (order_execution)가 dry_run이면 프리뷰 본문을 함께 유지해 운영자가 입금액을
    # 산정할 수 있게 한다. (mock 미지원/조회불가 등 다른 dry_run 경고 경로는 위에서
    # 이미 (warning, None)으로 반환되어 이 분기에 도달하지 않는다.)
    error = order_error_fn(message)
    error["insufficient_balance"] = True
    detail: dict[str, Any] = {
        "balance": balance,
        "order_amount": order_amount,
        "currency": currency,
        "shortfall": max(0.0, order_amount - balance),
    }
    if breakdown is not None:
        detail["breakdown"] = breakdown
    error["insufficient_balance_detail"] = detail
    return None, error
