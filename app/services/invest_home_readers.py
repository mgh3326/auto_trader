"""ROB-123 — read-only adapters used by InvestHomeService.

각 reader 는 한 source 의 read-only 데이터만 가져온다.
broker mutation / order / watch / scheduler / worker 경로는 import / 호출 금지.
DB write / backfill 금지 — read-only 조회만 사용.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any, Protocol

import sentry_sdk
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_upbit_symbol
from app.models.manual_holdings import MarketType
from app.schemas.invest_home import (
    Account,
    CashAmounts,
    Holding,
    InvestHomeHiddenCounts,
    InvestHomeWarning,
    PriceStateLiteral,
)
from app.services.brokers.kis.account import (
    AccountClient,
    extract_domestic_cash_summary_from_integrated_margin,
)
from app.services.brokers.kis.base import BaseKISClient
from app.services.brokers.kis.base import settings as kis_base_settings
from app.services.brokers.kis.overseas_cash import (
    overseas_usd_cash_unavailable_reason,
)
from app.services.brokers.upbit.client import (
    fetch_multiple_current_prices,
    fetch_my_coins,
)
from app.services.exchange_rate_service import get_usd_krw_rate
from app.services.invest_home_service import (
    _SourceFetchResult,
    build_account_from_holdings,
)
from app.services.invest_quote_service import InvestQuoteService
from app.services.manual_holdings_service import ManualHoldingsService
from app.services.toss_portfolio_service import fetch_toss_portfolio_snapshot
from app.services.toss_sellable_cache import get_shared_sellable_cache
from app.services.upbit_symbol_universe_service import (
    get_active_upbit_markets,
    get_upbit_unknown_warning_markets,
    get_upbit_warning_markets,
)

logger = logging.getLogger(__name__)


def _usd_cash_pair(balance: Any, orderable: Any) -> tuple[float, float] | None:
    """Accept only two finite amounts observed together, including explicit zeroes."""
    if (
        balance is None
        or orderable is None
        or isinstance(balance, bool)
        or isinstance(orderable, bool)
    ):
        return None
    try:
        cash, power = float(balance), float(orderable)
    except (TypeError, ValueError, OverflowError):
        return None
    return (cash, power) if math.isfinite(cash) and math.isfinite(power) else None


def _safe_toss_cash_amount(value: object) -> float | None:
    """Convert a read-model cash value without letting corruption erase holdings."""

    if value is None:
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if math.isfinite(amount) else None


class HomeReader(Protocol):
    async def fetch(self, *, user_id: int) -> _SourceFetchResult: ...


class SafeKISClient(BaseKISClient):
    """Mutation-safe KIS client for read-only use."""

    def __init__(self) -> None:
        super().__init__()
        self.account = AccountClient(self)

    async def _ensure_token(self) -> None:
        # Avoid module-level settings.kis_access_token side effects if possible,
        # but BaseKISClient already handles it via redis_token_manager.
        return await super()._ensure_token()


def _has_domestic_cash_evidence(raw: dict[str, Any]) -> bool:
    # AccountClient normalizes missing or malformed fields to zero. Check the
    # original balance and orderable inputs before accepting those zeroes.
    orderable_fields = (
        "stck_cash100_max_ord_psbl_amt",
        "stck_itgr_cash100_ord_psbl_amt",
        "stck_cash_ord_psbl_amt",
        "ord_psbl_cash",
        "dnca_tot_amt",
    )
    amounts = [raw[key] for key in orderable_fields if key in raw]
    if not amounts:
        return False
    amounts.append(raw.get("stck_cash_objt_amt"))
    try:
        return all(
            not isinstance(value, bool) and math.isfinite(float(value))
            for value in amounts
        )
    except (TypeError, ValueError, OverflowError):
        return False


def _kis_kr_holdings(stocks_kr: list[dict[str, Any]]) -> list[Holding]:
    holdings: list[Holding] = []
    for s in stocks_kr:
        qty = float(s.get("hldg_qty", 0))
        raw_avg_price = s.get("pchs_avg_pric")
        avg_price = float(raw_avg_price) if raw_avg_price not in (None, "") else None
        raw_sellable = s.get("ord_psbl_qty")
        sellable_observed = raw_sellable is not None and str(raw_sellable).strip() != ""
        sellable_qty = float(raw_sellable) if sellable_observed else qty
        holdings.append(
            Holding(
                holdingId=f"kis:kr:{s.get('pdno')}",
                accountId="kis_account",
                source="kis",
                accountKind="live",
                symbol=str(s.get("pdno")),
                market="KR",
                assetType="equity",
                assetCategory="kr_stock",
                displayName=str(s.get("prdt_name")),
                quantity=qty,
                averageCost=avg_price,
                costBasis=float(s.get("pchs_amt", 0)) or (qty * (avg_price or 0.0)),
                currency="KRW",
                valueNative=float(s.get("evlu_amt", 0)),
                valueKrw=float(s.get("evlu_amt", 0)),
                pnlKrw=float(s.get("evlu_pfls_amt", 0)),
                pnlRate=float(s.get("evlu_pfls_rt", 0)) / 100.0,
                sourceOfTruth=True,
                isTradeable=True,
                manualOnly=False,
                sellableQuantity=sellable_qty,
                sellableObserved=sellable_observed,
                brokerSellableQuantity=(sellable_qty if sellable_observed else None),
                pendingSellQuantity=max(qty - sellable_qty, 0.0),
                referenceQuantity=0.0,
            )
        )
    return holdings


def _kis_us_holdings(
    stocks_us: list[dict[str, Any]], usd_krw_rate: float | None
) -> list[Holding]:
    holdings: list[Holding] = []
    for s in stocks_us:
        qty = float(s.get("ovrs_cblc_qty", 0))
        raw_avg_price = s.get("pchs_avg_pric")
        avg_price = float(raw_avg_price) if raw_avg_price not in (None, "") else None
        raw_sellable = s.get("ord_psbl_qty")
        if raw_sellable is None or str(raw_sellable).strip() == "":
            raw_sellable = s.get("ovrs_ord_psbl_qty")
        sellable_observed = raw_sellable is not None and str(raw_sellable).strip() != ""
        sellable_qty = float(raw_sellable) if sellable_observed else qty
        value_native = float(s.get("ovrs_stck_evlu_amt", 0))
        pnl_native = float(s.get("frcr_evlu_pfls_amt", 0))
        value_krw = value_native * usd_krw_rate if usd_krw_rate is not None else None
        pnl_krw = pnl_native * usd_krw_rate if usd_krw_rate is not None else None
        holdings.append(
            Holding(
                holdingId=f"kis:us:{s.get('ovrs_pdno')}",
                accountId="kis_account",
                source="kis",
                accountKind="live",
                symbol=str(s.get("ovrs_pdno")),
                market="US",
                assetType="equity",
                assetCategory="us_stock",
                displayName=str(s.get("ovrs_item_name")),
                quantity=qty,
                averageCost=avg_price,
                costBasis=float(s.get("frcr_pchs_amt1", 0))
                or (qty * (avg_price or 0.0)),
                currency="USD",
                valueNative=value_native,
                valueKrw=value_krw,
                pnlKrw=pnl_krw,
                pnlNative=pnl_native,
                pnlRate=float(s.get("evlu_pfls_rt", 0)) / 100.0,
                sourceOfTruth=True,
                isTradeable=True,
                manualOnly=False,
                sellableQuantity=sellable_qty,
                sellableObserved=sellable_observed,
                brokerSellableQuantity=(sellable_qty if sellable_observed else None),
                pendingSellQuantity=max(qty - sellable_qty, 0.0),
                referenceQuantity=0.0,
            )
        )

    return holdings


class KISHomeReader:
    """KIS 실계좌 read-only reader."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._client = SafeKISClient()

    async def _read_stocks(self, *, is_overseas: bool) -> list[dict[str, Any]]:
        inventory = await self._client.account.fetch_my_stocks_with_completion(
            is_overseas=is_overseas, exchange_code="NASD"
        )
        if inventory.get("complete") is not True or not isinstance(
            inventory.get("rows"), list
        ):
            raise ValueError("KIS inventory read is incomplete")
        return inventory["rows"]

    async def fetch(self, *, user_id: int) -> _SourceFetchResult:
        try:
            failed_markets: set[str] = set()
            warnings: list[InvestHomeWarning] = []

            def stock_failure(market: str, exc: Exception) -> None:
                logger.warning("KIS %s holdings failed: %s", market, exc, exc_info=True)
                failed_markets.add(market)
                warnings.insert(
                    0,
                    InvestHomeWarning(
                        source="kis",
                        message=f"KIS {market} 보유 조회에 실패했습니다.",
                        holdings_kind="holdings",
                    ),
                )

            def build_result(accounts: list[Account]) -> _SourceFetchResult:
                return _SourceFetchResult(
                    accounts=accounts,
                    holdings=holdings,
                    warning=warnings[0] if warnings else None,
                    extra_warnings=warnings[1:],
                    failed_markets=frozenset(failed_markets),
                )

            holdings: list[Holding] = []
            stocks_us: list[dict[str, Any]] = []
            try:
                with sentry_sdk.start_span(
                    op="invest.home.kis.phase",
                    name="invest.home.kis.domestic_balance",
                ) as span:
                    stocks_kr = await self._read_stocks(is_overseas=False)
                    span.set_data("holding_count", len(stocks_kr))
                holdings.extend(_kis_kr_holdings(stocks_kr))
            except Exception as exc:
                stock_failure("KR", exc)

            try:
                with sentry_sdk.start_span(
                    op="invest.home.kis.phase",
                    name="invest.home.kis.integrated_margin",
                ) as span:
                    margin = await self._client.account.inquire_integrated_margin()
                    span.set_data("field_count", len(margin))

                raw = margin.get("raw", margin)
                if not isinstance(raw, dict) or not raw:
                    raise ValueError("KIS integrated margin response is empty")
                if _has_domestic_cash_evidence(raw):
                    domestic_cash = (
                        extract_domestic_cash_summary_from_integrated_margin(margin)
                    )
                else:
                    domestic_cash = {"balance": None, "orderable": None}
                    warnings.append(
                        InvestHomeWarning(
                            source="kis",
                            message="KIS 원화 예수금과 주문가능 금액을 확인할 수 없습니다.",
                            holdings_kind="auxiliary",
                        )
                    )
                usd_balance = margin.get("usd_balance")
                usd_buying_power = margin.get("usd_ord_psbl_amt")
            except Exception as exc:
                logger.warning("KIS margin failed: %s", exc, exc_info=True)
                domestic_cash = {"balance": None, "orderable": None}
                usd_balance = usd_buying_power = None
                warnings.append(
                    InvestHomeWarning(
                        source="kis",
                        message="KIS 통합증거금 조회에 실패했습니다.",
                        holdings_kind="auxiliary",
                    )
                )

            try:
                with sentry_sdk.start_span(
                    op="invest.home.kis.phase",
                    name="invest.home.kis.overseas_balance",
                ) as span:
                    stocks_us = await self._read_stocks(is_overseas=True)
                    span.set_data("holding_count", len(stocks_us))
                    span.set_tag("exchange_code", "NASD")
            except Exception as exc:
                stock_failure("US", exc)

            if len(failed_markets) == 2:
                return build_result([])

            usd_krw_rate: float | None = None
            try:
                with sentry_sdk.start_span(
                    op="invest.home.kis.phase",
                    name="invest.home.kis.fx",
                ) as span:
                    usd_krw_rate = await get_usd_krw_rate()
                    span.set_tag("success", True)
            except Exception as exc:
                logger.warning("USD/KRW FX fetch failed: %s", exc, exc_info=True)
                warnings.append(
                    InvestHomeWarning(
                        source="kis",
                        message="USD 보유 평가금액 환산을 위한 환율 조회에 실패했습니다.",
                        holdings_kind="auxiliary",
                    )
                )

            if "US" not in failed_markets:
                try:
                    holdings.extend(_kis_us_holdings(stocks_us, usd_krw_rate))
                except Exception as exc:
                    stock_failure("US", exc)
                    if "KR" in failed_markets:
                        return build_result([])

            investment_value_krw = sum(
                h.valueKrw for h in holdings if h.valueKrw is not None
            )
            account_cost_basis_krw = sum(
                h.costBasis
                for h in holdings
                if h.currency == "KRW" and h.costBasis is not None
            )
            if usd_krw_rate is not None:
                account_cost_basis_krw += sum(
                    h.costBasis * usd_krw_rate
                    for h in holdings
                    if h.currency == "USD" and h.costBasis is not None
                )

            account_pnl_krw = investment_value_krw - account_cost_basis_krw
            account_pnl_rate = (
                account_pnl_krw / account_cost_basis_krw
                if account_cost_basis_krw > 0
                else None
            )

            # Fallback for USD cash/orderable even when there are no US holdings.
            # USD cash can exist without a current overseas-stock position, so this
            # must not be gated by ``stocks_us``.
            usd_pair = _usd_cash_pair(usd_balance, usd_buying_power)
            if "US" not in failed_markets and (usd_pair is None or 0 in usd_pair):
                # Integrated margin normalizes missing fields to zero. Only a
                # complete pair from the same fallback row can establish zero.
                usd_pair = None
                try:
                    with sentry_sdk.start_span(
                        op="invest.home.kis.phase",
                        name="invest.home.kis.overseas_margin_fallback",
                    ) as span:
                        overseas_margin = (
                            await self._client.account.inquire_overseas_margin(
                                include_field_presence=True
                            )
                        )
                        span.set_data("row_count", len(overseas_margin))
                    us_margin = next(
                        (
                            m
                            for m in overseas_margin
                            if m.get("crcy_cd") == "USD"
                            and m.get("natn_name") in ["미국", "US", "USA"]
                        ),
                        None,
                    )
                    if us_margin:
                        # ROB-374 (B2): the orderable is the *general* order-possible
                        # amount, the same field ``get_available_capital`` /
                        # ``portfolio_cash`` / ``account.service`` read. The field-1
                        # value (``frcr_ord_psbl_amt1``) can be 0 even when the account
                        # has buying power, producing a false ``buying_power_usd=0``.
                        usd_pair = _usd_cash_pair(
                            us_margin.get("frcr_dncl_amt1"),
                            us_margin.get("frcr_gnrl_ord_psbl_amt"),
                        )
                except Exception as exc:
                    logger.warning("KIS overseas margin fallback failed: %s", exc)

            if "US" in failed_markets:
                usd_balance = usd_buying_power = None
            elif usd_pair is None:
                usd_balance = usd_buying_power = None
                warnings.append(
                    InvestHomeWarning(
                        source="kis",
                        message="USD 예수금/주문가능 금액을 확인할 수 없습니다.",
                        holdings_kind="auxiliary",
                    )
                )
            else:
                usd_balance, usd_buying_power = usd_pair
                unavailable_reason = overseas_usd_cash_unavailable_reason(
                    balance=usd_balance,
                    orderable=usd_buying_power,
                )
                if unavailable_reason is not None:
                    # Do not select unsafe TTTC2101R cash/orderable fields as cash.
                    # The warning propagates through the portfolio snapshot into
                    # get_operating_briefing.staleness.holdings.errors.
                    usd_balance = None
                    usd_buying_power = None
                    message = (
                        "USD 예수금/주문가능 금액을 안전하게 확인할 수 없습니다("
                        f"{unavailable_reason}): KIS cash/orderable 값이 모순되었거나 "
                        "유효하지 않아 주문가능 현금을 사용할 수 없습니다."
                    )
                    warnings.append(
                        InvestHomeWarning(
                            source="kis", message=message, holdings_kind="auxiliary"
                        )
                    )

            if "KR" in failed_markets:
                domestic_cash = {"balance": None, "orderable": None}

            account = Account(
                accountId="kis_account",
                displayName="KIS 실계좌",
                source="kis",
                accountKind="live",
                includedInHome=True,
                valueKrw=investment_value_krw,
                costBasisKrw=account_cost_basis_krw,
                pnlKrw=account_pnl_krw,
                pnlRate=account_pnl_rate,
                cashBalances=CashAmounts(
                    krw=domestic_cash["balance"],
                    usd=usd_balance if usd_balance is not None else None,
                ),
                buyingPower=CashAmounts(
                    krw=domestic_cash["orderable"],
                    usd=usd_buying_power if usd_buying_power is not None else None,
                ),
            )
            return build_result([account])

        except Exception as exc:
            logger.warning("KIS fetch failed: %s", exc, exc_info=True)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="kis", message=str(exc), holdings_kind="holdings"
                ),
            )


class UpbitHomeReader:
    """Upbit read-only reader."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def _fetch_current_prices(self, market_codes: list[str]) -> dict[str, float]:
        """Fetch Upbit prices without letting one delisted code blank the whole batch."""

        try:
            prices = await fetch_multiple_current_prices(market_codes)
        except Exception:
            prices = {}

        missing_codes = [code for code in market_codes if code not in prices]
        if not missing_codes:
            return prices

        for code in missing_codes:
            try:
                single = await fetch_multiple_current_prices([code])
            except Exception:
                continue
            if code in single:
                prices[code] = single[code]
        return prices

    async def fetch(self, *, user_id: int) -> _SourceFetchResult:
        try:
            coins = await fetch_my_coins()
            krw_row = next((c for c in coins if c.get("currency") == "KRW"), None)

            crypto_rows = [
                c
                for c in coins
                if str(c.get("currency")) != "KRW"
                and (float(c.get("balance", 0) or 0) + float(c.get("locked", 0) or 0))
                > 0
            ]

            # Inactive filter
            active_markets = await get_active_upbit_markets(
                self._db, quote_currency="KRW"
            )
            # hk 6026: ``get_upbit_warning_markets`` is the 유의(warning) state;
            # 주의(caution) markets stay visible with their types and are not
            # hidden here. ``get_upbit_unknown_warning_markets`` adds unknown
            # and stale observations, which are not tradable either.
            warning_markets = await get_upbit_warning_markets(
                self._db, quote_currency="KRW"
            )
            # hk 5945: provenance-unknown warnings are not tradable either —
            # a missing source statement is not a "no warning" statement.
            unknown_warning_markets = await get_upbit_unknown_warning_markets(
                self._db, quote_currency="KRW"
            )

            tradable_rows = []
            inactive_rows = []
            for c in crypto_rows:
                market_code = f"KRW-{c.get('currency')}"
                if (
                    market_code in active_markets
                    and market_code not in warning_markets
                    and market_code not in unknown_warning_markets
                ):
                    tradable_rows.append(c)
                else:
                    inactive_rows.append(c)

            market_codes = [f"KRW-{c.get('currency')}" for c in tradable_rows]
            price_warning: InvestHomeWarning | None = None
            current_prices: dict[str, float] = {}
            if market_codes:
                try:
                    current_prices = await self._fetch_current_prices(market_codes)
                except Exception as exc:
                    logger.warning("Upbit price fetch failed: %s", exc, exc_info=True)
                    price_warning = InvestHomeWarning(
                        source="upbit",
                        message="코인 평가금액 산출을 위한 현재가 조회에 실패했습니다.",
                        holdings_kind="auxiliary",
                    )
                missing_price_codes = sorted(set(market_codes) - set(current_prices))
                if missing_price_codes and price_warning is None:
                    logger.warning(
                        "Upbit missing current prices for %s",
                        ",".join(missing_price_codes),
                    )
                    price_warning = InvestHomeWarning(
                        source="upbit",
                        message="일부 코인은 현재가가 없어 평가금액에서 제외했습니다.",
                        holdings_kind="auxiliary",
                    )

            holdings = []
            hidden_holdings = []
            hidden_counts = InvestHomeHiddenCounts()
            hidden_counts.upbitInactive = len(inactive_rows)

            # Process inactive
            for c in inactive_rows:
                currency = str(c.get("currency"))
                qty = float(c.get("balance", 0)) + float(c.get("locked", 0))
                hidden_holdings.append(
                    Holding(
                        holdingId=f"upbit:hidden:{currency}",
                        accountId="upbit_account",
                        source="upbit",
                        accountKind="live",
                        symbol=currency,
                        market="CRYPTO",
                        assetType="crypto",
                        assetCategory="crypto",
                        displayName=currency,
                        quantity=qty,
                        currency="KRW",
                        priceState="missing",
                        sellableQuantity=float(c.get("balance", 0)),
                        sellableObserved=True,
                        brokerSellableQuantity=float(c.get("balance", 0)),
                        pendingSellQuantity=float(c.get("locked", 0)),
                    )
                )

            # Process tradable
            for c in tradable_rows:
                currency = str(c.get("currency"))
                market_code = f"KRW-{currency}"
                qty = float(c.get("balance", 0)) + float(c.get("locked", 0))
                avg_price = float(c.get("avg_buy_price", 0))
                current_price = current_prices.get(market_code)
                value_krw = qty * current_price if current_price is not None else None
                cost_basis = qty * avg_price if avg_price > 0 else None
                pnl_krw = (
                    value_krw - cost_basis
                    if value_krw is not None and cost_basis is not None
                    else None
                )
                pnl_rate = (
                    pnl_krw / cost_basis
                    if pnl_krw is not None and cost_basis is not None and cost_basis > 0
                    else None
                )

                h = Holding(
                    holdingId=f"upbit:{currency}",
                    accountId="upbit_account",
                    source="upbit",
                    accountKind="live",
                    symbol=currency,
                    market="CRYPTO",
                    assetType="crypto",
                    assetCategory="crypto",
                    displayName=currency,
                    quantity=qty,
                    averageCost=avg_price if avg_price > 0 else None,
                    costBasis=cost_basis,
                    currency="KRW",
                    valueNative=value_krw,
                    valueKrw=value_krw,
                    pnlKrw=pnl_krw,
                    pnlRate=pnl_rate,
                    priceState="live" if current_price is not None else "missing",
                    sellableQuantity=float(c.get("balance", 0)),
                    sellableObserved=True,
                    brokerSellableQuantity=float(c.get("balance", 0)),
                    pendingSellQuantity=float(c.get("locked", 0)),
                )

                if value_krw is not None and value_krw < 5000:
                    hidden_holdings.append(h)
                    hidden_counts.upbitDust += 1
                else:
                    holdings.append(h)

            priced_holdings = [h for h in holdings if h.valueKrw is not None]
            coin_value_krw = sum(
                h.valueKrw for h in priced_holdings if h.valueKrw is not None
            )
            priced_cost_vals = [h.costBasis for h in priced_holdings]
            coin_cost_basis_krw = (
                sum(v for v in priced_cost_vals if v is not None)
                if priced_cost_vals and all(v is not None for v in priced_cost_vals)
                else None
            )
            account_pnl_krw = (
                coin_value_krw - coin_cost_basis_krw
                if coin_cost_basis_krw is not None
                else None
            )
            account_pnl_rate = (
                account_pnl_krw / coin_cost_basis_krw
                if account_pnl_krw is not None and coin_cost_basis_krw > 0
                else None
            )
            account = Account(
                accountId="upbit_account",
                displayName="Upbit",
                source="upbit",
                accountKind="live",
                includedInHome=True,
                valueKrw=coin_value_krw,
                costBasisKrw=coin_cost_basis_krw,
                pnlKrw=account_pnl_krw,
                pnlRate=account_pnl_rate,
                cashBalances=CashAmounts(
                    krw=float(krw_row.get("balance", 0)) if krw_row else None
                ),
                buyingPower=CashAmounts(
                    krw=float(krw_row.get("balance", 0)) if krw_row else None
                ),
            )
            return _SourceFetchResult(
                accounts=[account],
                holdings=holdings,
                warning=price_warning,
                hidden_holdings=hidden_holdings,
                hidden_counts=hidden_counts,
            )
        except Exception as exc:
            logger.warning("Upbit fetch failed: %s", exc, exc_info=True)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="upbit", message=str(exc), holdings_kind="holdings"
                ),
            )


def _toss_sellable_quantity(position: Any, mutations_enabled: bool) -> float | None:
    """Return raw Toss sellable evidence for the display projection.

    Protection is applied by InvestHomeService after the broker reader emits
    its raw position. Mutation enablement controls order capability, not
    visibility of a broker-provided read value.
    """

    del mutations_enabled
    if position.sellable_quantity is None:
        return None
    return float(position.sellable_quantity)


def _toss_pending_sell_quantity(position: Any, mutations_enabled: bool) -> float:
    del position, mutations_enabled
    return 0.0


class TossApiHomeReader:
    """Toss Open API live portfolio reader."""

    async def fetch(self, *, user_id: int) -> _SourceFetchResult:
        del user_id
        try:
            # Keep tradeability gated on the live-mutation flag. #728 obtains
            # raw sellable evidence for the tactical display through the
            # existing shared cache; only cache misses fan out to Toss.
            from app.core.config import settings as _settings

            mutations_enabled = bool(
                getattr(_settings, "toss_live_order_mutations_enabled", False)
            )
            with sentry_sdk.start_span(
                op="invest.home.toss_api.phase",
                name="invest.home.toss_api.snapshot",
            ) as span:
                snapshot = await fetch_toss_portfolio_snapshot(
                    need_sellable=True,
                    sellable_cache=get_shared_sellable_cache(),
                )
                span.set_data("position_count", len(snapshot.positions))
                span.set_data("error_count", len(snapshot.errors))
            holdings: list[Holding] = []
            value_krw_total = 0.0
            cost_basis_krw_total: float | None = 0.0
            pnl_krw_total: float | None = 0.0
            warning_messages: list[str] = []
            cash_krw = _safe_toss_cash_amount(snapshot.cash_krw)
            cash_usd = _safe_toss_cash_amount(snapshot.cash_usd)
            if (snapshot.cash_krw is not None and cash_krw is None) or (
                snapshot.cash_usd is not None and cash_usd is None
            ):
                warning_messages.append("invalid_cash_snapshot_payload")

            usd_krw_rate: float | None = None
            if any(
                position.instrument_type == "equity_us"
                for position in snapshot.positions
            ):
                try:
                    with sentry_sdk.start_span(
                        op="invest.home.toss_api.phase",
                        name="invest.home.toss_api.fx",
                    ) as span:
                        usd_krw_rate = await get_usd_krw_rate()
                        span.set_tag("success", True)
                except Exception as exc:
                    logger.warning(
                        "USD/KRW FX fetch failed for Toss API reader: %s",
                        exc,
                        exc_info=True,
                    )
                    warning_messages.append(
                        "USD 보유 평가금액 환산을 위한 환율 조회에 실패했습니다."
                    )

            for position in snapshot.positions:
                currency = "KRW" if position.instrument_type == "equity_kr" else "USD"
                market = "KR" if position.instrument_type == "equity_kr" else "US"
                value_native = (
                    float(position.evaluation_amount)
                    if position.evaluation_amount is not None
                    else None
                )
                value_krw: float | None = None
                pnl_krw: float | None = None
                if currency == "KRW":
                    value_krw = value_native
                    pnl_krw = (
                        float(position.profit_loss)
                        if position.profit_loss is not None
                        else None
                    )
                elif usd_krw_rate is not None:
                    value_krw = (
                        value_native * usd_krw_rate
                        if value_native is not None
                        else None
                    )
                    pnl_krw = (
                        float(position.profit_loss) * usd_krw_rate
                        if position.profit_loss is not None
                        else None
                    )
                cost_basis = float(position.quantity * position.avg_buy_price)
                cost_basis_krw: float | None = None
                if currency == "KRW":
                    cost_basis_krw = cost_basis
                elif usd_krw_rate is not None:
                    cost_basis_krw = cost_basis * usd_krw_rate
                if value_krw is not None:
                    value_krw_total += value_krw
                if cost_basis_krw_total is not None and cost_basis_krw is not None:
                    cost_basis_krw_total += cost_basis_krw
                elif cost_basis_krw is None:
                    cost_basis_krw_total = None
                if pnl_krw_total is not None and pnl_krw is not None:
                    pnl_krw_total += pnl_krw
                elif pnl_krw is None:
                    pnl_krw_total = None

                holdings.append(
                    Holding(
                        holdingId=f"toss_api:{position.symbol}",
                        accountId="toss_api_account",
                        source="toss_api",
                        accountKind="live",
                        symbol=position.symbol,
                        market=market,
                        assetType="equity",
                        assetCategory="kr_stock" if market == "KR" else "us_stock",
                        displayName=position.name,
                        quantity=float(position.quantity),
                        averageCost=float(position.avg_buy_price),
                        costBasis=cost_basis,
                        currency=currency,
                        valueNative=value_native,
                        valueKrw=value_krw,
                        pnlKrw=pnl_krw,
                        pnlRate=float(position.profit_rate)
                        if position.profit_rate is not None
                        else None,
                        priceState="live",
                        sourceOfTruth=True,
                        isTradeable=mutations_enabled,
                        manualOnly=False,
                        sellableQuantity=_toss_sellable_quantity(
                            position, mutations_enabled
                        ),
                        sellableObserved=position.sellable_quantity is not None,
                        brokerSellableQuantity=_toss_sellable_quantity(
                            position, mutations_enabled
                        ),
                        pendingSellQuantity=_toss_pending_sell_quantity(
                            position, mutations_enabled
                        ),
                        referenceQuantity=float(position.quantity),
                    )
                )

            pnl_rate: float | None = None
            if (
                cost_basis_krw_total
                and cost_basis_krw_total > 0
                and pnl_krw_total is not None
            ):
                pnl_rate = pnl_krw_total / cost_basis_krw_total

            account = Account(
                accountId="toss_api_account",
                displayName="Toss",
                source="toss_api",
                accountKind="live",
                includedInHome=True,
                valueKrw=value_krw_total,
                costBasisKrw=cost_basis_krw_total,
                pnlKrw=pnl_krw_total,
                pnlRate=pnl_rate,
                cashBalances=CashAmounts(
                    krw=cash_krw,
                    usd=cash_usd,
                ),
                buyingPower=CashAmounts(
                    # ROB-707: Toss GET /api/v1/buying-power exposes only
                    # cashBuyingPower (orderable cash). fetch_toss_cash_snapshot
                    # (ROB-696) already fetched it onto snapshot.cash_{krw,usd};
                    # surface it here. Fail-open: None per currency when the
                    # fetch failed (the error is already in snapshot.errors ->
                    # warning). cashBalances is left unchanged above.
                    krw=cash_krw,
                    usd=cash_usd,
                ),
            )
            warning = None
            if snapshot.errors:
                warning_messages.extend(
                    str(item.get("error")) for item in snapshot.errors
                )
            if warning_messages:
                warning = InvestHomeWarning(
                    source="toss_api",
                    message="; ".join(warning_messages),
                    holdings_kind="auxiliary",
                )
            return _SourceFetchResult(
                accounts=[account],
                holdings=holdings,
                warning=warning,
            )
        except Exception as exc:
            logger.warning("Toss API fetch failed: %s", exc, exc_info=True)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="toss_api", message=str(exc), holdings_kind="holdings"
                ),
            )


def _manual_quote_symbol(market_type: MarketType, ticker: str | None) -> str:
    """Quote-layer key for one manual holding.

    Crypto goes through the shared ``to_upbit_symbol`` helper (``BTC`` ->
    ``KRW-BTC``) because that is how the legacy quote contract keys crypto.
    KR/US keep the stored ticker; their DB spelling is already the repository
    convention and is normalized by ``app.core.symbol`` helpers at the broker
    seams, never by string surgery here.
    """

    raw = ticker or ""
    if market_type == MarketType.CRYPTO:
        return to_upbit_symbol(raw)
    return raw


class ManualHomeReader:
    """manual_holdings (Toss 등) read-only reader."""

    def __init__(
        self, db: AsyncSession, quote_service: InvestQuoteService | None = None
    ) -> None:
        self._db = db
        self._service = ManualHoldingsService(db)
        self._quote_service = quote_service

    @staticmethod
    def _source_for_broker(broker_type: str) -> str:
        # ROB-1310 R9 (B4): ``broker_accounts.broker_type`` is a free-form
        # column. An unrecognized value must never be silently attributed to
        # Toss -- ``manual_unknown`` is the explicit, truthful fallback so
        # provenance never lies about which broker a holding came from.
        return {
            "toss": "toss_manual",
            "samsung": "pension_manual",
            "isa": "isa_manual",
            "kis": "kis_manual",
            "upbit": "upbit_manual",
        }.get(broker_type, "manual_unknown")

    async def fetch_held_pairs(self, *, user_id: int) -> list[tuple[str, str]]:
        """Read manual held keys without quote/FX enrichment for calendar."""

        from app.services.portfolio_snapshot import (
            HELD_KEY_MARKETS,
            held_key_symbol,
        )

        raw_holdings = await self._service.get_holdings_by_user(user_id)
        pairs: set[tuple[str, str]] = set()
        for holding in raw_holdings:
            if float(holding.quantity or 0) <= 0:
                continue
            market = str(holding.market_type).lower()
            if market not in HELD_KEY_MARKETS:
                continue
            # ROB-1310: one market-aware seam for every held-key projection.
            symbol = held_key_symbol(market, holding.ticker or "")
            if symbol:
                pairs.add((market, symbol))
        return sorted(pairs)

    async def fetch(self, *, user_id: int) -> _SourceFetchResult:
        try:
            with sentry_sdk.start_span(
                op="invest.home.manual.phase",
                name="invest.home.manual.load_holdings",
            ) as span:
                raw_holdings = await self._service.get_holdings_by_user(user_id)
                span.set_data("raw_holding_count", len(raw_holdings))

            manual_holdings = list(raw_holdings)

            # ROB-1310 R8: a manual CRYPTO holding may be stored as the bare
            # base coin (``BTC``), but the legacy quote contract keys crypto as
            # ``KRW-BTC`` and ``PriceFallbackResolver.resolve`` seeds
            # ``dict.fromkeys(symbols, None)`` -- it only ever returns keys the
            # caller requested. Requesting the raw coin therefore makes the
            # ``KRW-BTC`` read below structurally unable to hit. Normalize
            # through the shared ``to_upbit_symbol`` helper *before* the
            # request (never by string surgery); KR/US keys are unchanged.
            kr_tickers = [
                _manual_quote_symbol(h.market_type, h.ticker)
                for h in manual_holdings
                if h.market_type in {MarketType.KR, MarketType.CRYPTO}
            ]
            us_tickers = [
                h.ticker for h in manual_holdings if h.market_type == MarketType.US
            ]

            kr_prices: dict[str, float | None] = {}
            us_prices: dict[str, float | None] = {}
            usd_krw_rate: float | None = None

            if self._quote_service:
                quote_service = self._quote_service

                async def _fetch_kr_prices() -> dict[str, float | None]:
                    try:
                        with sentry_sdk.start_span(
                            op="invest.home.manual.phase",
                            name="invest.home.manual.fetch_kr_prices",
                        ) as span:
                            span.set_data("ticker_count", len(kr_tickers))
                            prices = await quote_service.fetch_kr_prices(kr_tickers)
                            span.set_data("price_count", len(prices))
                            return prices
                    except Exception:
                        # ROB-1310 R9 (B1): a KR/CRYPTO quote-provider failure
                        # must not fall through to the reader's outer
                        # catch-all -- that would discard every manual
                        # holding/account and misattribute the failure to a
                        # hardcoded source. Every KR/CRYPTO holding simply
                        # reports missing below and the per-source warning
                        # loop attributes it correctly; the concurrent US
                        # fetch is unaffected. No exception text/trace logged.
                        logger.warning("Manual KR/CRYPTO quote fetch failed (isolated)")
                        return {}

                async def _fetch_us_prices() -> dict[str, float | None]:
                    try:
                        with sentry_sdk.start_span(
                            op="invest.home.manual.phase",
                            name="invest.home.manual.fetch_us_prices",
                        ) as span:
                            span.set_data("ticker_count", len(us_tickers))
                            prices = await quote_service.fetch_us_prices(us_tickers)
                            span.set_data("price_count", len(prices))
                            return prices
                    except Exception:
                        # ROB-1310 R9 (B1): same isolation as the KR fetch --
                        # a US provider failure must not discard KR/CRYPTO
                        # valuations that already succeeded.
                        logger.warning("Manual US quote fetch failed (isolated)")
                        return {}

                # ROB-702: KR and US price fetches are independent — run them
                # concurrently so the manual reader's wall time is max(kr, us),
                # not kr + us (~7s -> ~3.5s). ROB-1310 R9 (B1): each fetch now
                # catches its own failure and returns {} instead of letting
                # gather propagate -- a failure in one market must not discard
                # the other market's already-successful prices.
                kr_prices, us_prices = await asyncio.gather(
                    _fetch_kr_prices(), _fetch_us_prices()
                )

                if us_tickers:
                    try:
                        with sentry_sdk.start_span(
                            op="invest.home.manual.phase",
                            name="invest.home.manual.fx",
                        ) as span:
                            usd_krw_rate = await get_usd_krw_rate()
                            span.set_tag("success", True)
                    except Exception:
                        logger.warning("FX fetch failed for ManualHomeReader")

            holdings = []
            # ROB-1310 R8: W2 widened manual holdings past Toss, so a failed
            # valuation must name the manual source it actually happened to.
            unpriced_sources: set[str] = set()
            holding_sources: set[str] = set()

            for h in manual_holdings:
                qty = float(h.quantity)
                avg_price = float(h.avg_price) if h.avg_price else None
                cost_basis = (qty * avg_price) if avg_price else None
                market = {
                    MarketType.KR: "KR",
                    MarketType.US: "US",
                    MarketType.CRYPTO: "CRYPTO",
                }.get(h.market_type)
                if market is None:
                    continue
                currency = "USD" if market == "US" else "KRW"
                quote_symbol = _manual_quote_symbol(h.market_type, h.ticker)

                price = (
                    kr_prices.get(quote_symbol)
                    if market in {"KR", "CRYPTO"}
                    else us_prices.get(h.ticker)
                )
                if price is None and market == "CRYPTO":
                    # Compatibility only: read a raw-coin key back if some
                    # other producer still returns one. Never the request key.
                    price = kr_prices.get(h.ticker)
                price_state: PriceStateLiteral = (
                    "live" if price is not None else "missing"
                )

                value_native = qty * price if price is not None else None
                value_krw: float | None = None
                if value_native is not None:
                    if currency == "KRW":
                        value_krw = value_native
                    elif usd_krw_rate:
                        value_krw = value_native * usd_krw_rate

                holding_source = self._source_for_broker(
                    str(getattr(h.broker_account, "broker_type", "toss")).lower()
                )
                holding_sources.add(holding_source)
                if price is None and (kr_tickers or us_tickers):
                    unpriced_sources.add(holding_source)

                pnl_krw: float | None = None
                pnl_rate: float | None = None
                if value_krw is not None and cost_basis is not None:
                    # For US, cost_basis is in USD. We need cost_basis_krw for pnl_krw.
                    if currency == "KRW":
                        pnl_krw = value_krw - cost_basis
                        if cost_basis > 0:
                            pnl_rate = pnl_krw / cost_basis
                    elif usd_krw_rate:
                        cost_basis_krw = cost_basis * usd_krw_rate
                        pnl_krw = value_krw - cost_basis_krw
                        if cost_basis_krw > 0:
                            pnl_rate = pnl_krw / cost_basis_krw

                holdings.append(
                    Holding(
                        holdingId=f"manual:{h.id}",
                        accountId=str(h.broker_account_id),
                        source=holding_source,
                        accountKind="manual",
                        symbol=h.ticker,
                        market=market,
                        assetType="crypto" if market == "CRYPTO" else "equity",
                        assetCategory=(
                            "crypto"
                            if market == "CRYPTO"
                            else "kr_stock"
                            if market == "KR"
                            else "us_stock"
                        ),
                        displayName=h.display_name or h.ticker,
                        quantity=qty,
                        averageCost=avg_price,
                        costBasis=cost_basis,
                        currency=currency,
                        valueNative=value_native,
                        valueKrw=value_krw,
                        pnlKrw=pnl_krw,
                        pnlRate=pnl_rate,
                        priceState=price_state,
                        sourceOfTruth=False,
                        isTradeable=False,
                        manualOnly=True,
                        sellableQuantity=0.0,
                        pendingSellQuantity=0.0,
                        referenceQuantity=qty,
                    )
                )

            manual_accounts: list[Account] = []
            account_names = {
                str(h.broker_account_id): str(
                    getattr(h.broker_account, "account_name", None) or "기본 계좌"
                )
                for h in manual_holdings
            }
            account_sources = {
                str(h.broker_account_id): self._source_for_broker(
                    str(getattr(h.broker_account, "broker_type", "toss")).lower()
                )
                for h in manual_holdings
            }
            # ROB-1310 SHOULD-1: build one Account per DB manual account
            # regardless of whether any holding in it (or any manual holding
            # at all) currently has a known price. The DB account identity
            # (id/displayName/source) must not depend on price availability —
            # a temporarily-unpriced account must not flip to a different
            # hardcoded canonical id/name downstream (MCP projection). The
            # value math still only counts priced holdings and never
            # fabricates a value from cost basis (build_account_from_holdings
            # sums to 0.0, not a guess, when nothing is priced).
            for account_id, account_name in account_names.items():
                account_holdings = [
                    holding for holding in holdings if holding.accountId == account_id
                ]
                manual_accounts.append(
                    build_account_from_holdings(
                        account_id=account_id,
                        display_name=account_name,
                        source=account_sources[account_id],
                        holdings=account_holdings,
                    )
                )

            # One warning per affected manual source, sorted so a batch always
            # reports the same way. The message stays fixed sanitized text --
            # it never carries an exception, a payload or a credential.
            manual_warnings: list[InvestHomeWarning] = []
            if unpriced_sources:
                manual_warnings = [
                    InvestHomeWarning(
                        source=source,
                        holdings_kind="auxiliary",
                        message=(
                            "일부 수동 보유는 현재가 조회에 실패해 평가에서 "
                            "제외했습니다."
                        ),
                    )
                    for source in sorted(unpriced_sources)
                ]
            elif not (kr_tickers or us_tickers) and holdings:
                # This case shouldn't happen with the logic above, but for safety
                manual_warnings = [
                    InvestHomeWarning(
                        source=source,
                        message="수동 보유는 현재가가 없어 평가금액에서 제외했습니다.",
                        holdings_kind="auxiliary",
                    )
                    for source in sorted(holding_sources)
                ]

            return _SourceFetchResult(
                accounts=manual_accounts,
                holdings=holdings,
                warning=manual_warnings[0] if manual_warnings else None,
                extra_warnings=manual_warnings[1:],
            )
        except Exception:
            # ROB-1310 R9 (B1): quote-provider failures are isolated above and
            # never reach this branch. This is the genuinely catastrophic
            # case -- e.g. the holdings load itself fails -- where no
            # holding/broker is even known yet. ``toss_manual`` would be a
            # false attribution here; ``manual_unknown`` is the only truthful
            # source, and the raw exception text/trace must never leak.
            logger.warning("Manual holdings fetch failed before any source was known")
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="manual_unknown",
                    message="수동 보유 조회에 실패했습니다.",
                    holdings_kind="holdings",
                ),
            )


# ---------------------------------------------------------------------------
# ROB-238: KIS mock (paper) reader
# ---------------------------------------------------------------------------


class _KISMockSettingsProxy:
    """Proxy that maps mock-specific KIS settings to the standard KIS field names.

    Prevents live KIS credentials from leaking into the mock client path.
    """

    def __init__(self, real_settings: Any) -> None:
        self._real = real_settings

    #: Account binding marker read by the shared account-number parser.
    account_scope = "kis_mock"

    @property
    def kis_app_key(self) -> str | None:
        return self._real.kis_mock_app_key

    @property
    def kis_app_secret(self) -> str | None:
        return self._real.kis_mock_app_secret

    @property
    def kis_account_no(self) -> str | None:
        return self._real.kis_mock_account_no

    @property
    def kis_base_url(self) -> str:
        return (
            self._real.kis_mock_base_url
            or "https://openapivts.koreainvestment.com:29443"
        )

    @property
    def kis_access_token(self) -> str | None:
        return self._real.kis_mock_access_token

    @kis_access_token.setter
    def kis_access_token(self, value: str | None) -> None:
        self._real.kis_mock_access_token = value

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class SafeKISMockClient(BaseKISClient):
    """Mutation-safe KIS mock client using mock-specific credentials and endpoint.

    Uses a separate Redis token namespace (kis_mock) to avoid sharing tokens
    with the live KIS client.
    """

    def __init__(self) -> None:
        from app.services.redis_token_manager import get_kis_mock_token_manager

        # Use the same canonical Settings instance captured by BaseKISClient.
        # A late app.core.config re-import can otherwise split equal VTS
        # credential scopes across separate process-local token managers.
        self._mock_settings = _KISMockSettingsProxy(kis_base_settings)
        # Call super().__init__() — since _settings property is overridden,
        # _hdr_base will use mock app key/secret automatically.
        super().__init__()
        self._token_manager = get_kis_mock_token_manager(
            base_url=str(self._mock_settings.kis_base_url),
            app_key=str(self._mock_settings.kis_app_key or ""),
        )
        self.account = AccountClient(self)

    @property
    def _settings(self) -> Any:  # type: ignore[override]
        return self._mock_settings

    def _token_provider_label(self) -> str:
        # This client never sets _is_mock_client (other code branches on it), but
        # its token namespace is always the kis_mock one.
        return "kis-mock"

    def _kis_url(self, path: str) -> str:
        base_url = (self._mock_settings.kis_base_url or "").rstrip("/")
        if not base_url:
            base_url = "https://openapivts.koreainvestment.com:29443"
        return f"{base_url}{path}"

    def _token_request_timeout(self) -> float:
        return 10.0


def _kis_mock_configured() -> bool:
    """Return True only when all required KIS mock credentials are present."""
    from app.core.config import settings as _settings

    return bool(
        getattr(_settings, "kis_mock_enabled", False)
        and getattr(_settings, "kis_mock_app_key", None)
        and getattr(_settings, "kis_mock_app_secret", None)
        and getattr(_settings, "kis_mock_account_no", None)
    )


class KISMockHomeReader:
    """KIS 모의투자 계좌 read-only reader (ROB-238).

    Returns paper-tagged Account/Holding rows excluded from home totals.
    Returns empty result with sanitized warning when mock credentials are absent.
    """

    source: str = "kis_mock"

    def __init__(self) -> None:
        pass

    async def fetch(self, *, user_id: int) -> _SourceFetchResult:
        if not _kis_mock_configured():
            logger.info("KIS mock reader: not configured, skipping")
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="kis_mock",
                    message="KIS 모의투자 미설정 (KIS_MOCK_ENABLED 또는 자격증명 없음)",
                ),
            )

        try:
            client = SafeKISMockClient()
            # ROB-268: single inquire-balance snapshot supplies both holdings
            # (output1) and cash (output2).
            # ROB-270: mock VTS is slow near the 5s boundary; use a single
            # longer attempt (10s) with no ReadTimeout retry and a reduced
            # pagination cap. The whole call is also bounded at 12s wall time
            # by the surrounding asyncio.wait_for so /invest/api/account-panel
            # cannot spend more than ~12s in the mock branch.
            mock_timeout_sec = 10.0
            mock_total_timeout_sec = 12.0
            mock_max_pages = 3
            mock_retry_request_errors = False

            async def _fetch_snapshot() -> dict[str, Any]:
                return await client.account.fetch_domestic_balance_snapshot(
                    is_mock=True,
                    timeout=mock_timeout_sec,
                    retry_request_errors=mock_retry_request_errors,
                    max_pages=mock_max_pages,
                )

            try:
                snapshot = await asyncio.wait_for(
                    _fetch_snapshot(), timeout=mock_total_timeout_sec
                )
                timed_out = False
            except TimeoutError:
                timed_out = True
                # Surface the bound on Sentry, then degrade via the outer
                # exception handler.
                span = sentry_sdk.get_current_span()
                if span is not None:
                    span.set_tag("kis_mock.timed_out", True)
                    span.set_data("kis_mock.timeout_sec", mock_timeout_sec)
                    span.set_data("kis_mock.total_timeout_sec", mock_total_timeout_sec)
                    span.set_data("kis_mock.max_pages", mock_max_pages)
                    span.set_tag(
                        "kis_mock.retry_request_errors",
                        mock_retry_request_errors,
                    )
                logger.warning(
                    "KIS mock fetch wall-time bound exceeded: %.1fs",
                    mock_total_timeout_sec,
                )
                return _SourceFetchResult(
                    accounts=[],
                    holdings=[],
                    warning=InvestHomeWarning(
                        source="kis_mock",
                        message="KIS 모의투자 조회 시간 초과",
                    ),
                )

            stocks_kr = snapshot.get("holdings") or []
            cash_payload = snapshot.get("cash") or {}

            holdings: list[Holding] = []
            for s in stocks_kr:
                qty = float(s.get("hldg_qty", 0))
                avg_price = float(s.get("pchs_avg_pric", 0))
                value_krw = float(s.get("evlu_amt", 0))
                cost_basis = float(s.get("pchs_amt", 0)) or (qty * avg_price)
                pnl_krw = float(s.get("evlu_pfls_amt", 0))
                pnl_rate_raw = s.get("evlu_pfls_rt")
                pnl_rate = (
                    float(pnl_rate_raw) / 100.0
                    if pnl_rate_raw not in (None, "", "0", 0)
                    else None
                )
                holdings.append(
                    Holding(
                        holdingId=f"kis_mock:kr:{s.get('pdno')}",
                        accountId="kis_mock_account",
                        source="kis_mock",
                        accountKind="paper",
                        symbol=str(s.get("pdno")),
                        market="KR",
                        assetType="equity",
                        assetCategory="kr_stock",
                        displayName=str(s.get("prdt_name")),
                        quantity=qty,
                        averageCost=avg_price if avg_price > 0 else None,
                        costBasis=cost_basis if cost_basis > 0 else None,
                        currency="KRW",
                        valueNative=value_krw,
                        valueKrw=value_krw,
                        pnlKrw=pnl_krw,
                        pnlRate=pnl_rate,
                        priceState="live" if value_krw > 0 else "missing",
                    )
                )

            investment_value_krw = sum(
                h.valueKrw for h in holdings if h.valueKrw is not None
            )
            cost_basis_krw = sum(
                h.costBasis
                for h in holdings
                if h.costBasis is not None and h.currency == "KRW"
            )
            if cost_basis_krw > 0:
                pnl_krw_total = investment_value_krw - cost_basis_krw
                pnl_rate_total = pnl_krw_total / cost_basis_krw
            elif holdings and investment_value_krw > 0:
                pnl_krw_total = investment_value_krw
                pnl_rate_total = None
            else:
                pnl_krw_total = None
                pnl_rate_total = None

            cash_krw: float | None = None
            buying_power_krw: float | None = None
            cash_warning: InvestHomeWarning | None = None
            raw_balance = cash_payload.get("dnca_tot_amt")
            raw_orderable = cash_payload.get("stck_cash_ord_psbl_amt")
            if raw_balance is not None:
                try:
                    cash_krw = float(raw_balance)
                except (TypeError, ValueError):
                    cash_krw = None
            if raw_orderable is not None:
                try:
                    buying_power_krw = float(raw_orderable)
                except (TypeError, ValueError):
                    buying_power_krw = None

            # ROB-268: surface snapshot observability on the enclosing
            # `invest.home.kis_mock` span so deploy-time Sentry verification can
            # confirm the duplicate-call regression has been eliminated.
            # ROB-270: also surface the new mock-specific timeout policy.
            # Best-effort: no-op when Sentry has no active span.
            span = sentry_sdk.get_current_span()
            if span is not None:
                page_count = int(snapshot.get("page_count") or 1)
                cash_fallback = cash_krw is None or buying_power_krw is None
                span.set_tag("kis_mock.used_cash_from_snapshot", True)
                span.set_tag("kis_mock.cash_fallback", cash_fallback)
                stop_reason = snapshot.get("stop_reason")
                if stop_reason:
                    span.set_tag("kis_mock.pagination_stop_reason", stop_reason)
                span.set_data("kis_mock.balance_page_count", page_count)
                span.set_data("kis_mock.balance_call_count", page_count)
                # ROB-270 observability
                span.set_data("kis_mock.timeout_sec", mock_timeout_sec)
                span.set_data("kis_mock.total_timeout_sec", mock_total_timeout_sec)
                span.set_data("kis_mock.max_pages", mock_max_pages)
                span.set_tag("kis_mock.retry_request_errors", mock_retry_request_errors)
                span.set_tag("kis_mock.timed_out", timed_out)
                span.set_data("kis_mock.attempt_count", 1)

            account = Account(
                accountId="kis_mock_account",
                displayName="KIS 모의투자",
                source="kis_mock",
                accountKind="paper",
                includedInHome=False,
                valueKrw=investment_value_krw,
                costBasisKrw=cost_basis_krw if cost_basis_krw > 0 else None,
                pnlKrw=pnl_krw_total,
                pnlRate=pnl_rate_total,
                cashBalances=CashAmounts(krw=cash_krw),
                buyingPower=CashAmounts(krw=buying_power_krw),
            )
            return _SourceFetchResult(
                accounts=[account], holdings=holdings, warning=cash_warning
            )

        except Exception as exc:
            logger.warning("KIS mock fetch failed: %s", exc, exc_info=True)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="kis_mock",
                    message="KIS 모의투자 조회 실패",
                ),
            )


# ---------------------------------------------------------------------------
# ROB-238: Alpaca Paper reader
# ---------------------------------------------------------------------------


class AlpacaPaperHomeReader:
    """Alpaca Paper 계좌 read-only reader (ROB-238).

    Exposes only get_account / list_positions from AlpacaPaperBrokerService.
    Mutation methods (submit_order, cancel_order) are never imported or called.
    Returns paper-tagged rows excluded from home totals.
    """

    source: str = "alpaca_paper"

    def __init__(self) -> None:
        pass

    @staticmethod
    def _make_service() -> Any:
        from app.services.brokers.alpaca.service import AlpacaPaperBrokerService

        return AlpacaPaperBrokerService()

    async def fetch(self, *, user_id: int) -> _SourceFetchResult:
        from app.services.brokers.alpaca.exceptions import (
            AlpacaPaperConfigurationError,
            AlpacaPaperEndpointError,
        )

        try:
            svc = self._make_service()
        except AlpacaPaperConfigurationError:
            logger.info("Alpaca Paper reader: not configured, skipping")
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="alpaca_paper",
                    message="Alpaca Paper 미설정 (자격증명 없음)",
                ),
            )
        except AlpacaPaperEndpointError as exc:
            logger.warning("Alpaca Paper endpoint error: %s", exc)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="alpaca_paper",
                    message="Alpaca Paper 엔드포인트 오류",
                ),
            )
        except Exception as exc:
            logger.warning("Alpaca Paper service init failed: %s", exc, exc_info=True)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="alpaca_paper",
                    message="Alpaca Paper 초기화 실패",
                ),
            )

        try:
            account_snap = await svc.get_account()
            positions = await svc.list_positions()

            usd_krw_rate: float | None = None
            fx_warning: InvestHomeWarning | None = None
            try:
                usd_krw_rate = await get_usd_krw_rate()
            except Exception as exc:
                logger.warning("USD/KRW FX fetch failed for Alpaca: %s", exc)
                fx_warning = InvestHomeWarning(
                    source="alpaca_paper",
                    message="USD 환율 조회 실패 — KRW 환산 불가",
                )

            holdings: list[Holding] = []
            for pos in positions:
                qty = float(pos.qty)
                avg_price = float(pos.avg_entry_price)
                cost_basis_usd = qty * avg_price
                value_native: float | None = (
                    float(pos.market_value) if pos.market_value is not None else None
                )
                pnl_native: float | None = (
                    float(pos.unrealized_pl) if pos.unrealized_pl is not None else None
                )
                current_price: float | None = (
                    float(pos.current_price) if pos.current_price is not None else None
                )

                value_krw: float | None = (
                    value_native * usd_krw_rate
                    if value_native is not None and usd_krw_rate is not None
                    else None
                )
                pnl_krw: float | None = (
                    pnl_native * usd_krw_rate
                    if pnl_native is not None and usd_krw_rate is not None
                    else None
                )
                pnl_rate: float | None = (
                    pnl_native / cost_basis_usd
                    if pnl_native is not None and cost_basis_usd > 0
                    else None
                )

                holdings.append(
                    Holding(
                        holdingId=f"alpaca_paper:{pos.symbol}",
                        accountId="alpaca_paper_account",
                        source="alpaca_paper",
                        accountKind="paper",
                        symbol=pos.symbol,
                        market="US",
                        assetType="equity",
                        assetCategory="us_stock",
                        displayName=pos.symbol,
                        quantity=qty,
                        averageCost=avg_price if avg_price > 0 else None,
                        costBasis=cost_basis_usd if cost_basis_usd > 0 else None,
                        currency="USD",
                        valueNative=value_native,
                        valueKrw=value_krw,
                        pnlKrw=pnl_krw,
                        pnlRate=pnl_rate,
                        priceState="live" if current_price is not None else "missing",
                    )
                )

            investment_value_krw = sum(
                h.valueKrw for h in holdings if h.valueKrw is not None
            )
            valued_holdings = [h for h in holdings if h.valueKrw is not None]
            cost_basis_krw_values = [
                h.costBasis * (h.valueKrw / h.valueNative)
                for h in valued_holdings
                if h.costBasis is not None
                and h.valueNative is not None
                and h.valueNative > 0
            ]
            account_cost_basis_krw = (
                sum(cost_basis_krw_values)
                if cost_basis_krw_values
                and len(cost_basis_krw_values) == len(valued_holdings)
                else None
            )
            account_pnl_krw = (
                investment_value_krw - account_cost_basis_krw
                if account_cost_basis_krw is not None
                else None
            )
            account_pnl_rate = (
                account_pnl_krw / account_cost_basis_krw
                if account_pnl_krw is not None and account_cost_basis_krw > 0
                else None
            )
            # Cash and buying power in USD — keep native, convert to KRW for account
            cash_usd = float(account_snap.cash)
            buying_power_usd = float(account_snap.buying_power)

            account = Account(
                accountId="alpaca_paper_account",
                displayName="Alpaca Paper",
                source="alpaca_paper",
                accountKind="paper",
                includedInHome=False,
                valueKrw=investment_value_krw,
                costBasisKrw=account_cost_basis_krw,
                pnlKrw=account_pnl_krw,
                pnlRate=account_pnl_rate,
                cashBalances=CashAmounts(usd=cash_usd),
                buyingPower=CashAmounts(usd=buying_power_usd),
            )
            return _SourceFetchResult(
                accounts=[account], holdings=holdings, warning=fx_warning
            )

        except Exception as exc:
            logger.warning("Alpaca Paper fetch failed: %s", exc, exc_info=True)
            return _SourceFetchResult(
                accounts=[],
                holdings=[],
                warning=InvestHomeWarning(
                    source="alpaca_paper",
                    message="Alpaca Paper 조회 실패",
                ),
            )
