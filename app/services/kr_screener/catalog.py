"""KR screener metric definitions and versioned preset thresholds (hk 8614)."""

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

Status = Literal["available", "partial", "unavailable"]
Value = Decimal | str | bool
Operator = Literal[">", ">=", "<", "<=", "eq"]


@dataclass(frozen=True)
class Metric:
    status: Status
    source: str
    definition: str


_UNIVERSE = "kr_symbol_universe"
_OFFICIAL = "krx_official_daily"
_VALUATION = "market_valuation_snapshots (naver_finance)"
_BARS = "kr_candles_1d (KRX) / krx_official_daily"
_FLOW = "investor_flow_snapshots (naver_finance)"
_DART = "financial_fundamentals_snapshots (dart)"
_XBRL = f"{_DART}.raw_payload.income_statement"


METRICS: dict[str, Metric] = {
    "country": Metric("available", _UNIVERSE, "KR 활성 STOCK 모집단."),
    "exchange": Metric("available", f"{_UNIVERSE}.exchange", "KOSPI 또는 KOSDAQ."),
    "sector": Metric(
        "partial",
        f"{_UNIVERSE}.sector_id → symbol_sectors.name_kr",
        "네이버 업종 분류. 퀀터스 분류와 다를 수 있다.",
    ),
    "market_cap": Metric(
        "available", f"{_OFFICIAL}.market_cap", "해당 세션 KRX 원 단위 시가총액."
    ),
    "price": Metric(
        "partial",
        f"{_OFFICIAL}.close_price / {_BARS}.close",
        "공식 종가 우선, 정산된 일봉 대체. 장중 현재가와 다르다.",
    ),
    "amount": Metric(
        "available", f"{_OFFICIAL}.trade_value", "해당 세션 공식 거래대금 ÷ 1억."
    ),
    "shares": Metric(
        "available", f"{_OFFICIAL}.listed_shares", "해당 세션 공식 상장주식수."
    ),
    "per": Metric(
        "partial",
        f"{_VALUATION}.per",
        "최신 관측 네이버 PER. 퀀터스 이익 기간과 적자 처리 방식은 미확인.",
    ),
    "pbr": Metric(
        "partial", f"{_VALUATION}.pbr", "최신 관측 네이버 PBR. 장부가 기준 차이 가능."
    ),
    "dividend_yield": Metric(
        "partial",
        f"{_VALUATION}.dividend_yield",
        "네이버 배당수익률 %, 배당 기준 기간 차이 가능.",
    ),
    "roe": Metric(
        "partial",
        f"{_VALUATION}.roe / fnguide_snapshots + fnguide_values",
        "네이버 ROE 우선. 없으면 FnGuide 최근 회계연도 지배순이익 ÷ 기초·기말 평균 지배자본 × 100. 퀀터스 기간 차이 가능.",
    ),
    "turnover": Metric(
        "partial",
        f"{_BARS}.close, volume / {_OFFICIAL}.market_cap",
        "20세션 평균 종가×거래량 ÷ 공식 시가총액 × 100.",
    ),
    "frgn_net": Metric(
        "partial",
        f"{_FLOW}.foreign_net × 동일 수급 스냅샷 종가",
        "최근 가용 수급일 순매수 주식수 × 같은 수급 스냅샷 종가. 실제 대금과 차이 가능.",
    ),
    "inst_net": Metric(
        "partial",
        f"{_FLOW}.institution_net × 동일 수급 스냅샷 종가",
        "최근 가용 수급일 순매수 주식수 × 같은 수급 스냅샷 종가. 실제 대금과 차이 가능.",
    ),
    "indv_net": Metric(
        "partial",
        f"{_FLOW}.individual_net × 동일 수급 스냅샷 종가",
        "개인 순매수 주식수는 잔차 추정일 수 있고 대금은 종가로 근사한다.",
    ),
    "frgn_net_vol": Metric(
        "available", f"{_FLOW}.foreign_net", "최근 가용 수급일 순매수 주식수."
    ),
    "inst_net_vol": Metric(
        "available", f"{_FLOW}.institution_net", "최근 가용 수급일 순매수 주식수."
    ),
    "ret_1d": Metric(
        "partial", _BARS, "직전 1세션 대비 종가 수익률 %. 수정주가 정의는 미확인."
    ),
    "w52_pos": Metric(
        "partial",
        f"{_BARS}.close",
        "최근 252세션의 종가 범위 안 현재 종가 위치 (백분율).",
    ),
    "rs_rank": Metric(
        "partial",
        _BARS,
        "KR 비교 가능 종목의 200세션 종가 수익률 백분위. 벤치마크와 기간은 추정.",
    ),
    "rsi": Metric(
        "partial",
        f"{_BARS}.close",
        "AT 기술지표의 Wilder RSI(14). Quantus 시드 정의 미확인.",
    ),
    "disparity": Metric(
        "partial", f"{_BARS}.close", "종가 ÷ 20세션 평균 종가 × 100. 기간 추정."
    ),
    "boll_pctb": Metric(
        "partial",
        f"{_BARS}.close",
        "(종가−하단)/(상단−하단), AT 볼린저 20세션·2표준편차. 기간과 단위 추정.",
    ),
    "vol_ratio": Metric(
        "partial", f"{_BARS}.volume", "당일 거래량 ÷ 직전 20세션 평균. 기준 창 추정."
    ),
    "vol": Metric(
        "partial",
        f"{_BARS}.close",
        "252개 일간 수익률의 표본 표준편차 (백분율).",
    ),
    "vol_60": Metric(
        "partial",
        f"{_BARS}.close",
        "60개 일간 수익률의 표본 표준편차 (백분율).",
    ),
    "sig_ma_aligned": Metric(
        "partial",
        f"{_BARS}.close",
        "종가 > SMA5 > SMA20 > SMA60 > SMA120. Quantus 프리셋 문구 기반.",
    ),
    "sig_high52": Metric(
        "partial",
        f"{_BARS}.high",
        "당일 고가가 직전 252세션 최고가를 넘는다. Quantus 창과 비교 기준 추정.",
    ),
    "div_streak_years": Metric(
        "partial",
        f"{_DART}.dividend_per_share",
        "연속 양수 연간 DPS. 지급일 연도가 아닌 회계연도 기준이며 저장 창 한계가 있다. 10년 충족을 증명할 수 없는 잘린 창은 결측.",
    ),
    "dps": Metric(
        "partial",
        f"{_DART}.dividend_per_share",
        "최근 공시 회계연도 주당 현금배당. 수정주식수 미반영.",
    ),
    "dividend_ttm": Metric(
        "unavailable",
        "지급일이 있는 주당 배당 내역",
        "연간 DPS만으로 지급일 기준 후행 12개월을 복원할 수 없다.",
    ),
    "div_growth_yoy": Metric(
        "partial",
        f"{_DART}.dividend_per_share",
        "인접 회계연도 DPS 증감률 %. 지급일 기준 차이 가능.",
    ),
    "gp_growth": Metric(
        "partial",
        f"{_DART}.gross_profit",
        "인접 회계연도 매출총이익 증감률 %. Quantus 기간 추정.",
    ),
    "gross_margin": Metric(
        "partial",
        f"{_DART}.gross_profit / revenue",
        "최근 공시 회계연도 매출총이익률 %. TTM과 다를 수 있다.",
    ),
    "net_margin": Metric(
        "partial",
        f"{_DART}.net_income / revenue",
        "최근 공시 회계연도 순이익률 %. TTM과 다를 수 있다.",
    ),
    "revenue": Metric(
        "partial",
        f"{_DART}.revenue",
        "최근 공시 회계연도 매출 ÷ 1억. Quantus 기간 추정.",
    ),
    "gross_profit_abs": Metric(
        "partial",
        f"{_DART}.gross_profit",
        "최근 공시 회계연도 매출총이익 ÷ 1억. Quantus 기간 추정.",
    ),
    "net_income_abs": Metric(
        "partial",
        f"{_DART}.net_income",
        "최근 공시 회계연도 순이익 ÷ 1억. 지배주주 기준은 미확인.",
    ),
    "eps_growth": Metric(
        "partial",
        _XBRL,
        "인접 회계연도의 기본 EPS 증감률 %. 양수 기저만 사용하며 Quantus 기간 추정.",
    ),
    "eps_growth_qoq": Metric(
        "partial",
        _XBRL,
        "최신 지원 분기(Q1–Q3)의 기본 EPS 당기(thstrm_amount) 전분기 증감률 %. 연간 EPS가 복제된 Q4는 제외하고 양수 기저만 사용.",
    ),
    "eps_growth_4q": Metric(
        "partial",
        _XBRL,
        "최신 지원 분기(Q1–Q3)의 기본 EPS 전년 동분기 증감률 %. Quantus 비교 정의 추정.",
    ),
    "operating_margin": Metric(
        "partial", _XBRL, "최근 공시 회계연도 영업이익 ÷ 매출 × 100."
    ),
    "op_income": Metric("partial", _XBRL, "최근 공시 회계연도 영업이익 ÷ 1억."),
    "debt_ratio": Metric(
        "partial", _XBRL, "최근 공시 회계연도 부채총계 ÷ 양수 자본총계 × 100."
    ),
    "current_ratio": Metric(
        "partial", _XBRL, "최근 공시 회계연도 유동자산 ÷ 유동부채 × 100."
    ),
    "total_asset": Metric("partial", _XBRL, "최근 공시 회계연도 자산총계 ÷ 1억."),
    "total_equity_abs": Metric("partial", _XBRL, "최근 공시 회계연도 자본총계 ÷ 1억."),
    "total_liab": Metric("partial", _XBRL, "최근 공시 회계연도 부채총계 ÷ 1억."),
    "op_cashflow": Metric(
        "partial", _XBRL, "최근 공시 회계연도 영업활동현금흐름 ÷ 1억."
    ),
    "roa": Metric(
        "partial",
        _XBRL,
        "최근 공시 회계연도 순이익 ÷ 기말자산 × 100. 평균자산 사용 여부 미확인.",
    ),
    "gpa": Metric("partial", _XBRL, "최근 공시 회계연도 매출총이익 ÷ 기말자산 × 100."),
    "asset_turnover": Metric("partial", _XBRL, "최근 공시 회계연도 매출 ÷ 기말자산."),
    "accruals": Metric(
        "partial", _XBRL, "최근 공시 회계연도 (순이익−영업현금흐름) ÷ 기말자산."
    ),
    "equity_growth": Metric("partial", _XBRL, "인접 회계연도 자본총계 증감률 %."),
    "asset_growth": Metric("partial", _XBRL, "인접 회계연도 자산총계 증감률 %."),
    "cash_growth_yoy": Metric(
        "partial", _XBRL, "인접 회계연도 현금및현금성자산 증감률 %."
    ),
    "asset_growth_qoq": Metric("partial", _XBRL, "인접 분기의 자산총계 증감률 %."),
    "equity_growth_qoq": Metric("partial", _XBRL, "인접 분기의 자본총계 증감률 %."),
    "cash_growth_qoq": Metric(
        "partial", _XBRL, "인접 분기의 현금및현금성자산 증감률 %."
    ),
}

for _window in (5, 20, 50, 100, 200):
    METRICS[f"rs_{_window}"] = Metric(
        "partial",
        _BARS,
        f"{_window}세션 종가 수익률(소수). 시장 대비 초과수익 여부가 공개되지 않아 절대수익률을 사용한다.",
    )
for _key, _divisor in {
    "psr": "revenue",
    "pcr": "op_cashflow",
    "pgpr": "gross_profit_abs",
    "por": "op_income",
}.items():
    METRICS[_key] = Metric(
        "partial",
        f"{_OFFICIAL}.market_cap / {_DART}",
        f"공식 시가총액 ÷ 최근 공시 회계연도 {_divisor}(원). 양수 분모만 사용.",
    )
for _key, _base in {
    "per_rev": "per",
    "psr_rev": "psr",
    "pcr_rev": "pcr",
    "pgpr_rev": "pgpr",
    "por_rev": "por",
}.items():
    METRICS[_key] = Metric(
        "partial", _base, "양수 배수의 역수. 원 지표의 기간·출처 한계가 이어진다."
    )

for _key in (
    "value_grade",
    "growth_grade",
    "profit_grade",
    "quality_grade",
    "momentum_grade",
):
    METRICS[_key] = Metric(
        "unavailable",
        "KR 등급 산식과 기준 자료 (hk 8615)",
        "정량 등급 경계와 모집단 필요.",
    )

for _key, _required in {
    "ev_ebitda": "총차입금·현금·우선주 등 기업가치 및 일관된 EBITDA",
    "fcf_yield": "현금흐름표의 비교 가능한 유형·무형자산 취득액과 FCF 정의",
    "roic": "세후 영업이익과 투하자본 구성 계정 및 기간",
    "reserve_ratio": "자본잉여금·이익잉여금·자본금의 표준화",
    "earnings_vol": "이익 분모, 표본 기간과 일관된 분기 자료",
    "gpa_growth": "GPA 산식과 비교 기간",
    "accruals_growth": "발생액 단위와 연간 비교 정의",
    "accruals_accel": "발생액 변화의 연간 가속도 정의",
    "net_debt_ratio": "총차입금 구성과 순부채 계산 기준",
    "beta": "PIT 벤치마크 수익률, 기간과 정렬 정의",
    "beta_60": "PIT 벤치마크 수익률과 세션 정렬 정의",
    "sig_rsi_rebound": "RSI 반등 임계값과 적용 기간",
    "sig_cup": "컵 패턴의 고점·저점·길이 판정식",
    "sig_macd_cross": "MACD 파라미터와 교차 방향·시점",
    "sig_disp_revert": "이격도 산식, 회귀 기준과 방향",
    "sig_boll_breakout": "볼린저 돌파 방향·창과 신호 지속 기준",
    "sig_vcp": "변동성 수축 횟수·형태·거래량 조건",
    "evebitda_rev": "EV/EBITDA 계산에 필요한 기업가치·EBITDA",
    "roic_rev": "ROIC 계산에 필요한 순영업이익·투하자본 및 변환 정의",
    "gpic_rev": "GPIC 분모 및 변환 정의",
    "ic": "투하자본의 구성 계정과 정의",
    "abs_beta": "PIT 벤치마크와 기간 기반 beta",
    "asset_turnover_ttm": "연속 4분기 이산 매출과 TTM 자산 분모 정의",
    "abs_beta_60": "PIT 벤치마크와 세션 정렬 기반 beta_60",
    "gp_growth_qoq": "누적치에서 분리한 동일 연결 범위의 분기 매출총이익",
    "gpa_growth_qoq": "이산 분기 매출총이익과 분기 GPA 산식",
    "borrowing_growth_yoy": "차입금 구성 계정의 표준화와 동기간 비교",
    "borrowing_growth_qoq": "연속 분기 단기·장기 차입금 표준화",
    "div_growth_qoq": "지급일 기준 분기 주당 배당 자료",
    "accruals_growth_1q": "이산 분기 현금흐름과 발생액 분모 정의",
    "accruals_growth_4q": "동일 범위 분기 현금흐름·발생액과 비교 정의",
    "accruals_accel_qoq": "연속 이산 분기 발생액과 가속도 정의",
    "asset_turnover_diff": "회전율의 비교 기간과 시점 자산 분모 정의",
    "ebitda_abs": "영업이익과 표준화한 감가·무형자산상각비",
    "fcf_abs": "영업현금흐름과 표준화한 자본적지출",
    "capex": "유형·무형자산 취득 범위와 현금흐름표 계정 표준화",
    "rnd": "연구개발비 주석 및 비용·자산화 구분",
    "ad_exp": "광고선전비 주석 또는 표준 계정",
    "labor": "인건비 주석 및 포함 범위",
    "sga": "판관비 합계의 표준 계정과 연결 범위",
}.items():
    METRICS[_key] = Metric(
        "unavailable",
        _required,
        "정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다.",
    )

_FNGUIDE = "fnguide_snapshots + fnguide_values"
_PROVIDER = "invest_kr_fundamentals_snapshots (tvscreener_kr)"
for _key, (_source, _definition) in {
    "per": (
        f"{_OFFICIAL} / {_FNGUIDE} / {_VALUATION}",
        "시가총액 ÷ TTM 지배순이익 우선, 네이버 PER 대체.",
    ),
    "pbr": (
        f"{_OFFICIAL} / {_FNGUIDE} / {_VALUATION}",
        "시가총액 ÷ 최근 지배자본 우선, 네이버 PBR 대체.",
    ),
    "dividend_yield": (
        _VALUATION,
        "최신 네이버 배당수익률 소수를 백분율로 변환. 배당 기준 기간 차이 가능.",
    ),
    "roe": (
        f"{_FNGUIDE} / {_VALUATION}",
        "TTM 지배순이익 ÷ 최근 지배자본 × 100 우선. 연간 ROE 대체 가능.",
    ),
    "eps_growth": (
        f"{_FNGUIDE} / {_DART} / {_PROVIDER}",
        "인접 연간 EPS 성장률 %. 기본 또는 희석 EPS 출처 차이 가능.",
    ),
    "eps_growth_qoq": (
        f"{_DART} / {_PROVIDER}",
        "이산 분기 EPS 전분기 성장률 %. 기본 또는 희석 EPS 출처 차이 가능.",
    ),
    "gp_growth": (
        f"{_FNGUIDE} / {_DART}",
        "FnGuide 인접 회계연도 매출총이익 성장률 %. DART 대체.",
    ),
    "div_streak_years": (
        f"{_DART} / {_PROVIDER}",
        "연속 배당 지급 연수. 회계연도와 지급 관측 차이 가능.",
    ),
    "dps": (f"{_FNGUIDE} / {_DART}", "최근 실적 회계연도 주당 현금 배당 (원)."),
    "div_growth_yoy": (f"{_FNGUIDE} / {_DART}", "인접 회계연도 DPS 증감률 %."),
    "gross_margin": (
        f"{_FNGUIDE} / {_DART}",
        "TTM 매출총이익률 % 우선. 퀀터스의 단분기 수치와 기간 차이.",
    ),
    "operating_margin": (
        f"{_FNGUIDE} / {_DART}",
        "TTM 영업이익률 % 우선. 퀀터스의 단분기 수치와 기간 차이.",
    ),
    "net_margin": (f"{_FNGUIDE} / {_DART}", "TTM 지배순이익률 % 우선."),
    "revenue": (f"{_FNGUIDE} / {_DART}", "TTM 매출 우선 (억원)."),
    "gross_profit_abs": (f"{_FNGUIDE} / {_DART}", "TTM 매출총이익 우선 (억원)."),
    "net_income_abs": (f"{_FNGUIDE} / {_DART}", "TTM 지배순이익 우선 (억원)."),
    "op_income": (f"{_FNGUIDE} / {_DART}", "TTM 영업이익 우선 (억원)."),
    "op_cashflow": (
        f"{_FNGUIDE} / {_DART}",
        "TTM 영업활동 현금흐름 우선 (억원). 동기 누적치 필요.",
    ),
    "debt_ratio": (f"{_FNGUIDE} / {_DART}", "최신 부채총계 ÷ 지배자본 × 100 우선."),
    "current_ratio": (f"{_FNGUIDE} / {_DART}", "최신 유동자산 ÷ 유동부채 × 100 우선."),
    "roa": (f"{_FNGUIDE} / {_DART}", "TTM 지배순이익 ÷ 기말자산 × 100 우선."),
    "gpa": (f"{_FNGUIDE} / {_DART}", "TTM 매출총이익 ÷ 기말자산 × 100 우선."),
    "asset_turnover": (f"{_FNGUIDE} / {_DART}", "TTM 매출 ÷ 기말자산 × 100 우선."),
    "asset_turnover_ttm": (_FNGUIDE, "TTM 매출 ÷ 최신 자산총계 × 100."),
    "accruals": (
        f"{_FNGUIDE} / {_DART}",
        "동일 기간 지배순이익−영업현금흐름 ÷ 최신 자산. 연결 범위 및 퀀터스 발생액 정의 차이 가능.",
    ),
    "ic": (
        _FNGUIDE,
        "최신 지배자본 + 명시된 단기·장기 차입금, 사채, 유동성장기부채 − 현금 (억원). 모든 구성 항목 필요.",
    ),
    "roic": (
        _FNGUIDE,
        "유효세율 조정 TTM 영업이익 ÷ 기말 투하자본 × 100. 퀀터스 산식 차이 가능.",
    ),
    "roic_rev": (_FNGUIDE, "양수 ROIC 백분율 수치의 역수."),
    "fcf_abs": (_FNGUIDE, "Invest GRP_CD=4 실적 잉여현금흐름 (억원)."),
    "capex": (_FNGUIDE, "Invest GRP_CD=4 실적 CAPEX (억원)."),
    "fcf_yield": (
        f"{_FNGUIDE} / {_OFFICIAL}",
        "Invest 실적 FCF ÷ 시가총액 × 100. FnGuide 기간과 TTM 정의 차이 가능.",
    ),
    "ebitda_abs": (_FNGUIDE, "Invest GRP_CD=3 EBITDA (억원)."),
    "ev_ebitda": (_FNGUIDE, "Invest 실적 스냅샷 EV/EBITDA. 기준 가격 시점 차이 가능."),
    "evebitda_rev": (_FNGUIDE, "양수 FnGuide EV/EBITDA의 역수."),
}.items():
    METRICS[_key] = Metric("partial", _source, _definition)

for _key in (
    "total_asset",
    "total_equity_abs",
    "total_liab",
    "equity_growth",
    "asset_growth",
    "cash_growth_yoy",
):
    METRICS[_key] = replace(METRICS[_key], source=f"{_FNGUIDE} / {_DART}")
for _key in ("psr", "pcr", "pgpr", "por"):
    METRICS[_key] = replace(
        METRICS[_key],
        source=f"{_OFFICIAL} / {_FNGUIDE} / {_DART}",
        definition="공식 시가총액 ÷ 양수 TTM 재무 항목 우선, DART 연간 값 대체.",
    )


@dataclass(frozen=True)
class Filter:
    metric: str
    op: Operator
    value: Value


@dataclass(frozen=True)
class Preset:
    id: str
    filters: tuple[Filter, ...]
    sort_metric: str = "market_cap"
    descending: bool = True
    version: int = 2
    sort_basis: Literal["quantus_capture", "inferred", "toss_capture"] = (
        "quantus_capture"
    )
    family: Literal["quantus", "toss_v1"] = "quantus"

    @property
    def metrics(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys([*(rule.metric for rule in self.filters), self.sort_metric])
        )


PRESETS = {
    preset.id: preset
    for preset in (
        Preset(
            "low_per_high_roe",
            (
                Filter("per", ">", Decimal("0")),
                Filter("per", "<", Decimal("10")),
                Filter("roe", ">", Decimal("15")),
            ),
        ),
        Preset(
            "high_dividend",
            (
                Filter("dividend_yield", ">", Decimal("3")),
                Filter("per", ">", Decimal("0")),
                Filter("debt_ratio", "<", Decimal("200")),
            ),
        ),
        Preset(
            "dividend_10y_streak",
            (Filter("div_streak_years", ">=", Decimal("10")),),
        ),
        Preset(
            "growth_stocks",
            (
                Filter("eps_growth", ">", Decimal("20")),
                Filter("gp_growth", ">", Decimal("20")),
                Filter("operating_margin", ">", Decimal("5")),
            ),
        ),
        Preset(
            "low_pbr_improving",
            (
                Filter("pbr", "<", Decimal("1.0")),
                Filter("roe", ">", Decimal("5")),
                Filter("eps_growth", ">", Decimal("0")),
            ),
        ),
        Preset(
            "momentum_large_cap",
            (
                Filter("market_cap", ">", Decimal("1000000000000")),
                Filter("rs_50", ">", Decimal("0")),
                Filter("rs_20", ">", Decimal("0")),
            ),
        ),
        Preset(
            "quality_growth",
            (
                Filter("roe", ">", Decimal("12")),
                Filter("operating_margin", ">", Decimal("10")),
                Filter("eps_growth", ">", Decimal("10")),
                Filter("debt_ratio", "<", Decimal("150")),
            ),
        ),
        Preset(
            "deep_value",
            (
                Filter("per", ">", Decimal("0")),
                Filter("per", "<", Decimal("5")),
                Filter("pbr", "<", Decimal("0.7")),
                Filter("debt_ratio", "<", Decimal("100")),
            ),
        ),
        Preset(
            "cash_rich",
            (
                Filter("current_ratio", ">", Decimal("200")),
                Filter("debt_ratio", "<", Decimal("50")),
                Filter("market_cap", ">", Decimal("100000000000")),
            ),
        ),
        Preset(
            "turnaround",
            (
                Filter("pbr", "<", Decimal("1.0")),
                Filter("eps_growth", ">", Decimal("10")),
                Filter("gp_growth", ">", Decimal("20")),
            ),
        ),
        Preset(
            "frgn_buying_momentum",
            (
                Filter("frgn_net", ">", Decimal("0")),
                Filter("rs_20", ">", Decimal("0")),
                Filter("rs_50", ">", Decimal("0")),
            ),
        ),
        Preset(
            "high_roic_low_accruals",
            (
                Filter("roic", ">", Decimal("15")),
                Filter("accruals", "<", Decimal("0")),
                Filter("operating_margin", ">", Decimal("5")),
            ),
        ),
        Preset(
            "grade_quality_value",
            (
                Filter("value_grade", ">=", Decimal("70")),
                Filter("quality_grade", ">=", Decimal("70")),
            ),
        ),
        Preset(
            "grade_garp",
            (
                Filter("value_grade", ">=", Decimal("50")),
                Filter("growth_grade", ">=", Decimal("50")),
            ),
        ),
        Preset(
            "grade_quality_growth",
            (
                Filter("profit_grade", ">=", Decimal("70")),
                Filter("growth_grade", ">=", Decimal("70")),
            ),
        ),
        Preset(
            "grade_momentum_leader",
            (
                Filter("momentum_grade", ">=", Decimal("70")),
                Filter("quality_grade", ">=", Decimal("50")),
            ),
        ),
        Preset(
            "oneil_canslim",
            (
                Filter("eps_growth_qoq", ">=", Decimal("25")),
                Filter("eps_growth", ">=", Decimal("25")),
                Filter("w52_pos", ">=", Decimal("85")),
                Filter("rs_rank", ">=", Decimal("80")),
            ),
        ),
        Preset(
            "minervini_trend",
            (
                Filter("sig_ma_aligned", "eq", True),
                Filter("w52_pos", ">=", Decimal("70")),
                Filter("rs_rank", ">=", Decimal("70")),
            ),
        ),
    )
}


# Toss capture thresholds use ratios. Screener percentage metrics use percentage
# points; integer windows, ranks and valuation multiples have their original unit.
METRICS.update(
    {
        "toss_per": Metric(
            "partial",
            f"{_VALUATION} / {_PROVIDER}",
            "네이버 PER 우선, TradingView 대체.",
        ),
        "toss_pbr": Metric(
            "partial",
            f"{_VALUATION} / {_PROVIDER}",
            "네이버 PBR 우선, TradingView 대체.",
        ),
        "toss_dividend_yield": Metric(
            "partial",
            f"{_VALUATION} / {_PROVIDER}",
            "네이버 배당수익률 % 우선, TradingView 대체.",
        ),
        "roe_ttm": Metric(
            "partial", _PROVIDER, "공급사 TTM ROE %. 공급사 FY 대체 가능."
        ),
        "gross_margin_ttm": Metric(
            "partial",
            f"{_FNGUIDE} / {_PROVIDER}",
            "동일 기간의 TTM 매출총이익 ÷ 매출 × 100. TradingView 대체.",
        ),
        "payout_ratio": Metric(
            "partial",
            f"{_PROVIDER} / {_FNGUIDE}",
            "TradingView 배당성향 % 우선. 공급사 또는 FnGuide FY 대체 가능.",
        ),
        "div_growth_streak_years": Metric(
            "partial", _PROVIDER, "연속 배당 증액 연수. 공급사 정의 차이 가능."
        ),
        "revenue_cagr_3y_ttm": Metric(
            "unavailable",
            "3년 전 동분기 기준 TTM 매출",
            "연간 매출을 분기 종료 TTM의 대용으로 쓰지 않는다.",
        ),
        "income_cagr_3y_ttm": Metric(
            "unavailable",
            "3년 전 동분기 기준 TTM 순이익",
            "3년 양 끝점의 비교 가능한 TTM 순이익 필요.",
        ),
        "income_growth_streak_ttm": Metric(
            "unavailable",
            "직전 3회 성장 비교가 가능한 같은 기준 TTM 순이익 이력",
            "연간 순이익은 TTM 연속 증가의 대용이 아니다.",
        ),
        "income_growth_q": Metric(
            "unavailable",
            "최신 및 전년 동기 이산 분기 순이익",
            "누적 순이익 증감률은 이산 분기 증감률을 대체할 수 없다.",
        ),
        "ret_5d": Metric(
            "partial", _BARS, "5세션 전 대비 종가 수익률 %. 시간·거래소 기준 차이 가능."
        ),
        "up_streak_days": Metric(
            "partial", _BARS, "현재부터 종가가 연속으로 오른 KRX 세션 수."
        ),
        "week_high_age": Metric(
            "partial",
            _BARS,
            "252세션 장중 고가 최고점의 최근 발생 이후 지난 KRX 세션 수.",
        ),
        "frgn_net_delta": Metric(
            "partial", _FLOW, "당일−직전 KRX 세션 외국인 순매수 주식수. 두 관측 필수."
        ),
        "inst_net_delta": Metric(
            "partial", _FLOW, "당일−직전 KRX 세션 기관 순매수 주식수. 두 관측 필수."
        ),
    }
)


def _toss(
    capture_id: int,
    sort: str,
    *rules: tuple[str, Operator, str],
    descending: bool = True,
) -> Preset:
    return Preset(
        f"toss_{capture_id}",
        tuple(Filter(key, op, Decimal(value)) for key, op, value in rules),
        sort,
        descending,
        version=1,
        sort_basis="toss_capture",
        family="toss_v1",
    )


PRESETS.update(
    {
        p.id: p
        for p in (
            _toss(2, "ret_5d", ("ret_5d", ">=", "0"), ("up_streak_days", ">=", "5")),
            _toss(
                4,
                "revenue_cagr_3y_ttm",
                ("revenue_cagr_3y_ttm", ">=", "10"),
                ("toss_per", ">=", "0"),
                ("toss_per", "<=", "20"),
                ("income_cagr_3y_ttm", ">=", "20"),
            ),
            _toss(
                6,
                "toss_pbr",
                ("toss_pbr", ">=", "0"),
                ("toss_pbr", "<=", "1.5"),
                ("toss_per", ">=", "0"),
                ("toss_per", "<=", "15"),
                ("income_cagr_3y_ttm", ">=", "0"),
                descending=False,
            ),
            _toss(
                8,
                "toss_dividend_yield",
                ("toss_dividend_yield", ">=", "3"),
                ("payout_ratio", ">=", "30"),
                ("div_streak_years", ">=", "3"),
                ("income_growth_streak_ttm", ">=", "3"),
            ),
            _toss(
                10,
                "gross_margin_ttm",
                ("gross_margin_ttm", ">=", "20"),
                ("roe_ttm", ">=", "15"),
            ),
            _toss(
                12,
                "toss_per",
                ("toss_per", ">=", "0"),
                ("toss_per", "<=", "10"),
                ("toss_pbr", ">=", "0"),
                ("toss_pbr", "<=", "1"),
                ("week_high_age", "<=", "20"),
                descending=False,
            ),
            _toss(
                14,
                "toss_dividend_yield",
                ("toss_dividend_yield", ">=", "1"),
                ("div_growth_streak_years", ">=", "3"),
                ("income_growth_streak_ttm", ">=", "3"),
                ("payout_ratio", ">=", "30"),
            ),
            _toss(
                16,
                "income_cagr_3y_ttm",
                ("income_cagr_3y_ttm", ">=", "3"),
                ("income_growth_q", ">=", "10"),
            ),
            _toss(
                18,
                "ret_1d",
                ("ret_1d", ">=", "0"),
                ("frgn_net_delta", ">", "0"),
                ("inst_net_delta", ">", "0"),
            ),
            _toss(
                20,
                "roe_ttm",
                ("roe_ttm", ">=", "15"),
                ("toss_per", ">=", "0"),
                ("toss_per", "<=", "10"),
            ),
            _toss(
                22,
                "roe_ttm",
                ("roe_ttm", ">=", "15"),
                ("income_cagr_3y_ttm", ">=", "10"),
                ("income_growth_streak_ttm", ">=", "3"),
            ),
        )
    }
)
