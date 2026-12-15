# pyright: reportAttributeAccessIssue=false, reportImplicitOverride=false, reportPrivateUsage=false
from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import pandas as pd

if TYPE_CHECKING:
    # Annotation-only; a runtime ``from pandas import`` would load pandas at
    # boot on the ROB-1436 lazy-import profiles.
    from pandas import DataFrame

from app.core.async_rate_limiter import get_limiter
from app.core.config import settings
from app.services.brokers.credential_firewall import (
    assert_broker_credentials_allowed,
)
from app.services.brokers.kis.futures_mock_credentials import (
    require_futures_mock_credentials,
)
from app.services.brokers.kis.pre_send import PreSendHook
from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker
from app.services.redis_token_manager import (
    get_kis_futures_mock_token_manager,
    get_kis_mock_token_manager,
)

from .account import AccountClient, extract_domestic_cash_summary_from_integrated_margin
from .base import BaseKISClient
from .constants import DOMESTIC_BALANCE_TR as BALANCE_TR
from .constants import DOMESTIC_BALANCE_URL as BALANCE_URL
from .constants import DOMESTIC_ORDER_URL as KOREA_ORDER_URL
from .constants import INTEGRATED_MARGIN_TR, INTEGRATED_MARGIN_URL
from .domestic_orders import DomesticOrderClient
from .market_data import (
    MarketDataClient,
    OverseasMinuteChartPage,
    _aggregate_minute_candles_frame,
)
from .overseas_orders import OverseasOrderClient
from .protocols import KISClientProtocol

__all__ = [
    "BALANCE_TR",
    "BALANCE_URL",
    "INTEGRATED_MARGIN_TR",
    "INTEGRATED_MARGIN_URL",
    "KISClient",
    "KOREA_ORDER_URL",
    "extract_domestic_cash_summary_from_integrated_margin",
    "get_limiter",
    "kis",
    "settings",
]


class _KISSettingsView:
    """Expose live, stock-mock, or futures-mock credentials — never a fallback.

    The futures-mock branch (hk 6022) reads only the ``kis_futures_mock_*``
    settings: the futures/options mock account has its own app key/secret and
    its own token namespace, and it must never resolve the stock mock or live
    pair.
    """

    def __init__(self, *, is_mock: bool, futures_mock: bool = False) -> None:
        self._is_mock = is_mock
        self._is_futures_mock = futures_mock

    def __getattr__(self, name: str) -> Any:
        return getattr(settings, name)

    @property
    def account_scope(self) -> str:
        """Account binding marker read by the shared account-number parser."""
        if self._is_futures_mock:
            return "kis_futures_mock"
        return "kis_mock" if self._is_mock else "kis_live"

    @property
    def kis_app_key(self) -> str:
        if self._is_futures_mock:
            return str(settings.kis_futures_mock_app_key or "")
        if self._is_mock:
            return str(settings.kis_mock_app_key or "")
        return settings.kis_app_key

    @property
    def kis_app_secret(self) -> str:
        if self._is_futures_mock:
            return str(settings.kis_futures_mock_app_secret or "")
        if self._is_mock:
            return str(settings.kis_mock_app_secret or "")
        return settings.kis_app_secret

    @property
    def kis_account_no(self) -> str | None:
        if self._is_futures_mock:
            # The futures account arrives per-call from KIS_FUTURES_MOCK_ACCOUNT_NO;
            # there is no settings-level futures account and no stock fallback.
            return None
        if self._is_mock:
            return settings.kis_mock_account_no
        return settings.kis_account_no

    @property
    def kis_base_url(self) -> str:
        if self._is_mock:
            return settings.kis_mock_base_url
        return settings.kis_base_url

    @property
    def kis_access_token(self) -> str | None:
        if self._is_futures_mock:
            return settings.kis_futures_mock_access_token
        if self._is_mock:
            return settings.kis_mock_access_token
        return settings.kis_access_token

    @kis_access_token.setter
    def kis_access_token(self, value: str | None) -> None:
        if self._is_futures_mock:
            settings.kis_futures_mock_access_token = value
        elif self._is_mock:
            settings.kis_mock_access_token = value
        else:
            settings.kis_access_token = value


class KISClient(BaseKISClient):
    """KIS API facade client that delegates to specialized sub-clients.

    This class serves as the public interface for KIS API operations,
    assembling and delegating to sub-clients for specific domains:
    - MarketDataClient: Market data and price information
    - AccountClient: Account balances and holdings
    - DomesticOrderClient: Domestic (Korean) stock orders
    - OverseasOrderClient: Overseas stock orders

    The actual HTTP transport, token management, and rate limiting
    are inherited from BaseKISClient.
    """

    def __init__(self, *, is_mock: bool = False, futures_mock: bool = False) -> None:
        # #1257: refused before any credential view is built.
        assert_broker_credentials_allowed("KIS client")
        if futures_mock and not is_mock:
            raise ValueError("futures_mock client must also be a mock client")
        if futures_mock:
            # Refuse before any credential view, token manager, or I/O when the
            # futures-only keys are absent — the refusal names env keys only.
            require_futures_mock_credentials(settings)
        self._is_mock_client = is_mock
        self._is_futures_mock_client = futures_mock
        self._settings_view = _KISSettingsView(
            is_mock=is_mock, futures_mock=futures_mock
        )
        super().__init__()
        if is_mock:
            if futures_mock:
                self._token_manager = get_kis_futures_mock_token_manager(
                    base_url=self._settings.kis_base_url,
                    app_key=self._settings.kis_app_key,
                )
            else:
                self._token_manager = get_kis_mock_token_manager(
                    base_url=self._settings.kis_base_url,
                    app_key=self._settings.kis_app_key,
                )
        parent: KISClientProtocol = cast(KISClientProtocol, cast(object, self))
        self._market_data: MarketDataClient = MarketDataClient(parent)
        self._account: AccountClient = AccountClient(parent)
        self._domestic_orders: DomesticOrderClient = DomesticOrderClient(parent)
        self._overseas_orders: OverseasOrderClient = OverseasOrderClient(parent)

    @property
    def _settings(self) -> Any:
        return self._settings_view

    async def _get_limiter(self, api_key: str, *, rate: int, period: float) -> Any:
        return await get_limiter("kis", api_key, rate=rate, period=period)

    def _token_request_timeout(self) -> float:
        if self._is_mock_client:
            return 10.0
        return super()._token_request_timeout()

    async def futures_balance(self, account: str) -> dict[str, Any]:
        from .futures_read import FuturesRead

        return await FuturesRead(self).balance(account)

    async def futures_deposit(self, account: str) -> dict[str, Any]:
        from .futures_read import FuturesRead

        return await FuturesRead(self).deposit(account)

    async def futures_orderable(
        self, account: str, symbol: str, side: str, price: str, order_type: str
    ) -> dict[str, Any]:
        from .futures_read import FuturesRead

        return await FuturesRead(self).orderable(
            account, symbol, side, price, order_type
        )

    async def futures_master(self) -> list[dict[str, str]]:
        from .futures_read import FuturesRead

        return await FuturesRead(self).master()

    async def quote_futures_master(self) -> list[dict[str, str]]:
        from .futures_quotes import FuturesQuotes

        return await FuturesQuotes(self).master()

    async def quote_futures_price(self, symbol: str) -> dict[str, Any]:
        from .futures_quotes import FuturesQuotes

        return await FuturesQuotes(self).price(symbol)

    async def quote_futures_minutes(
        self, symbol: str, *, session: str = "day", day: Any, until_hour: str = "160000"
    ) -> list[dict[str, Any]]:
        from .futures_quotes import FuturesQuotes

        return await FuturesQuotes(self).minute_bars(
            symbol, session=session, day=day, until_hour=until_hour
        )

    @staticmethod
    def _aggregate_intraday_to_hour(df: pd.DataFrame) -> pd.DataFrame:
        return _aggregate_minute_candles_frame(df, 60, include_partial=True)

    async def volume_rank(
        self, market: str = "J", limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._market_data.volume_rank(market, limit)

    async def ksd_dividends(
        self, from_date: str, to_date: str, *, symbol: str = "", high_gb: str = ""
    ) -> list[dict[str, Any]]:
        """Read KSD dividend calendar rows; only the live client supports this API."""
        return await self._market_data.ksd_dividends(
            from_date, to_date, symbol=symbol, high_gb=high_gb
        )

    async def news_titles_overseas_brknews(self) -> list[dict[str, Any]]:
        """해외속보(제목) FHKST01011801 market-wide, read-only (hk 6661)."""
        return await self._market_data.news_titles_overseas_brknews()

    async def news_titles_overseas(
        self, symbol: str, *, nation_cd: str = "US"
    ) -> list[dict[str, Any]]:
        """해외뉴스종합(제목) HHPSTH60100C1 by symbol, read-only (hk 6661)."""
        return await self._market_data.news_titles_overseas(symbol, nation_cd=nation_cd)

    async def news_titles_domestic(self, symbol: str) -> list[dict[str, Any]]:
        """종합 시황/공시(제목) FHKST01011800 by symbol, read-only (hk 6661)."""
        return await self._market_data.news_titles_domestic(symbol)

    async def ksd_paidin_capin(
        self, from_date: str, to_date: str, *, symbol: str = "", gb1: str = "1"
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_paidin_capin(
            from_date, to_date, symbol=symbol, gb1=gb1
        )

    async def ksd_bonus_issue(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_bonus_issue(
            from_date, to_date, symbol=symbol
        )

    async def ksd_purreq(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_purreq(from_date, to_date, symbol=symbol)

    async def ksd_merger_split(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_merger_split(
            from_date, to_date, symbol=symbol
        )

    async def ksd_rev_split(
        self, from_date: str, to_date: str, *, symbol: str = "", market_gb: str = "0"
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_rev_split(
            from_date, to_date, symbol=symbol, market_gb=market_gb
        )

    async def ksd_cap_dcrs(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_cap_dcrs(from_date, to_date, symbol=symbol)

    async def ksd_list_info(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_list_info(from_date, to_date, symbol=symbol)

    async def ksd_pub_offer(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_pub_offer(from_date, to_date, symbol=symbol)

    async def ksd_forfeit(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_forfeit(from_date, to_date, symbol=symbol)

    async def ksd_mand_deposit(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_mand_deposit(
            from_date, to_date, symbol=symbol
        )

    async def ksd_sharehld_meet(
        self, from_date: str, to_date: str, *, symbol: str = ""
    ) -> list[dict[str, Any]]:
        return await self._market_data.ksd_sharehld_meet(
            from_date, to_date, symbol=symbol
        )

    async def market_cap_rank(
        self, market: str = "J", limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._market_data.market_cap_rank(market, limit)

    async def fluctuation_rank(
        self, market: str = "J", direction: str = "up", limit: int = 30
    ) -> list[dict[str, Any]]:
        return await self._market_data.fluctuation_rank(market, direction, limit)

    async def foreign_buying_rank(
        self, market: str = "J", limit: int = 30, rank_sort: str = "0"
    ) -> list[dict[str, Any]]:
        return await self._market_data.foreign_buying_rank(market, limit, rank_sort)

    async def inquire_price(self, code: str, market: str = "J") -> DataFrame:
        return await self._market_data.inquire_price(code, market)

    async def inquire_price_raw_evidence(
        self, code: str, market: str = "J"
    ) -> dict[str, Any]:
        return await self._market_data.inquire_price_raw_evidence(code, market)

    async def inquire_execution_strength(
        self, code: str, market: str = "J"
    ) -> dict[str, Any]:
        return await self._market_data.inquire_execution_strength(code, market)

    async def inquire_orderbook(self, code: str, market: str = "J") -> dict[str, Any]:
        return await self._market_data.inquire_orderbook(code, market)

    async def inquire_orderbook_snapshot(
        self,
        code: str,
        market: str = "J",
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        return await self._market_data.inquire_orderbook_snapshot(code, market)

    async def fetch_fundamental_info(
        self, code: str, market: str = "J"
    ) -> dict[str, Any]:
        return await self._market_data.fetch_fundamental_info(code, market)

    async def inquire_daily_itemchartprice(
        self,
        code: str,
        market: str = "J",
        n: int = 200,
        adj: bool = True,
        period: str = "D",
        end_date: pd.Timestamp | None = None,
        per_call_days: int = 150,
    ) -> pd.DataFrame:
        return await self._market_data.inquire_daily_itemchartprice(
            code, market, n, adj, period, end_date, per_call_days
        )

    async def inquire_daily_itemchartprice_raw_evidence(
        self,
        code: str,
        session_date: datetime.date,
        market: str = "J",
    ) -> dict[str, Any]:
        return await self._market_data.inquire_daily_itemchartprice_raw_evidence(
            code, session_date, market
        )

    async def inquire_daily_itemchartprice_unclamped(
        self,
        code: str,
        market: str = "J",
        n: int = 200,
        adj: bool = True,
        period: str = "D",
        end_date: datetime.date | None = None,
        per_call_days: int = 150,
        max_pages: int | None = None,
    ) -> pd.DataFrame:
        return await self._market_data.inquire_daily_itemchartprice_unclamped(
            code, market, n, adj, period, end_date, per_call_days, max_pages=max_pages
        )

    async def inquire_investor(
        self, code: str, market: str = "J"
    ) -> list[dict[str, Any]]:
        return await self._market_data.inquire_investor(code, market)

    async def investor_trend_estimate(self, code: str) -> list[dict[str, Any]]:
        return await self._market_data.investor_trend_estimate(code)

    async def inquire_short_selling(
        self,
        code: str,
        start_date: datetime.date,
        end_date: datetime.date,
        market: str = "J",
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return await self._market_data.inquire_short_selling(
            code,
            start_date,
            end_date,
            market,
        )

    async def inquire_vi_status(
        self, code: str, session_date: datetime.date
    ) -> list[dict[str, Any]]:
        return await self._market_data.inquire_vi_status(code, session_date)

    async def inquire_member(self, code: str) -> dict[str, Any]:
        return await self._market_data.inquire_member(code)

    async def inquire_time_dailychartprice(
        self,
        code: str,
        market: str = "J",
        n: int = 200,
        end_date: pd.Timestamp | None = None,
        end_time: str | None = None,
    ) -> pd.DataFrame:
        return await self._market_data.inquire_time_dailychartprice(
            code, market, n, end_date, end_time
        )

    async def inquire_minute_chart(
        self,
        code: str,
        market: str = "J",
        time_unit: int = 1,
        n: int = 200,
        end_date: pd.Timestamp | None = None,
        end_time: str | None = None,
    ) -> pd.DataFrame:
        return await self._market_data.inquire_minute_chart(
            code, market, time_unit, n, end_date, end_time
        )

    async def fetch_minute_candles(
        self,
        code: str,
        market: str = "J",
        end_date: pd.Timestamp | None = None,
    ) -> dict[str, DataFrame]:
        return await self._market_data.fetch_minute_candles(code, market, end_date)

    async def inquire_overseas_daily_price(
        self,
        symbol: str,
        exchange_code: str = "NASD",
        n: int = 200,
        period: str = "D",
    ) -> pd.DataFrame:
        return await self._market_data.inquire_overseas_daily_price(
            symbol, exchange_code, n, period
        )

    async def inquire_overseas_price(
        self, symbol: str, exchange_code: str = "NASD"
    ) -> DataFrame:
        return await self._market_data.inquire_overseas_price(symbol, exchange_code)

    async def inquire_overseas_daily_price_unclamped(
        self,
        symbol: str,
        exchange_code: str = "NASD",
        n: int = 200,
        period: str = "D",
        max_iterations: int = 20,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        return await self._market_data.inquire_overseas_daily_price_unclamped(
            symbol, exchange_code, n, period, max_iterations, adjusted=adjusted
        )

    async def inquire_overseas_minute_chart(
        self,
        symbol: str,
        exchange_code: str = "NASD",
        n: int = 120,
        keyb: str = "",
    ) -> OverseasMinuteChartPage:
        return await self._market_data.inquire_overseas_minute_chart(
            symbol, exchange_code, n, keyb
        )

    async def inquire_overseas_updown_rate(
        self,
        exchange_code: str = "NAS",
        *,
        direction: str = "1",
        nday: str = "0",
        vol_rang: str = "0",
        keyb: str = "",
    ) -> dict[str, Any]:
        """해외주식 상승률/하락률 순위 (HHDFS76290000), read-only (hk 6510)."""
        return await self._market_data.inquire_overseas_updown_rate(
            exchange_code,
            direction=direction,
            nday=nday,
            vol_rang=vol_rang,
            keyb=keyb,
        )

    async def inquire_overseas_mover_ranking(
        self, ranking_type: str, exchange_code: str, *, side: str, vol_rang: str = "0"
    ) -> dict[str, Any]:
        """해외주식 mover ranking 조회를 market-data facade로 위임한다."""
        return await self._market_data.inquire_overseas_mover_ranking(
            ranking_type, exchange_code, side=side, vol_rang=vol_rang
        )

    async def fetch_domestic_balance_snapshot(
        self,
        *,
        is_mock: bool = False,
        timeout: float = 5.0,
        retry_request_errors: bool = True,
        max_pages: int = 10,
    ) -> dict[str, Any]:
        return await self._account.fetch_domestic_balance_snapshot(
            is_mock=is_mock,
            timeout=timeout,
            retry_request_errors=retry_request_errors,
            max_pages=max_pages,
        )

    async def fetch_my_stocks(
        self,
        is_mock: bool = False,
        is_overseas: bool = False,
        exchange_code: str = "NASD",
        currency_code: str = "USD",
    ) -> list[dict[str, Any]]:
        return await self._account.fetch_my_stocks(
            is_mock, is_overseas, exchange_code, currency_code
        )

    async def inquire_domestic_cash_balance(
        self, is_mock: bool = False
    ) -> dict[str, Any]:
        return await self._account.inquire_domestic_cash_balance(is_mock)

    async def inquire_overseas_margin(
        self, is_mock: bool = False
    ) -> list[dict[str, Any]]:
        return await self._account.inquire_overseas_margin(is_mock)

    async def inquire_mock_overseas_buyable_amount(self) -> dict[str, Any]:
        return await self._account.inquire_mock_overseas_buyable_amount()

    async def inquire_integrated_margin(
        self,
        is_mock: bool = False,
        cma_evlu_amt_icld_yn: str = "N",
        wcrc_frcr_dvsn_cd: str = "01",
        fwex_ctrt_frcr_dvsn_cd: str = "01",
    ) -> dict[str, Any]:
        return await self._account.inquire_integrated_margin(
            is_mock,
            cma_evlu_amt_icld_yn,
            wcrc_frcr_dvsn_cd,
            fwex_ctrt_frcr_dvsn_cd,
        )

    async def fetch_my_overseas_stocks(
        self,
        is_mock: bool = False,
        exchange_code: str = "NASD",
        currency_code: str = "USD",
    ) -> list[dict[str, Any]]:
        return await self._account.fetch_my_overseas_stocks(
            is_mock, exchange_code, currency_code
        )

    async def fetch_my_us_stocks(
        self, is_mock: bool = False, exchange: str = "NASD"
    ) -> list[dict[str, Any]]:
        return await self._account.fetch_my_us_stocks(is_mock, exchange)

    async def inquire_korea_orders(
        self,
        is_mock: bool = False,
    ) -> list[dict[str, Any]]:
        return await self._domestic_orders.inquire_korea_orders(is_mock)

    async def order_korea_stock(
        self,
        stock_code: str,
        order_type: str,
        quantity: int,
        price: int = 0,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
        send_outcome: OrderSendOutcomeTracker | None = None,
    ) -> dict[str, Any]:
        return await self._domestic_orders.order_korea_stock(
            stock_code,
            order_type,
            quantity,
            price,
            is_mock,
            pre_send_hook=pre_send_hook,
            send_outcome=send_outcome,
        )

    async def sell_korea_stock(
        self,
        stock_code: str,
        quantity: int,
        price: int = 0,
        is_mock: bool = False,
    ) -> dict[str, Any]:
        return await self._domestic_orders.sell_korea_stock(
            stock_code, quantity, price, is_mock
        )

    async def cancel_korea_order(
        self,
        order_number: str,
        stock_code: str,
        quantity: int,
        price: int,
        order_type: str,
        is_mock: bool = False,
        krx_fwdg_ord_orgno: str | None = None,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict[str, Any]:
        return await self._domestic_orders.cancel_korea_order(
            order_number,
            stock_code,
            quantity,
            price,
            order_type,
            is_mock,
            krx_fwdg_ord_orgno,
            pre_send_hook=pre_send_hook,
        )

    async def inquire_daily_order_domestic(
        self,
        start_date: str,
        end_date: str,
        stock_code: str = "",
        side: str = "00",
        order_number: str = "",
        is_mock: bool | None = None,
        max_pages: int = 100,
        inter_page_delay: float = 0.1,
        stop_when_no_new_rows: bool = False,
        *,
        require_complete: bool = False,
        p2_account_ref: str | None = None,
        response_meta: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._domestic_orders.inquire_daily_order_domestic(
            start_date,
            end_date,
            stock_code,
            side,
            order_number,
            self._is_mock_client if is_mock is None else is_mock,
            max_pages,
            inter_page_delay=inter_page_delay,
            stop_when_no_new_rows=stop_when_no_new_rows,
            **({"require_complete": True} if require_complete else {}),
            **(
                {"p2_account_ref": p2_account_ref} if p2_account_ref is not None else {}
            ),
            **({} if response_meta is None else {"response_meta": response_meta}),
        )

    async def modify_korea_order(
        self,
        order_number: str,
        stock_code: str,
        quantity: int,
        new_price: int,
        is_mock: bool = False,
        krx_fwdg_ord_orgno: str | None = None,
    ) -> dict[str, Any]:
        return await self._domestic_orders.modify_korea_order(
            order_number,
            stock_code,
            quantity,
            new_price,
            is_mock,
            krx_fwdg_ord_orgno,
        )

    async def order_overseas_stock(
        self,
        symbol: str,
        exchange_code: str,
        order_type: str,
        quantity: int,
        price: float = 0.0,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict[str, Any]:
        return await self._overseas_orders.order_overseas_stock(
            symbol,
            exchange_code,
            order_type,
            quantity,
            price,
            is_mock,
            pre_send_hook=pre_send_hook,
        )

    async def buy_overseas_stock(
        self,
        symbol: str,
        exchange_code: str,
        quantity: int,
        price: float = 0.0,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict[str, Any]:
        return await self._overseas_orders.buy_overseas_stock(
            symbol, exchange_code, quantity, price, is_mock, pre_send_hook=pre_send_hook
        )

    async def sell_overseas_stock(
        self,
        symbol: str,
        exchange_code: str,
        quantity: int,
        price: float = 0.0,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict[str, Any]:
        return await self._overseas_orders.sell_overseas_stock(
            symbol, exchange_code, quantity, price, is_mock, pre_send_hook=pre_send_hook
        )

    async def inquire_overseas_orders(
        self,
        exchange_code: str = "NASD",
        is_mock: bool = False,
    ) -> list[dict[str, Any]]:
        return await self._overseas_orders.inquire_overseas_orders(
            exchange_code, is_mock
        )

    async def cancel_overseas_order(
        self,
        order_number: str,
        symbol: str,
        exchange_code: str,
        quantity: int,
        is_mock: bool = False,
        *,
        pre_send_hook: PreSendHook | None = None,
    ) -> dict[str, Any]:
        return await self._overseas_orders.cancel_overseas_order(
            order_number,
            symbol,
            exchange_code,
            quantity,
            is_mock,
            pre_send_hook=pre_send_hook,
        )

    async def inquire_daily_order_overseas(
        self,
        start_date: str,
        end_date: str,
        symbol: str = "%",
        exchange_code: str = "NASD",
        side: str = "00",
        order_number: str = "",
        is_mock: bool = False,
        max_pages: int = 100,
        inter_page_delay: float = 0.1,
        stop_when_no_new_rows: bool = False,
        *,
        allow_partial_on_transient_exhausted: bool = False,
        first_page_terminal_match: Callable[[list[dict]], dict | None] | None = None,
    ) -> list[dict[str, Any]]:
        return await self._overseas_orders.inquire_daily_order_overseas(
            start_date,
            end_date,
            symbol,
            exchange_code,
            side,
            order_number,
            is_mock,
            max_pages,
            inter_page_delay=inter_page_delay,
            stop_when_no_new_rows=stop_when_no_new_rows,
            allow_partial_on_transient_exhausted=(allow_partial_on_transient_exhausted),
            first_page_terminal_match=first_page_terminal_match,
        )

    async def modify_overseas_order(
        self,
        order_number: str,
        symbol: str,
        exchange_code: str,
        quantity: int,
        new_price: float,
        is_mock: bool = False,
    ) -> dict[str, Any]:
        return await self._overseas_orders.modify_overseas_order(
            order_number, symbol, exchange_code, quantity, new_price, is_mock
        )


kis = KISClient()
