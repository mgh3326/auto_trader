# hk 8616 퀀터스 월별 고PER 전략 재현

Experiment-Manifest-Sha256: d31ffe530165424ca81433b7fc1811b506e9e7cec4bf7867ad82b499c9f870bb
Experiment-Test-Look: no

저장본은 한국 전체 업종, PER 상위, 팩터 비중 1, 월별 20종목 동일가중, 초기 1,000만 원, 수수료 0%, 2003-01-02~2026-12-09를 지정한다. 국내 시뮬레이터는 1로 정규화한 NAV와 소수점 수량으로 시작해 동일 비중으로 운용한다. 원화 최소 주문 단위와 호가 제약은 모델링하지 않는다.

## 비교

| 지표 | 퀀터스 저장 전략 | 국내 v1 표본 내 재현 | 국내 v2 표본 내 보조 구간 |
| --- | --- | --- | --- |
| 기간 | 2003-01-02~2026-12-09 | 2026-10-01~12-08 예정, 47거래일 중 10일 공식 종가 보존 | 2026-12-01~12-08, 6거래일 |
| 리밸런싱 | 월별 20종목 | 전체 구간 확인 실패 | 12월 1일 관측 기준 적격 1,656종목 중 20종목 선정 |
| CAGR | 결과 미제공 | 미측정 | 미측정 |
| MDD | 결과 미제공 | 미측정 | 미측정 |
| 누적 회전율 | 결과 미제공 | 미측정 | 미측정 |
| 표본 외 | 확인 자료 없음 | 미실행 | 미실행 |

`backtest_results.json`에는 삼성전자 이동평균·골든크로스, 엔비디아 골든크로스, 비트코인 이동평균 예시만 있다. 월별 PER 저장 전략과 전략 ID 및 기간이 일치하는 성과 자료는 제공되지 않았다. 양쪽의 공통기간 수치 차이와 성과 우열은 판단할 수 없다. 자료가 불충분한 구간의 성과는 미측정으로 처리했다.

| 차이 분류 | 확인 내용 |
| --- | --- |
| 데이터 범위 | 네이버 KR 밸류에이션 행은 2026-09-01부터 확인된다. 국내 v1에서 공식 종가는 11월 25일~12월 8일의 10거래일만 있고 앞 37거래일이 누락됐다. v2에서는 선정 종목 295310의 상장주식수가 12월 3일에 12,807,599주에서 12,900,541주로 바뀌었다. 사전등록에 따라 기업행사 조정 근거가 없는 보유 구간 전체의 NAV 산출을 중단했다. |
| 생존편향 | v1은 KOSPI/KOSDAQ STOCK, 상장·상폐 경계와 해당 시점까지 알려진 마스터를 사용한다. 모집단 2,736행 중 2,723행의 마지막 변경일이 12월 8일이어서 12월 1일 선정에 쓸 수 없다. 마스터에 상폐일이 있는 보존 행은 8개이며, 상폐일이 없는 비활성 행 41개는 포함하지 않았다. v2는 12월 1일 09:00 KST 이전에 수신한 11월 26일 공식 양의 거래량 종목 2,658개를 사용했다. 과거 거래 관측을 사용하되 두 날짜 사이 상장·상폐와 종목 유형을 완전하게 복원하지 못한다. |
| 정의 | 네이버 PER의 최신 관측 중 양수 값만 내림차순으로 정렬했다. 퀀터스의 이익 기준 기간, 적자 처리, 양수 제한, 결측·동률 처리와 실제 체결 시각은 확인되지 않았다. 보조 실행의 공식 종가는 배당을 포함하지 않는다. 저장본에서 확인되지 않은 제외 옵션은 적용하지 않았다. |
| 비용 | 저장본과 국내 재현 모두 편도 0bp다. 수수료를 지정한 국내 실행에서는 매수와 매도 거래액에 부과한다. 회전율은 양쪽 거래액 합계 ÷ 거래 직전 NAV이며 최초 현금 투입을 포함한다. 퀀터스 저장 전략의 회전율 정의, 세금과 슬리피지는 확인되지 않았다. |

v1은 최초 사전등록 커밋 `2564abf5e`에서 고정했다. 표본 내 자료 범위를 확인한 뒤 보조 실행 조건을 `eb9aacd2a`에 등록하고 실행했다. 보조 구간은 표본 내 자료에서 정했으며 시험 기간을 등록하거나 열지 않았다. 레지스트리의 시험 개봉 수는 `k=0`이다.

## 빌더 사용

`research.factor_builder`의 `Strategy`에 hk 8614 레지스트리의 수치 지표 ID, 상·하위 방향, 0.01~100 범위의 비중을 지정한다. 기본 비중은 1이다. 여러 팩터는 적격 종목 사이의 동률 평균 백분위 순위를 지정 비중으로 합산하고 종목코드로 동률을 정리한다. 백분위 결합 방식은 재현에 사용한 국내 규칙이다. 퀀터스 화면에서 확인한 방향·비중 설정만 반영했다.

`PointInTime`에는 값별 관측일과 시간대가 명시된 공개 또는 수신 시각을 제공한다. 각 리밸런싱일 09:00 KST까지 가용했던 최신 관측을 사용한다. 최신 값이 비어 있거나 선택한 팩터 중 하나가 없으면 해당 종목은 순위에서 빠진다. 업종과 금융·지주·관리·적자 제외 옵션에는 같은 시점에 가용한 분류를 입력한다. 제외 옵션이 켜져 있으면 해당 분류가 미확인인 종목도 제외한다. 가용한 지표를 계산하고 시점별 관측을 구성하는 책임은 입력 생산자에게 있다.

`backtest`에는 기간 내 거래일별 종가를 제공한다. 월·분기·반기·연도의 첫 제공 세션에 동일가중으로 리밸런싱하고 보유 종목은 종가로 평가한다. 보유 또는 선정 종목의 종가를 확인할 수 없으면 중단한다. 국내 재현 CLI는 XKRX 일정과 입력의 세션 범위를 별도로 대조한다.

## 재현 입력

원본과 추출본은 저장소 밖에 보관한다. pi에서 읽기 전용 트랜잭션을 열고 아래 각 SELECT 결과를 `COPY (…) TO STDOUT WITH CSV HEADER`로 추출했다.

```sql
-- per.csv (공통)
SELECT symbol, snapshot_date, greatest(created_at, computed_at, updated_at) AS available_at, per
FROM market_valuation_snapshots
WHERE market = 'kr' AND source = 'naver_finance' AND snapshot_date <= '2026-12-08'
ORDER BY symbol, snapshot_date, available_at;

-- v1 members.csv
SELECT symbol, greatest(created_at, updated_at) AS available_at, list_date, delist_date
FROM kr_symbol_universe
WHERE security_type = 'STOCK' AND exchange IN ('KOSPI', 'KOSDAQ')
  AND (is_active OR delist_date IS NOT NULL)
ORDER BY symbol;

-- v2 members.csv
SELECT symbol, first_received_at AS available_at, NULL AS list_date, NULL AS delist_date
FROM krx_official_daily
WHERE session_date = '2026-11-26' AND volume > 0
  AND first_received_at <= '2026-12-01 09:00+09'
ORDER BY symbol;

-- v1 closes.csv. v2에서는 시작일을 2026-12-01로 바꾸고 listed_shares도 내보낸다.
SELECT session_date, symbol, close_price
FROM krx_official_daily
WHERE session_date BETWEEN '2026-10-01' AND '2026-12-08'
ORDER BY session_date, symbol;
```

```text
python -m research.factor_builder /path/to/v1
Incomplete XKRX close coverage: 37 of 47 sessions missing.

python -m research.factor_builder /path/to/v2 --december-fallback
Missing or changed listed shares for 295310. Eligible: 1656, selected: 20.
```
