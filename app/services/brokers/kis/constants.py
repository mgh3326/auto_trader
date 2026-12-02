"""KIS API constants (URLs, TR IDs, and configuration values)."""

# Base URL
BASE_URL = "https://openapi.koreainvestment.com:9443"
BASE = BASE_URL  # Alias for backward compatibility

# ============================================================================
# DOMESTIC STOCK CONSTANTS
# ============================================================================

# Domestic Stock - Price & Volume
KSD_DIVIDEND_URL = "/uapi/domestic-stock/v1/ksdinfo/dividend"
KSD_DIVIDEND_TR = "HHKDB669102C0"
KSD_EVENT_ENDPOINTS = {
    "paidin_capin": ("/uapi/domestic-stock/v1/ksdinfo/paidin-capin", "HHKDB669100C0"),
    "bonus_issue": ("/uapi/domestic-stock/v1/ksdinfo/bonus-issue", "HHKDB669101C0"),
    "purreq": ("/uapi/domestic-stock/v1/ksdinfo/purreq", "HHKDB669103C0"),
    "merger_split": ("/uapi/domestic-stock/v1/ksdinfo/merger-split", "HHKDB669104C0"),
    "rev_split": ("/uapi/domestic-stock/v1/ksdinfo/rev-split", "HHKDB669105C0"),
    "cap_dcrs": ("/uapi/domestic-stock/v1/ksdinfo/cap-dcrs", "HHKDB669106C0"),
    "list_info": ("/uapi/domestic-stock/v1/ksdinfo/list-info", "HHKDB669107C0"),
    "pub_offer": ("/uapi/domestic-stock/v1/ksdinfo/pub-offer", "HHKDB669108C0"),
    "forfeit": ("/uapi/domestic-stock/v1/ksdinfo/forfeit", "HHKDB669109C0"),
    "mand_deposit": ("/uapi/domestic-stock/v1/ksdinfo/mand-deposit", "HHKDB669110C0"),
    "sharehld_meet": ("/uapi/domestic-stock/v1/ksdinfo/sharehld-meet", "HHKDB669111C0"),
}
DOMESTIC_VOLUME_URL = "/uapi/domestic-stock/v1/quotations/volume-rank"
DOMESTIC_VOLUME_TR = "FHPST01710000"  # 실전 전용

DOMESTIC_PRICE_URL = "/uapi/domestic-stock/v1/quotations/inquire-price"
DOMESTIC_PRICE_TR = "FHKST01010100"

# ROB-485: 주식현재가 체결 — 최근 체결 tick rows (tday_rltv = 당일 체결강도)
DOMESTIC_CCNL_URL = "/uapi/domestic-stock/v1/quotations/inquire-ccnl"
DOMESTIC_CCNL_TR = "FHKST01010300"

DOMESTIC_DAILY_CHART_URL = (
    "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice"
)
DOMESTIC_DAILY_CHART_TR = "FHKST03010100"  # 일봉·주식·실전/모의 공통

DOMESTIC_SHORT_SELLING_URL = "/uapi/domestic-stock/v1/quotations/daily-short-sale"
DOMESTIC_SHORT_SELLING_TR = "FHPST04830000"

# Read-only KR flow/event surfaces from the official KIS domestic stock samples.
DOMESTIC_VI_STATUS_URL = "/uapi/domestic-stock/v1/quotations/inquire-vi-status"
DOMESTIC_VI_STATUS_TR = "FHPST01390000"
DOMESTIC_MEMBER_URL = "/uapi/domestic-stock/v1/quotations/inquire-member"
DOMESTIC_MEMBER_TR = "FHKST01010600"

DOMESTIC_MINUTE_CHART_URL = (
    "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice"
)
DOMESTIC_MINUTE_CHART_TR = "FHKST03010200"  # 분봉 조회 TR ID

# Domestic Stock - Orderbook
DOMESTIC_ORDERBOOK_URL = (
    "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn"
)
DOMESTIC_ORDERBOOK_TR = "FHKST01010200"  # 주식현재가호가상체결

# Domestic Stock - Time Daily Chart (same-day minute candles)
DOMESTIC_TIME_DAILY_CHART_URL = (
    "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice"
)
DOMESTIC_TIME_DAILY_CHART_TR = "FHKST03010230"  # 당일분봉 조회 TR ID

# Domestic Stock - Ranking APIs
MARKET_CAP_RANK_URL = "/uapi/domestic-stock/v1/ranking/market-cap"
MARKET_CAP_RANK_TR = "FHPST01740000"

FLUCTUATION_RANK_URL = "/uapi/domestic-stock/v1/ranking/fluctuation"
FLUCTUATION_RANK_TR = "FHPST01700000"

FOREIGN_BUYING_RANK_URL = "/uapi/domestic-stock/v1/quotations/foreign-institution-total"
FOREIGN_BUYING_RANK_TR = "FHPTJ04400000"

INVESTOR_TRADING_URL = "/uapi/domestic-stock/v1/quotations/inquire-investor"
INVESTOR_TRADING_TR = "FHKST01010900"

INVESTOR_TREND_ESTIMATE_URL = (
    "/uapi/domestic-stock/v1/quotations/investor-trend-estimate"
)
INVESTOR_TREND_ESTIMATE_TR = "HHPTJ04160200"

# Domestic Stock - Balance & Orders
DOMESTIC_ORDERABLE_CASH_URL = "/uapi/domestic-stock/v1/trading/inquire-psbl-order"
DOMESTIC_ORDERABLE_CASH_TR = "TTTC8908R"
DOMESTIC_BALANCE_URL = "/uapi/domestic-stock/v1/trading/inquire-balance"
DOMESTIC_BALANCE_TR = "TTTC8434R"  # 실전투자 주식잔고조회
DOMESTIC_BALANCE_TR_MOCK = "VTTC8434R"  # 모의투자 주식잔고조회

DOMESTIC_ORDER_URL = "/uapi/domestic-stock/v1/trading/order-cash"
DOMESTIC_ORDER_BUY_TR = "TTTC0012U"  # 실전투자 국내주식 매수주문
DOMESTIC_ORDER_BUY_TR_MOCK = "VTTC0012U"  # 모의투자 국내주식 매수주문
DOMESTIC_ORDER_SELL_TR = "TTTC0011U"  # 실전투자 국내주식 매도주문
DOMESTIC_ORDER_SELL_TR_MOCK = "VTTC0011U"  # 모의투자 국내주식 매도주문

DOMESTIC_ORDER_INQUIRY_URL = "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl"
DOMESTIC_ORDER_INQUIRY_TR = (
    "TTTC8036R"  # 국내주식 정정취소가능주문조회 (실전/모의 공통)
)

DOMESTIC_ORDER_CANCEL_URL = "/uapi/domestic-stock/v1/trading/order-rvsecncl"
DOMESTIC_ORDER_CANCEL_TR = "TTTC0013U"  # 실전투자 국내주식 정정취소주문
DOMESTIC_ORDER_CANCEL_TR_MOCK = "VTTC0013U"  # 모의투자 국내주식 정정취소주문

# Domestic Stock - Daily Order (execution history)
DOMESTIC_DAILY_ORDER_URL = "/uapi/domestic-stock/v1/trading/inquire-daily-ccld"
DOMESTIC_DAILY_ORDER_TR = "TTTC8001R"  # 실전투자 국내주식 체결조회
DOMESTIC_DAILY_ORDER_TR_MOCK = "VTTC8001R"  # 모의투자 국내주식 체결조회

# ============================================================================
# OVERSEAS STOCK CONSTANTS
# ============================================================================

# Overseas Stock - Price & Charts
OVERSEAS_DAILY_CHART_URL = "/uapi/overseas-price/v1/quotations/dailyprice"
OVERSEAS_DAILY_CHART_TR = "HHDFS76240000"  # 해외주식 기간별시세

OVERSEAS_PERIOD_CHART_URL = (
    "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice"
)
OVERSEAS_PERIOD_CHART_TR = "FHKST03030100"

OVERSEAS_MINUTE_CHART_URL = (
    "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
)
OVERSEAS_MINUTE_CHART_TR = "HHDFS76950200"

OVERSEAS_PRICE_URL = "/uapi/overseas-price/v1/quotations/price"
OVERSEAS_PRICE_TR = "HHDFS00000300"  # 해외주식 현재가 조회

# Overseas Stock - Ranking (hk 6510)
# 해외주식 상승률/하락률. Official sample
# examples_llm/overseas_stock/updown_rate/updown_rate.py (read 2026-11-25).
OVERSEAS_UPDOWN_RATE_URL = "/uapi/overseas-stock/v1/ranking/updown-rate"
OVERSEAS_UPDOWN_RATE_TR = "HHDFS76290000"
OVERSEAS_MOVER_RANKINGS = {
    "kis_overseas_price_fluct": (
        "/uapi/overseas-stock/v1/ranking/price-fluct",
        "HHDFS76260000",
    ),
    "kis_overseas_volume_surge": (
        "/uapi/overseas-stock/v1/ranking/volume-surge",
        "HHDFS76270000",
    ),
    "kis_overseas_new_highlow": (
        "/uapi/overseas-stock/v1/ranking/new-highlow",
        "HHDFS76300000",
    ),
    "kis_overseas_volume_power": (
        "/uapi/overseas-stock/v1/ranking/volume-power",
        "HHDFS76280000",
    ),
}

# News headlines (hk 6661 news shadow, read-only). Official samples read
# 2026-11-26: examples_llm/overseas_stock/brknews_title (FHKST01011801),
# examples_llm/overseas_stock/news_title (HHPSTH60100C1),
# examples_llm/domestic_stock/news_title (FHKST01011800).
OVERSEAS_BRKNEWS_TITLE_URL = "/uapi/overseas-price/v1/quotations/brknews-title"
OVERSEAS_BRKNEWS_TITLE_TR = "FHKST01011801"
OVERSEAS_NEWS_TITLE_URL = "/uapi/overseas-price/v1/quotations/news-title"
OVERSEAS_NEWS_TITLE_TR = "HHPSTH60100C1"
DOMESTIC_NEWS_TITLE_URL = "/uapi/domestic-stock/v1/quotations/news-title"
DOMESTIC_NEWS_TITLE_TR = "FHKST01011800"

# Overseas Stock - Balance & Orders
OVERSEAS_BALANCE_URL = "/uapi/overseas-stock/v1/trading/inquire-balance"
OVERSEAS_BALANCE_TR = "TTTS3012R"  # 실전투자 해외주식 잔고조회
OVERSEAS_BALANCE_TR_MOCK = "VTTS3012R"  # 모의투자 해외주식 잔고조회

OVERSEAS_MARGIN_URL = "/uapi/overseas-stock/v1/trading/foreign-margin"
OVERSEAS_MARGIN_TR = "TTTC2101R"  # 실전투자 해외증거금 통화별조회
OVERSEAS_MARGIN_TR_MOCK = "VTTS2101R"  # 모의투자 해외증거금 통화별조회

OVERSEAS_BUYABLE_AMOUNT_URL = "/uapi/overseas-stock/v1/trading/inquire-psamount"
OVERSEAS_BUYABLE_AMOUNT_TR = "TTTS3007R"  # 실전투자 해외주식 매수가능금액조회
OVERSEAS_BUYABLE_AMOUNT_TR_MOCK = "VTTS3007R"  # 모의투자 해외주식 매수가능금액조회

OVERSEAS_ORDER_URL = "/uapi/overseas-stock/v1/trading/order"
OVERSEAS_ORDER_BUY_TR = "TTTT1002U"  # 실전투자 해외주식 매수주문
OVERSEAS_ORDER_BUY_TR_MOCK = "VTTT1002U"  # 모의투자 해외주식 매수주문
OVERSEAS_ORDER_SELL_TR = "TTTT1006U"  # 실전투자 해외주식 매도주문
OVERSEAS_ORDER_SELL_TR_MOCK = "VTTT1006U"  # 모의투자 해외주식 매도주문(US 제외)
OVERSEAS_ORDER_SELL_TR_MOCK_US = "VTTT1001U"  # 모의투자 미국 해외주식 매도주문

OVERSEAS_ORDER_INQUIRY_URL = "/uapi/overseas-stock/v1/trading/inquire-nccs"
OVERSEAS_ORDER_INQUIRY_TR = "TTTS3018R"  # 해외주식 미체결내역 조회

OVERSEAS_ORDER_CANCEL_URL = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
OVERSEAS_ORDER_CANCEL_TR = "TTTT1004U"  # 실전투자 해외주식 정정취소주문
OVERSEAS_ORDER_CANCEL_TR_MOCK = "VTTT1004U"  # 모의투자 해외주식 정정취소주문

# Overseas Stock - Daily Order (execution history)
OVERSEAS_DAILY_ORDER_URL = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
OVERSEAS_DAILY_ORDER_TR = "TTTS3035R"  # 실전투자 해외주식 체결조회
OVERSEAS_DAILY_ORDER_TR_MOCK = "VTTS3035R"  # 모의투자 해외주식 체결조회

# ============================================================================
# MARGIN & INTEGRATED MARGIN
# ============================================================================

INTEGRATED_MARGIN_URL = "/uapi/domestic-stock/v1/trading/intgr-margin"
INTEGRATED_MARGIN_TR = "TTTC0869R"  # 실전투자 통합증거금 조회
INTEGRATED_MARGIN_TR_MOCK = "VTTC0869R"  # 모의투자 통합증거금 조회

# ============================================================================
# EXCHANGE CODE MAPPINGS
# ============================================================================

# Overseas exchange codes (for API calls)
OVERSEAS_US_EXCHANGE_CODES = frozenset({"NASD", "NYSE", "AMEX"})

OVERSEAS_EXCHANGE_MAP = {
    "NASD": "NAS",  # 나스닥
    "NYSE": "NYS",  # 뉴욕
    "AMEX": "AMS",  # 아멕스
}

# Full exchange names (for display)
OVERSEAS_EXCHANGE_NAMES = {
    "NASD": "나스닥",
    "NYSE": "뉴욕",
    "AMEX": "아멕스",
    "SEHK": "홍콩",
    "SHAA": "중국상해",
    "SZAA": "중국심천",
    "TKSE": "일본",
    "HASE": "베트남하노이",
    "VNSE": "베트남호치민",
}

# Currency codes
OVERSEAS_CURRENCIES = {
    "USD": "미국 달러",
    "HKD": "홍콩 달러",
    "CNY": "위안화",
    "JPY": "엔화",
    "VND": "베트남 동",
}

# ============================================================================
# MARKET CODES
# ============================================================================

# Domestic market codes
DOMESTIC_MARKET_CODES = {
    "K": "코스피",
    "Q": "코스닥",
    "J": "통합(주식+ETF/ETN)",  # 기본값
    "UN": "통합(주식만, ETF/ETN 제외)",
}

# ============================================================================
# API RESPONSE CODES
# ============================================================================

# Error codes
ERROR_TOKEN_EXPIRED = "EGW00123"  # 토큰 만료
ERROR_TOKEN_INVALID = "EGW00121"  # 유효하지 않은 토큰
TOKEN_EXPIRED_CODES = frozenset({ERROR_TOKEN_EXPIRED, ERROR_TOKEN_INVALID})
ERROR_QUANTITY_EXCEEDED = "APBK0400"  # 주문 가능한 수량 초과

# Success code
SUCCESS_CODE = "0"

# ============================================================================
# TIMEOUT & RETRY SETTINGS
# ============================================================================

DEFAULT_TIMEOUT = 5  # seconds
CHART_REQUEST_TIMEOUT = 10  # seconds (for chart data requests)

# Pagination settings
MAX_PAGES = 10  # Maximum number of pages to fetch for continuous queries
PAGE_DELAY = 0.1  # Delay between page requests in seconds

# Token refresh retry settings
MAX_TOKEN_RETRIES = 2
TOKEN_RETRY_DELAY = 0.5  # seconds

# ============================================================================
# DATA CONSTANTS
# ============================================================================

# Default values for data fetching
DEFAULT_CHART_DAYS = 200  # Number of days to fetch for charts
DEFAULT_CANDLES = 200  # Number of candles to fetch
DEFAULT_PER_CALL_DAYS = 150  # Days to fetch per API call for charts
MAX_CHART_ITERATIONS = 5  # Maximum iterations for fetching charts

# Chart periods
CHART_PERIOD_DAY = "D"  # 일봉
CHART_PERIOD_WEEK = "W"  # 주봉
CHART_PERIOD_MONTH = "M"  # 월봉

# Chart time units (minutes)
CHART_TIME_UNIT_1MIN = "01"  # 1분봉
CHART_TIME_UNIT_3MIN = "03"  # 3분봉
CHART_TIME_UNIT_5MIN = "05"  # 5분봉
CHART_TIME_UNIT_10MIN = "10"  # 10분봉
CHART_TIME_UNIT_15MIN = "15"  # 15분봉
CHART_TIME_UNIT_30MIN = "30"  # 30분봉
CHART_TIME_UNIT_45MIN = "45"  # 45분봉
CHART_TIME_UNIT_60MIN = "60"  # 60분봉

# Price adjustment
PRICE_ADJUSTED = "0"  # 수정주가
PRICE_ORIGINAL = "1"  # 원본주가

# ============================================================================
# DATA FRAME COLUMNS
# ============================================================================

# Columns for daily chart DataFrame
DAY_FRAME_COLUMNS = ["date", "open", "high", "low", "close", "volume", "value"]

# Required fields for daily itemchartprice validation
DAILY_ITEMCHARTPRICE_REQUIRED_FIELDS = {
    "stck_bsop_date",
    "stck_oprc",
    "stck_hgpr",
    "stck_lwpr",
    "stck_clpr",
    "acml_vol",
    "acml_tr_pbmn",
}

# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def get_exchange_code_3digit(exchange_code: str) -> str:
    """Convert 4-digit exchange code to 3-digit code for API calls.

    Args:
        exchange_code: 4-digit code (e.g., "NASD", "NYSE", "AMEX")

    Returns:
        3-digit code (e.g., "NAS", "NYS", "AMS")
    """
    return OVERSEAS_EXCHANGE_MAP.get(exchange_code, exchange_code[:3])


def get_mock_tr_id(tr_id: str, is_mock: bool) -> str:
    """Get mock TR ID if is_mock is True, otherwise return original TR ID.

    Args:
        tr_id: Original TR ID (real trading)
        is_mock: True for mock trading, False for real trading

    Returns:
        Appropriate TR ID for the mode
    """
    # Mock TR IDs follow pattern: T -> V for most cases
    if is_mock and tr_id.startswith("TTT"):
        return tr_id.replace("TTT", "VTT", 1)
    return tr_id


# Transient (retryable) KIS API error codes
# SYDB0050: "조회이후에 자료가 변경되었습니다.(다시 조회하세요)" — DB race condition
RETRYABLE_MSG_CODES: frozenset[str] = frozenset({"SYDB0050"})
RETRYABLE_MAX_ATTEMPTS: int = 3
RETRYABLE_BASE_DELAY: float = 0.3  # seconds, applied before each retry
