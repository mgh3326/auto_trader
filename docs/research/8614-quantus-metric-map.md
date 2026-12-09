# KR 스크리너 지표 매핑 (hk 8614)

2026-12-07 추출본의 지표 118개와 KR 프리셋 18개를 대상으로 한다. 단위는 추출본 표기이며, 빈 칸의 계산 정의는 AT 가정을 적었다. 자료 가용성은 최신 관측을 기준으로 종목별로 다르다. 기계 판독용 정의와 임계값은 `app/services/kr_screener/catalog.py`에 있다.

## descriptive

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `country` |  | available | kr_symbol_universe | KR 활성 STOCK 모집단. |
| `exchange` |  | available | kr_symbol_universe.exchange | KOSPI 또는 KOSDAQ. |
| `sector` |  | partial | kr_symbol_universe.sector_id → symbol_sectors.name_kr | 네이버 업종 분류. 퀀터스 분류와 다를 수 있다. |
| `market_cap` | 원 | available | krx_official_daily.market_cap | 해당 세션 KRX 원 단위 시가총액. |
| `price` | 원 | partial | krx_official_daily.close_price / kr_candles_1d (KRX).close | 공식 종가 우선, 정산된 일봉 대체. 장중 현재가와 다르다. |
| `amount` | 억 | available | krx_official_daily.trade_value | 해당 세션 공식 거래대금 ÷ 1억. |
| `shares` |  | available | krx_official_daily.listed_shares | 해당 세션 공식 상장주식수. |

## grade

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `value_grade` | 점 | partial | [KR 업종 내 등급 v1](8615-kr-grades.md) | 0–100점 백분위. 입력 출처·모집단 차이 가능. |
| `growth_grade` | 점 | partial | [KR 업종 내 등급 v1](8615-kr-grades.md) | 0–100점 백분위. 입력 출처·모집단 차이 가능. |
| `profit_grade` | 점 | partial | [KR 업종 내 등급 v1](8615-kr-grades.md) | 0–100점 백분위. 입력 출처·모집단 차이 가능. |
| `quality_grade` | 점 | partial | [KR 업종 내 등급 v1](8615-kr-grades.md) | 0–100점 백분위. 입력 출처·모집단 차이 가능. |
| `momentum_grade` | 점 | partial | [KR 업종 내 등급 v1](8615-kr-grades.md) | 0–100점 백분위. 입력 출처·모집단 차이 가능. |

## valuation

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `per` | 배 | partial | market_valuation_snapshots (naver_finance).per | 최신 관측 네이버 PER. 퀀터스 이익 기간과 적자 처리 방식은 미확인. |
| `pbr` | 배 | partial | market_valuation_snapshots (naver_finance).pbr | 최신 관측 네이버 PBR. 장부가 기준 차이 가능. |
| `psr` | 배 | partial | krx_official_daily.market_cap / financial_fundamentals_snapshots (dart) | 공식 시가총액 ÷ 최근 공시 회계연도 revenue(원). 양수 분모만 사용. |
| `pcr` | 배 | partial | krx_official_daily.market_cap / financial_fundamentals_snapshots (dart) | 공식 시가총액 ÷ 최근 공시 회계연도 op_cashflow(원). 양수 분모만 사용. |
| `pgpr` | 배 | partial | krx_official_daily.market_cap / financial_fundamentals_snapshots (dart) | 공식 시가총액 ÷ 최근 공시 회계연도 gross_profit_abs(원). 양수 분모만 사용. |
| `por` | 배 | partial | krx_official_daily.market_cap / financial_fundamentals_snapshots (dart) | 공식 시가총액 ÷ 최근 공시 회계연도 op_income(원). 양수 분모만 사용. |
| `ev_ebitda` | 배 | unavailable | 총차입금·현금·우선주 등 기업가치 및 일관된 EBITDA | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `dividend_yield` | % | partial | market_valuation_snapshots (naver_finance).dividend_yield | 네이버 배당수익률 %, 배당 기준 기간 차이 가능. |
| `div_streak_years` | 년 | partial | financial_fundamentals_snapshots (dart).dividend_per_share | 연속 양수 연간 DPS. 지급일 연도가 아닌 회계연도 기준이며 저장 창 한계가 있다. 10년 충족을 증명할 수 없는 잘린 창은 결측. |
| `fcf_yield` | % | unavailable | 현금흐름표의 비교 가능한 유형·무형자산 취득액과 FCF 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `dividend_ttm` |  | unavailable | 지급일이 있는 주당 배당 내역 | 연간 DPS만으로 지급일 기준 후행 12개월을 복원할 수 없다. |
| `dps` | 원 | partial | financial_fundamentals_snapshots (dart).dividend_per_share | 최근 공시 회계연도 주당 현금배당. 수정주식수 미반영. |

## profitability

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `roe` | % | partial | market_valuation_snapshots (naver_finance).roe / fnguide_snapshots + fnguide_values | 네이버 ROE 우선. 없으면 FnGuide 최근 회계연도 지배순이익 ÷ 기초·기말 평균 지배자본 × 100. 퀀터스 기간 차이 가능. |
| `roa` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 순이익 ÷ 기말자산 × 100. 평균자산 사용 여부 미확인. |
| `roic` | % | unavailable | 세후 영업이익과 투하자본 구성 계정 및 기간 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `gross_margin` | % | partial | financial_fundamentals_snapshots (dart).gross_profit / revenue | 최근 공시 회계연도 매출총이익률 %. TTM과 다를 수 있다. |
| `operating_margin` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 영업이익 ÷ 매출 × 100. |
| `net_margin` | % | partial | financial_fundamentals_snapshots (dart).net_income / revenue | 최근 공시 회계연도 순이익률 %. TTM과 다를 수 있다. |
| `gpa` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 매출총이익 ÷ 기말자산 × 100. |
| `asset_turnover` |  | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 매출 ÷ 기말자산. |
| `accruals` |  | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 (순이익−영업현금흐름) ÷ 기말자산. |
| `reserve_ratio` | % | unavailable | 자본잉여금·이익잉여금·자본금의 표준화 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `earnings_vol` |  | unavailable | 이익 분모, 표본 기간과 일관된 분기 자료 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `asset_turnover_diff` |  | unavailable | 회전율의 비교 기간과 시점 자산 분모 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |

## growth

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `eps_growth` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 회계연도의 기본 EPS 증감률 %. 양수 기저만 사용하며 Quantus 기간 추정. |
| `equity_growth` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 회계연도 자본총계 증감률 %. |
| `asset_growth` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 회계연도 자산총계 증감률 %. |
| `gp_growth` | % | partial | financial_fundamentals_snapshots (dart).gross_profit | 인접 회계연도 매출총이익 증감률 %. Quantus 기간 추정. |
| `gpa_growth` | % | unavailable | GPA 산식과 비교 기간 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `eps_growth_qoq` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최신 지원 분기(Q1–Q3)의 기본 EPS 당기(thstrm_amount) 전분기 증감률 %. 연간 EPS가 복제된 Q4는 제외하고 양수 기저만 사용. |
| `accruals_growth` |  | unavailable | 발생액 단위와 연간 비교 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `accruals_accel` |  | unavailable | 발생액 변화의 연간 가속도 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `asset_growth_qoq` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 분기의 자산총계 증감률 %. |
| `equity_growth_qoq` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 분기의 자본총계 증감률 %. |
| `gp_growth_qoq` | % | unavailable | 누적치에서 분리한 동일 연결 범위의 분기 매출총이익 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `gpa_growth_qoq` | % | unavailable | 이산 분기 매출총이익과 분기 GPA 산식 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `borrowing_growth_yoy` | % | unavailable | 차입금 구성 계정의 표준화와 동기간 비교 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `borrowing_growth_qoq` | % | unavailable | 연속 분기 단기·장기 차입금 표준화 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `cash_growth_yoy` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 회계연도 현금및현금성자산 증감률 %. |
| `cash_growth_qoq` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 인접 분기의 현금및현금성자산 증감률 %. |
| `div_growth_yoy` | % | partial | financial_fundamentals_snapshots (dart).dividend_per_share | 인접 회계연도 DPS 증감률 %. 지급일 기준 차이 가능. |
| `div_growth_qoq` | % | unavailable | 지급일 기준 분기 주당 배당 자료 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `eps_growth_4q` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최신 지원 분기(Q1–Q3)의 기본 EPS 전년 동분기 증감률 %. Quantus 비교 정의 추정. |
| `accruals_growth_1q` |  | unavailable | 이산 분기 현금흐름과 발생액 분모 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `accruals_growth_4q` |  | unavailable | 동일 범위 분기 현금흐름·발생액과 비교 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `accruals_accel_qoq` |  | unavailable | 연속 이산 분기 발생액과 가속도 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |

## stability

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `debt_ratio` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 부채총계 ÷ 양수 자본총계 × 100. |
| `current_ratio` | % | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 유동자산 ÷ 유동부채 × 100. |
| `net_debt_ratio` | % | unavailable | 총차입금 구성과 순부채 계산 기준 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |

## supply

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `frgn_net` | 원 | partial | investor_flow_snapshots (naver_finance).foreign_net × krx_official_daily.close_price | 일 순매수 주식수 × 공식 종가. 실제 순매수 대금과 다르다. |
| `inst_net` | 원 | partial | investor_flow_snapshots (naver_finance).institution_net × krx_official_daily.close_price | 일 순매수 주식수 × 공식 종가. 실제 순매수 대금과 다르다. |
| `indv_net` | 원 | partial | investor_flow_snapshots (naver_finance).individual_net × krx_official_daily.close_price | 개인 순매수 주식수는 잔차 추정일 수 있고 대금은 종가로 근사한다. |
| `frgn_net_vol` |  | available | investor_flow_snapshots (naver_finance).foreign_net | 해당 세션 순매수 주식수. |
| `inst_net_vol` |  | available | investor_flow_snapshots (naver_finance).institution_net | 해당 세션 순매수 주식수. |
| `turnover` | % | available | krx_official_daily.volume, listed_shares | 공식 거래량 ÷ 상장주식수 × 100. |

## risk

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `beta` |  | unavailable | PIT 벤치마크 수익률, 기간과 정렬 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `beta_60` |  | unavailable | PIT 벤치마크 수익률과 세션 정렬 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `vol` | % | partial | kr_candles_1d (KRX).close | 252개 일간 수익률의 표본 표준편차 × √252 × 100. 기간 추정. |
| `vol_60` | % | partial | kr_candles_1d (KRX).close | 60개 일간 수익률의 표본 표준편차 × √252 × 100. 연율화 추정. |

## momentum

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `rs_5` |  | partial | kr_candles_1d (KRX) | 5세션 종가 수익률(소수). 시장 대비 초과수익 여부가 공개되지 않아 절대수익률을 사용한다. |
| `rs_20` |  | partial | kr_candles_1d (KRX) | 20세션 종가 수익률(소수). 시장 대비 초과수익 여부가 공개되지 않아 절대수익률을 사용한다. |
| `rs_50` |  | partial | kr_candles_1d (KRX) | 50세션 종가 수익률(소수). 시장 대비 초과수익 여부가 공개되지 않아 절대수익률을 사용한다. |
| `rs_100` |  | partial | kr_candles_1d (KRX) | 100세션 종가 수익률(소수). 시장 대비 초과수익 여부가 공개되지 않아 절대수익률을 사용한다. |
| `rs_200` |  | partial | kr_candles_1d (KRX) | 200세션 종가 수익률(소수). 시장 대비 초과수익 여부가 공개되지 않아 절대수익률을 사용한다. |
| `w52_pos` | % | partial | kr_candles_1d (KRX).high, low, close | 최근 252세션의 (종가−최저가)/(최고가−최저가) × 100. 창 정의 추정. |
| `ret_1d` | % | partial | kr_candles_1d (KRX) | 직전 1세션 대비 종가 수익률 %. 수정주가 정의는 미확인. |

## technical

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `rsi` |  | partial | kr_candles_1d (KRX).close | AT 기술지표의 Wilder RSI(14). Quantus 시드 정의 미확인. |
| `disparity` |  | partial | kr_candles_1d (KRX).close | 종가 ÷ 20세션 평균 종가 × 100. 기간 추정. |
| `boll_pctb` |  | partial | kr_candles_1d (KRX).close | (종가−하단)/(상단−하단), AT 볼린저 20세션·2표준편차. 기간과 단위 추정. |
| `vol_ratio` |  | partial | kr_candles_1d (KRX).volume | 당일 거래량 ÷ 직전 20세션 평균. 기준 창 추정. |
| `rs_rank` |  | partial | kr_candles_1d (KRX) | KR 비교 가능 종목의 200세션 종가 수익률 백분위. 벤치마크와 기간은 추정. |

## signal

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `sig_rsi_rebound` |  | unavailable | RSI 반등 임계값과 적용 기간 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `sig_high52` |  | partial | kr_candles_1d (KRX).high | 당일 고가가 직전 252세션 최고가를 넘는다. Quantus 창과 비교 기준 추정. |
| `sig_cup` |  | unavailable | 컵 패턴의 고점·저점·길이 판정식 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `sig_ma_aligned` |  | partial | kr_candles_1d (KRX).close | 종가 > SMA5 > SMA20 > SMA60 > SMA120. Quantus 프리셋 문구 기반. |
| `sig_macd_cross` |  | unavailable | MACD 파라미터와 교차 방향·시점 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `sig_disp_revert` |  | unavailable | 이격도 산식, 회귀 기준과 방향 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `sig_boll_breakout` |  | unavailable | 볼린저 돌파 방향·창과 신호 지속 기준 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `sig_vcp` |  | unavailable | 변동성 수축 횟수·형태·거래량 조건 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |

## quant

| 지표 | 단위 | 상태 | AT 원천 또는 필요 자료 | 정의 |
|---|---|---|---|---|
| `per_rev` |  | partial | per | 양수 배수의 역수. 원 지표의 기간·출처 한계가 이어진다. |
| `psr_rev` |  | partial | psr | 양수 배수의 역수. 원 지표의 기간·출처 한계가 이어진다. |
| `pcr_rev` |  | partial | pcr | 양수 배수의 역수. 원 지표의 기간·출처 한계가 이어진다. |
| `pgpr_rev` |  | partial | pgpr | 양수 배수의 역수. 원 지표의 기간·출처 한계가 이어진다. |
| `evebitda_rev` |  | unavailable | EV/EBITDA 계산에 필요한 기업가치·EBITDA | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `roic_rev` |  | unavailable | ROIC 계산에 필요한 순영업이익·투하자본 및 변환 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `gpic_rev` |  | unavailable | GPIC 분모 및 변환 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `ic` |  | unavailable | 투하자본의 구성 계정과 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `abs_beta` |  | unavailable | PIT 벤치마크와 기간 기반 beta | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `asset_turnover_ttm` |  | unavailable | 연속 4분기 이산 매출과 TTM 자산 분모 정의 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `por_rev` |  | partial | por | 양수 배수의 역수. 원 지표의 기간·출처 한계가 이어진다. |
| `abs_beta_60` |  | unavailable | PIT 벤치마크와 세션 정렬 기반 beta_60 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `revenue` | 억 | partial | financial_fundamentals_snapshots (dart).revenue | 최근 공시 회계연도 매출 ÷ 1억. Quantus 기간 추정. |
| `op_income` | 억 | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 영업이익 ÷ 1억. |
| `net_income_abs` | 억 | partial | financial_fundamentals_snapshots (dart).net_income | 최근 공시 회계연도 순이익 ÷ 1억. 지배주주 기준은 미확인. |
| `gross_profit_abs` | 억 | partial | financial_fundamentals_snapshots (dart).gross_profit | 최근 공시 회계연도 매출총이익 ÷ 1억. Quantus 기간 추정. |
| `op_cashflow` | 억 | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 영업활동현금흐름 ÷ 1억. |
| `ebitda_abs` | 억 | unavailable | 영업이익과 표준화한 감가·무형자산상각비 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `fcf_abs` | 억 | unavailable | 영업현금흐름과 표준화한 자본적지출 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `total_asset` | 억 | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 자산총계 ÷ 1억. |
| `total_equity_abs` | 억 | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 자본총계 ÷ 1억. |
| `total_liab` | 억 | partial | financial_fundamentals_snapshots (dart).raw_payload.income_statement | 최근 공시 회계연도 부채총계 ÷ 1억. |
| `capex` | 억 | unavailable | 유형·무형자산 취득 범위와 현금흐름표 계정 표준화 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `rnd` | 억 | unavailable | 연구개발비 주석 및 비용·자산화 구분 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `ad_exp` | 억 | unavailable | 광고선전비 주석 또는 표준 계정 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `labor` | 억 | unavailable | 인건비 주석 및 포함 범위 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |
| `sga` | 억 | unavailable | 판관비 합계의 표준 계정과 연결 범위 | 정의 또는 필요한 시점별 입력을 확보해야 계산할 수 있다. |

## 프리셋 정렬

12월 9일 KR 프리셋 캡처 18개에서 `_request.sort_by=market_cap`과
`_request.sort_dir=desc`를 확인했다. v1은 이 순서를 사용하고 동률이면 종목
코드 오름차순을 적용한다. 이 근거는 API 요청 캡처이며 UI 기본 동작은 미확인이다.
12월 7일 비교 원본의 상위 10개는 `rs_rank` 내림차순이지만 그 파일에는
정렬 요청이 없어 기준은 추정이다.


## 2026-12-07 저PER·고ROE KR 상위 10개 대조

`preset_lowPER_highROE_KR_2026-12-07.json`의 원래 행 순서를 사용했다.
pi PostgreSQL에서 평가기와 같은 시점 조건을 단일 읽기 전용 SELECT로 적용했다.
그 결과를 로컬 CLI 비교 진입점에 전달했고 운영 DB에 기록하지 않았다.

| 컷오프 (KST) | 검사 | 통과 | 판정 불가 | overlap@10 |
|---|---:|---:|---:|---:|
| 12월 8일 09:00:00 (기본) | — | — | — | `null` |
| 12월 9일 15:23:13 (사후 재현) | 2,728 | 135 | 149 | 0 |

기본 컷오프에서는 덮어쓴 모집단 행의 당시 값을 확인할 수 없어 전체 평가가
`universe_coverage_unavailable`이었다. 12월 7일 공식 KRX 자료의 양 시장 완료
증거도 컷오프까지 없었다. 완료 증거의 수신 시각은 12월 8일 10:30:57 KST였다.
사후 재현에는 12월 9일 유니버스와 사후 도착한 12월 7일 공식 시가총액이 포함된다.
PER·ROE 결측으로 필터 위반을 확정할 수 없거나 시가총액을 확인할 수 없었던 경우가
149종목이다. 사유별로 PER 93, ROE 130, 시가총액 2이며 같은 종목이 여러 사유에 포함된다.

### 사후 재현에서 퀀터스 단독 종목

| 종목 | AT PER | AT ROE (%) | 사유 |
|---|---:|---:|---|
| `043260` | 4.7000 | 46.29 | AT 시가총액 순위 17위 |
| `002990` | 4.6000 | 26.78 | AT 시가총액 순위 40위 |
| `077500` | 3.4300 | 8.60 | `roe > 15` 미달 |
| `089590` | 5.0700 | -38.85 | `roe > 15` 미달 |
| `024840` | 6.1700 | 0.00 | `roe > 15` 미달 |
| `137080` | 1.2000 | 41.52 | AT 시가총액 순위 96위 |
| `003350` | 9.4300 | 30.63 | AT 시가총액 순위 47위 |
| `025560` | 5.5200 | 8.84 | `roe > 15` 미달 |
| `044820` | 3.1700 | 11.08 | `roe > 15` 미달 |
| `071200` | 8.3600 | 14.66 | `roe > 15` 미달 |

### 사후 재현에서 AT 단독 종목

다음 종목은 `0 < per < 10`, `roe > 15`를 만족해 시가총액 내림차순 상위 10위에 들었다.

| AT 순위 | 종목 | AT PER | AT ROE (%) |
|---:|---|---:|---:|
| 1 | `000660` | 4.7400 | 44.15 |
| 2 | `402340` | 2.3800 | 37.82 |
| 3 | `138040` | 9.8700 | 22.53 |
| 4 | `009540` | 5.2100 | 17.78 |
| 5 | `015760` | 3.3800 | 19.40 |
| 6 | `086280` | 8.9800 | 18.13 |
| 7 | `042660` | 7.7500 | 22.59 |
| 8 | `005830` | 5.9800 | 17.72 |
| 9 | `071050` | 3.7400 | 18.65 |
| 10 | `064350` | 9.7000 | 30.05 |

12월 1–7일 네이버 밸류에이션에서 ROE가 채워진 행은 19,825개 중 0개였다.
ROE 대체값은 12월 3일 FnGuide Invest에 수집된 연간 지배순이익과 평균 지배자본을
사용했다. 12월 7일 퀀터스 원본의 순서와 AT의 시가총액 순서가 달라 교집합은
필터 입력 차이와 정렬 차이를 함께 반영한다.
