# hk 8600 — KR 확정 신호 v1 대 Quantus 비교 (2026-12-07 / 2026-12-08)

이 문서는 `kr-signals/v1` 정의(`app/services/kr_signals/definitions.py`)를 Quantus 공개 보드와 맞대어 본 결과다. 정의는 **비교 전에** Quantus 보드의 KR 행에서 추론해 `inferred`로 표시해 고정했고, 이 문서의 비교는 그 정의를 바꾸지 않은 채 돌렸다. 비교에서 새로 알게 된 차이는 v1을 고치지 않고 [v2 후보](#v2-후보-적용하지-않음)로만 적는다(정의가 바뀌면 새 버전이다).

## 요약

| | 12/7 (브리프 날짜, `board_hot`) | 12/8 (전체 보드 `board_all`) |
|---|---|---|
| 보드 범위 | **부분집합.** high52는 완전(Quantus meta 건수와 같음), vol·rs는 불완전 | 전체 KR 3,599행 (KOSPI/KOSDAQ 2,527 + ETF 1,072) |
| 우리 입력 | 12/7 확정 봉 | 12/8 확정 봉 (12/9 07:10 KST 일봉 동기화 이후) |
| 임계값과의 관계 | **표본 안**: v1 추론에 쓴 바로 그 행 | **표본 밖**: 다른 날, 다른 보드 |
| high52 신호 일치 | Quantus 55 / 우리 59 / 공통 55 (재현율 100%), 단계 일치 54/55 | Quantus 53 / 우리 53 / 공통 51 (재현율 96.2%), 단계 일치 51/51 |
| vol 신호 일치 | Quantus 93 / 공통 92 (재현율 98.9%, 우리가 판정한 종목 안에서 100%), 단계 일치 88/92 | Quantus 319 / 우리 341 / 공통 300 (재현율 94.0%, 우리가 판정한 종목 안에서 100%), 단계 일치 293/300 |
| rs 신호 일치 | Quantus 107 / 공통 93 (재현율 86.9%) | Quantus 319 / 우리 264 / 공통 260 (재현율 81.5%), 단계 일치 260/260 |

**12/7 숫자는 정의를 맞춘 데이터와 같은 행이므로 일치율의 증거로 쓰지 않는다.** 정의의 일반성은 12/8 전체 보드로 본다. 12/8에서 high52는 사실상 같은 산식이다. vol은 Quantus 신호를 하나도 놓치지 않지만(우리가 판정한 종목 안에서) 거래량 비율의 분모가 달라 31건을 더 낸다. rs는 우리가 약 2 백분위 높게 컷을 잡아 Quantus 신호 58건을 놓친다. 차이의 분류는 [아래 표](#차이-분류)와 [부록](#부록-차이-전체-목록)에 있다.

## 입력

### Quantus (공개 보드, 로그인 없음)

`mgh3326/finance-ref-analysis` 커밋 `49ed21b`(2026-12-09T05:47Z)의 `extracted/quantus-2026-12-07/`:

| 파일 | git blob | sha256 앞 16자 | 내용 |
|---|---|---|---|
| `board_hot_fresh.json` | `ff391cb9b110` | `25c56de0cb5180fa` | 3,005행(KR 683 = KOSPI/KOSDAQ 405 + ETF_KR 278). Quantus 빌드 `generated_at` 2026-12-07 22:37, `close_dates.KR` 2026-12-07 |
| `meta_fresh.json` | — | `5b0cf669ab76d81f` | 같은 빌드의 신호 건수. high52 breakout 262 + near 1,244 = `board_hot_fresh`의 high52 신호와 같다 |
| `board_all.json` | `eef1037f4840` | `a7477e1531cd9388` | 11,171행(KR 3,599, US 7,131, COIN 441) |

`board_hot_fresh.json`은 vol 신호가 342행(surge 188 + breakout 154)뿐인데 Quantus meta의 vol은 surge 822 + breakout 229 = 1,051이다(약 33%). rs는 172행에 값이 없다. 그래서 12/7의 vol·rs 비교는 **보드에 행이 있는 종목에서만** 가능하다.

`board_all.json`에는 빌드 날짜가 들어 있지 않다. 날짜는 종가로 식별했다: 이 파일의 KR 종가가 우리 12/8 확정 KRX 봉과 2,470/2,484(99.4%) 일치하고, 12/7 봉과는 3.3%, 12/4 봉과는 2.0%만 일치한다. 그래서 이 문서는 `board_all.json`을 **2026-12-08 KR 종가 기준**으로 읽는다(이 날짜는 추정이며 Quantus가 밝힌 값이 아니다).

### auto_trader (운영 DB 읽기 전용 복사)

pi의 운영 DB에서 `COPY (SELECT …) TO STDOUT`만 실행했고(쓰기 없음) 결과를 로컬 CSV로 받았다. 실행기는 같은 순수 함수(`pipeline.assemble_universe` → `rules.compute_session`)를 CSV 입력으로 돌린다. 운영 `kr_signals` 파이프라인이 읽는 것과 같은 열이다.

```sql
-- bars: 일봉 (KRX 한 venue, 12개월 이상)
select c.symbol, (c.time at time zone 'Asia/Seoul')::date as d, c.open, c.high, c.low,
       c.close, c.volume, c.value, c.ingested_at, c.first_received_at,
       u.exchange, u.security_type, u.is_active, u.name
  from public.kr_candles_1d c join public.kr_symbol_universe u on u.symbol = c.symbol
 where c.venue = 'KRX' and c.time >= '2025-05-01' and u.exchange in ('KOSPI','KOSDAQ');
-- official: KRX 공식 종가
select symbol, session_date, market, open_price, high_price, low_price, close_price,
       volume, trade_value, full_day_zero_volume, first_received_at
  from public.krx_official_daily where session_date >= '2026-11-25';
-- universe
select symbol, exchange, security_type, is_active, krx_trading_suspended, delist_date, name
  from public.kr_symbol_universe where exchange in ('KOSPI','KOSDAQ');
```

CSV는 2026-12-09 오후에 받았다. 따라서 이 비교는 "그날 07:30 실행의 재현"이 아니라 **지금의 저장 데이터로 다시 돌린 결과**다. universe는 활성 KOSPI/KOSDAQ `STOCK` 2,728종목, 두 날짜 모두 같다. 12/7 입력은 모든 봉이 확정(마지막 쓰기가 세션 다음 KST 날짜 이후)이거나 같은 날 쓴 봉이 공식 행과 종가·거래량이 같아 확정으로 인정된 것이다. 이 경로로 확정된 봉은 각 실행의 조회 구간(253세션)에서 931개이고, 신호 세션의 종가가 공식 종가로 바뀐 봉은 0개다(저장 종가가 공식 종가와 이미 같았다).

| 실행 | 판정 | high52 | vol | rs |
|---|---|---|---|---|
| 12/7 | 대상 2,728 | 검사 2,519, 신호 near 41 / breakout 18 | 검사 2,607, surge 159 / breakout 140 | 검사 2,520, leader 265 |
| 12/8 | 대상 2,728 | 검사 2,518, near 38 / breakout 15 | 검사 2,606, surge 142 / breakout 199 | 검사 2,517, leader 264 |

판정 불가는 신호 없음으로 세지 않는다. 12/8의 사유: `insufficient_history` 9~100(신호별), `halted_suspect` 108~109, `missing_session_bar` 2, `unsettled_bar` 2, `no_volume` 1. 이 중 Quantus 보드에 행이 있으면서 Quantus가 신호를 낸 것은 `missing_session_bar` 2종목(high52·vol)뿐이다. `halted_suspect` 108종목 중 Quantus 보드에 행이 있는 것은 1이고 신호는 없다 — Quantus도 정지 의심 종목을 보드에서 뺀다.

## v1 정의는 어떻게 정했나

비교 전에 12/7 `board_hot`의 KR KOSPI/KOSDAQ 405행에서 정했다(근거 문장은 `definitions.py`의 `inference`에 있고 정의와 함께 DB에 저장된다).

| 신호 | v1 값 | 추론 근거 |
|---|---|---|
| high52 | 창 252세션(신호 세션 포함), 고가 기준. near: `pct ≥ -5%`. breakout: 신고가가 3세션 이내이고 `pct ≥ -3%` | `pct == close / max(high, 252세션) - 1`이 98%의 행에서 반올림 안에서 일치. near 행의 최소 `pct`가 -0.05. breakout 행은 days ≤ 3, `pct ≥ -0.0231`(KR). days ≤ 3인 near 행은 모두 `pct < -0.0305` |
| vol | 비율 = 신호일 거래량 / 직전 20세션 평균. surge: ≥ 1.8. breakout: surge이면서 종가 ≥ 직전 20세션 최고가 × 0.98 | vol 신호 행에 ratio < 1.8이 없고 none 행에 ≥ 1.8이 없다. breakout 행은 전부 `near_high=true`. `near_high`는 391/391행에서 `close ≥ 0.98 × max(high, 직전 20세션)`과 일치 |
| rs | 수익률 블렌드 = 0.4·R63 + 0.2·R126 + 0.2·R189 + 0.2·R252, 상장 종목 안의 mid-rank 백분위(1~99), leader: ≥ 90 | `board_hot`에 rs 컷이 90으로 보인다. **블렌드 가중치는 보드 행만으로 확정할 수 없어 근사다**(아래 rs 절) |

세 값 모두 Quantus가 공개한 것이 아니다(`not_specified_by_quantus`). `basis='inferred'`이며 정의 해시는 `high52 a93265e2…`, `vol 62e97f8b…`, `rs abd517a3…`로 테스트가 고정한다.

## 일치율

기준: Quantus 신호 = ETF를 뺀 KOSPI/KOSDAQ 행 중 단계가 `none`이 아닌 것(rs는 `rs ≥ 90`을 leader로 읽음). 우리 신호 = 저장 대상 이벤트. 재현율 = 공통 / Quantus, 정밀도 = 공통 / 우리, 단계 일치 = 공통 중 같은 단계.

### 12/7 (`board_hot`, 표본 안, 보드 부분집합)

| | Quantus | 우리 | 공통 | Quantus만 | 우리만 | 단계 일치 |
|---|---|---|---|---|---|---|
| high52 | 55 | 59 | 55 | 0 | 4 | 54/55 |
| vol | 93 | 299 | 92 | 1 | 207 | 88/92 |
| rs | 107 | 265 | 93 | 14 | 172 | 93/93 |

우리만의 숫자는 vol 207·rs 172가 대부분 "Quantus 보드에 행이 없음"이다(`board_hot`이 부분집합이라 부재가 신호 없음의 증거가 아니다). 행이 있는 종목으로만 보면 vol은 공통 92·우리만 10·Quantus만 0(우리 universe 안), rs는 공통 93·우리만 2·Quantus만 14다.

### 12/8 (`board_all`, 표본 밖, 전체 보드)

| | Quantus | 우리 | 공통 | Quantus만 | 우리만 | 단계 일치 | 둘 다 판정한 종목의 정밀도 / 재현율 |
|---|---|---|---|---|---|---|---|
| high52 | 53 | 53 | 51 | 2 | 2 | 51/51 | 1.000 / 1.000 |
| vol | 319 | 341 | 300 | 19 | 41 | 293/300 | 0.906 / 1.000 |
| rs | 319 | 264 | 260 | 59 | 4 | 260/260 | 0.992 / 0.818 |

"둘 다 판정한 종목"은 우리가 판정 가능(판정 불가가 아님)이고 Quantus 보드에 행이 있으며 우리 universe(STOCK)에 속하는 종목이다.

### 필드 수준 일치 (신호 여부와 무관한 모든 종목)

| | 12/7 `board_hot` | 12/8 `board_all` |
|---|---|---|
| 종가 일치(0.1% 이내) | 397/399 | 2,470/2,484 (99.4%) |
| high52 `pct`(반올림 이내) | 385/392 (98.2%) | 2,426/2,442 (99.3%) |
| high52 `days`(동일) | 390/392 | 2,439/2,442 |
| vol `near_high`(동일) | 396/396 | 2,478/2,479 |
| vol `ratio`(1% 이내) | 150/396 (37.9%) | 681/2,479 (27.5%) |

## 차이 분류

Quantus 쪽 증거가 없어 비교할 수 없는 행은 브리프의 네 분류에 맞지 않아 **비교 불가**를 따로 둔다.

### 12/7 (`board_hot`)

| 신호 | 방향 | 시장 범위 | 가격 기준 | 결측 봉 | 산식 | 비교 불가 |
|---|---|---|---|---|---|---|
| high52 | Quantus만 | 0 | 0 | 0 | 0 | – |
| | 우리만 | 4 (Quantus 보드에 행 없음, 모두 SPAC; 아래 설명 참고) | 0 | 0 | 0 | – |
| | 단계 다름 | 0 | 1 (067010, 신호 세션 고가) | 0 | 0 | – |
| vol | Quantus만 | 1 (900270, `FOREIGN_STOCK`) | 0 | 0 | 0 | – |
| | 우리만 | 0 | 0 | 0 | 10 (거래량 비율 분모) | 197 |
| | 단계 다름 | 0 | 0 | 0 | 4 (상승일 조건) | – |
| rs | Quantus만 | 0 | 0 | 0 | 14 (컷 위치) | – |
| | 우리만 | 0 | 0 | 0 | 2 (정지 직후 재개 종목) | 170 |

### 12/8 (`board_all`)

| 신호 | 방향 | 시장 범위 | 가격 기준 | 결측 봉 | 산식 | 비교 불가 |
|---|---|---|---|---|---|---|
| high52 | Quantus만 | 0 | 0 | 2 (우리 12/8 봉 없음) | 0 | – |
| | 우리만 | 2 (Quantus 보드에 행 없음, SPAC) | 0 | 0 | 0 | – |
| vol | Quantus만 | 17 (REIT 15, 인프라펀드 1, 외국주식 1) | 0 | 2 (우리 12/8 봉 없음) | 0 | – |
| | 우리만 | 10 (Quantus 보드에 행 없음) | 0 | 0 | 31 (거래량 비율 분모: 임계 부근 13, 그 밖 17, Quantus 비율 없음 1) | – |
| | 단계 다름 | 0 | 0 | 0 | 7 (상승일 조건) | – |
| rs | Quantus만 | 1 (`FOREIGN_STOCK`) | 1 (005935 종가 154,800 대 154,500) | 0 | 57 (컷 위치) | – |
| | 우리만 | 2 (Quantus 보드에 행 없음) | 0 | 0 | 2 (정지 직후 재개 종목) | – |

12/7에서 "Quantus 보드에 행 없음"은 high52 4건만 시장 범위로 분류했다. `board_hot`의 high52는 건수가 meta와 같아 완전하므로 행이 없으면 Quantus가 그 종목을 신호로 보지 않은 것이다. 이 4건 중 2건(473000, 474490)은 12/8 전체 보드에 행이 있고 Quantus가 신호를 낸다 — Quantus의 보드 구성이 날마다 달라진다는 뜻이며 구성 기준은 공개되지 않았다.

### 분류별 설명

**시장 범위.**
- Quantus KR 보드는 ETF를 포함한다(12/8: ETF_KR 1,072행, 신호 high52 126·vol 132·rs 20). 이 문서는 ETF를 비교에서 뺐다(우리 universe는 `security_type='STOCK'`).
- Quantus가 KOSPI/KOSDAQ로 올린 비STOCK 41행(REIT, 인프라펀드, 외국주식)도 우리 universe 밖이다. 그중 vol 신호가 17건이다.
- 우리 universe 종목인데 Quantus 보드에 행이 없는 14건(12/8)은 SPAC과 종가 357~6,530원의 저가 종목이다. Quantus의 universe 15,120 중 보드는 11,200행이고(12/7 meta) 구성 기준은 공개되지 않았다. 12/7 `board_hot`의 high52 4건(SPAC)도 같은 경우인데, 그중 473000·474490은 12/8 보드에 행이 있고 12/7과 같은 값(종가 2,095, 신고가 2,100)으로 신호가 난다. 즉 보드 구성이나 신호 부재의 이유는 날마다 다르고, 행이 없다는 사실만으로 둘을 구별할 수 없다.

**가격 기준.** 종가가 다른 행은 12/8에 14개(0.6%)이고 신호 차이로 이어진 것은 005935(삼성전자우, rs 컷 경계) 한 건이다. 12/7의 067010은 Quantus의 52주 고점이 3,000(`close / (1 + pct)` 역산, days 0)인데 우리 KRX 일봉의 12/7 고가는 2,875, 창 안 최고가는 2,885(12/3)다. KRX 일봉에는 3,000이 없고, 단계가 near(Quantus)와 breakout(우리)으로 갈린다. 12/8에도 같은 방향이다(Quantus 역산 고점 약 2,950, 우리 KRX 최고가 2,895). 원인은 모른다(다른 거래소 체결 또는 보정 가격) [unverified].

**결측 봉.** 우리 DB에 12/8 봉이 없는 종목 2개(473000, 474490)가 high52·vol에서 Quantus 신호인데 우리는 `missing_session_bar`로 판정 불가다. 신호 없음으로 세지 않았다. `insufficient_history`(상장 후 253세션 미만) 98~100종목은 Quantus 보드에 행이 있어도(12/8: 41~43종목) 신호가 없어 차이로 나타나지 않는다.

**산식 — 거래량 비율(vol).** 가장 큰 차이다. 우리 정의는 `신호일 거래량 / 직전 20세션 평균`인데 Quantus `ratio`와 1% 안에서 맞는 행은 27.5%(12/8)다. 변형을 시험했다(12/8, `ratio` 1% 이내 비율): 기준 구간 10·15·20·25·30·40·60세션 × 평균·중앙값 × 오늘 포함 여부 전부 중 최고가 직전 20세션 평균(우리 정의)의 27.5%이고, 오늘 포함 18.2%, 거래대금 기준 17.8%, 거래량 0인 날을 뺀 평균 27.9%다. 어느 변형도 이를 넘지 못했다. Quantus 값은 우리 값의 중앙값 0.96배(Quantus/우리)이고 17.5%의 행에서 0.9배 미만, 1.1배 초과는 0.04%다. 즉 Quantus는 거의 항상 우리보다 같거나 작다. 우리 `kr_candles_1d`는 KRX venue 봉만 담고(NXT 일봉 없음) 이 차이를 KRX+NXT 합산 거래량으로 설명할 수 있는지 저장 데이터로는 확인할 수 없다 [unverified]. 이 차이 때문에 우리는 임계값 부근의 종목을 Quantus보다 더 surge로 본다(우리만 31건 중 우리 또는 Quantus 비율이 임계(1.8) ±3% 이내인 것이 13건).

**산식 — 상승일 조건(vol breakout).** Quantus의 breakout 행 177건(12/8)이 전부 등락률 > 0이고, `ratio ≥ 1.8 · near_high · 등락률 ≤ 0`인 9행은 모두 surge다. 우리 v1은 breakout을 "surge이면서 near_high"로만 정의해 하락·보합일의 7건(12/8)과 4건(12/7)을 breakout으로 낸다. 이 11건이 모두 단계 다름의 전부다. 우리 breakout 이벤트 중 종가가 전일 종가 이하인 것은 12/8 7건, 12/7 9건이고, 12/8의 7건은 모두 Quantus가 surge로 본다. **v1 정의에 이 조건이 없다는 것을 비교 후에 알았다**(정의 추론 때 breakout 행의 등락률은 보지 않았다).

**산식 — rs 컷 위치.** Quantus rs ≥ 90인 종목 중 우리 백분위가 90 미만인 것이 12/8에 57건이고 대부분 우리 백분위 88~89다(12/7 14건 모두 88~89). 우리 백분위 컷을 바꾸면(12/8, 둘 다 판정한 2,440종목): 컷 90 → 정밀도 0.992 / 재현율 0.818, 컷 89 → 0.993 / 0.896, 컷 88 → 0.994 / 0.978, 컷 87 → 0.941 / 1.000. 순위 상관(Spearman)은 0.9964(12/8)이다. 즉 두 순위는 거의 같고 컷 위치만 약 2 백분위 어긋난다. 원인은 모른다(백분위 정의, 모집단 크기, 블렌드 가중치가 후보다) [unverified]. 우리만 신호인 4건 중 2건(206560 덱스터, 317240 TS트릴리온; 12/7·12/8 모두)은 12/1~12/4 네 세션이 거래량 0·가격 고정이었다가 12/7에 재개된 종목이고 Quantus rs는 18(12/7)·17(12/8)과 8이다. 정지 구간의 기준 종가 처리 차이일 가능성이 있다 [unverified]. 나머지 2건(073570, 208640)은 Quantus 보드에 행이 없다.

**비교 불가.** 12/7 vol 197·rs 170은 `board_hot`이 부분집합이라 Quantus 값이 없는 행이다. 판정 근거가 없으므로 일치도 불일치도 아니다. 이 때문에 12/7 `우리만` 숫자(vol 207, rs 172)를 정밀도로 읽으면 안 된다.

## v2 후보 (적용하지 않음)

v1은 그대로 두고, 12/8 표본 밖 비교에서 근거가 확인된 세 가지를 새 버전 후보로만 기록한다. 아직 저장된 이벤트가 없으므로 지금 v1을 고쳐도 읽기 호환 문제는 없지만, 그러면 위 일치율이 표본 안 숫자가 되어 이 문서의 비교가 성립하지 않는다. 적용 여부는 설계 세션의 결정이다.

1. **vol breakout에 상승일 조건 추가** (`close > 직전 세션 close`). 12/8 단계 다름 7건과 12/7 4건이 모두 해소된다(우리 breakout 중 종가 ≤ 전일이면서 Quantus 보드에 있는 11건이 모두 Quantus surge). 
2. **rs `leader_percentile`을 88로** 또는 백분위 산식 보정. 12/8에서 정밀도 0.994 / 재현율 0.978. 컷만 바꾸는 것은 원인이 아니라 보정이다.
3. **vol 비율의 분모 확인.** 단순 평균 변형으로는 맞지 않았다. 후보는 거래소 합산 거래량이지만 AT에는 NXT 일봉이 저장되어 있지 않아(`kr_candles_1d`는 KRX venue만) 지금 검증할 수 없다.

## 한계

- Quantus의 정의·보드 구성 기준·계산 시각은 공개되지 않았다. `board_all.json`의 날짜는 종가 일치로 추정했다.
- 12/7 `board_hot`은 vol·rs에서 부분집합이다. 12/7 숫자의 `Quantus만`은 보드에 있는 행에서만 센 것이고, 보드에 없는 vol·rs 신호는 알 수 없다.
- 입력은 12/9에 받은 현재 저장 데이터다. 그날 아침 실행이 본 값과 다를 수 있다(이후의 봉 재작성).
- 비교 스크립트는 일회용이라 저장소에 넣지 않았다. 운영 코드(`pipeline.assemble_universe`, `rules.compute_session`)를 CSV 입력으로 그대로 돌렸고 위 SQL과 입력 해시로 다시 만들 수 있다.
- 신호는 관측일 뿐 주문·순위·점수 입력이 아니다.

## 부록: 차이 전체 목록

표기: `Quantus` = Quantus 값, `우리` = auto_trader v1 값. 분류 뒤 `/`는 세부다: `rs_cut`(rs 컷 위치), `rs_blend`(정지 재개 종목), `boundary`(비율이 임계 ±3% 이내), `volume_basis`(비율 분모), `quantus_no_ratio`(Quantus 비율 없음), `up_day_required`(상승일 조건), `missing_session_bar`(우리 12/8 봉 없음), `close`/`signal_session_high`(가격). `비교 불가`(12/7의 vol 197·rs 170)는 보드에 행이 없는 종목 목록이라 싣지 않는다.

### 12/7 (`board_hot_fresh`)

| 신호 | 방향 | 분류 | 종목 | 근거 |
|---|---|---|---|---|
| high52 | ours_only | market_range/Quantus 보드에 행 없음 | `468760` 유진스팩10호 | Quantus board에 행 없음 / 우리 near (pct -0.018648 days 244) |
| high52 | ours_only | market_range/Quantus 보드에 행 없음 | `473000` 에스케이증권제12호스팩 | Quantus board에 행 없음 / 우리 breakout (pct -0.002381 days 2) |
| high52 | ours_only | market_range/Quantus 보드에 행 없음 | `474490` 유안타제16호스팩 | Quantus board에 행 없음 / 우리 near (pct -0.030162 days 189) |
| high52 | ours_only | market_range/Quantus 보드에 행 없음 | `477380` 미래에셋비전스팩4호 | Quantus board에 행 없음 / 우리 near (pct -0.021127 days 197) |
| high52 | stage_differs | price_basis/signal_session_high | `067010` 이씨에스 | Quantus-implied high 3000, ours 2885 |
| rs | ours_only | formula/rs_blend | `206560` 덱스터 | Quantus rs 18 / 우리 percentile 96 |
| rs | ours_only | formula/rs_blend | `317240` TS트릴리온 | Quantus rs 8 / 우리 percentile 99 |
| rs | quantus_only | formula/rs_cut | `001940` KISCO홀딩스 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `006980` 우성 | Quantus rs 90 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `030190` NICE평가정보 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `037400` 우리엔터프라이즈 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `064240` 홈캐스트 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `078930` GS | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `079160` CJ CGV | Quantus rs 90 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `084695` 대상홀딩스우 | Quantus rs 90 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `089600` KT나스미디어 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `104480` 티케이케미칼 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `225220` 제놀루션 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `280360` 롯데웰푸드 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `362990` 드림인사이트 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `452450` 피아이이 | Quantus rs 90 / 우리 percentile 88 |
| vol | ours_only | formula/boundary | `014825` 동원시스템즈우 | Quantus none ratio 1.77 chg 1.53% / 우리 surge ratio 2.0804 |
| vol | ours_only | formula/boundary | `035080` 그래디언트 | Quantus none ratio 1.78 chg 2.79% / 우리 breakout ratio 1.8094 |
| vol | ours_only | formula/boundary | `075130` 플랜티넷 | Quantus none ratio 1.79 chg 6.35% / 우리 breakout ratio 2.5198 |
| vol | ours_only | formula/boundary | `089590` 제주항공 | Quantus none ratio 1.78 chg 13.73% / 우리 breakout ratio 1.8600 |
| vol | ours_only | formula/boundary | `430690` 한싹 | Quantus none ratio 1.78 chg 13.07% / 우리 surge ratio 2.0865 |
| vol | ours_only | formula/quantus_no_ratio | `206560` 덱스터 | Quantus none ratio None chg 29.84% / 우리 breakout ratio 34.1771 |
| vol | ours_only | formula/quantus_no_ratio | `347770` 핌스 | Quantus none ratio None chg 6.46% / 우리 breakout ratio 10.5668 |
| vol | ours_only | formula/volume_basis | `002680` 한탑 | Quantus none ratio 0.62 chg -2.91% / 우리 surge ratio 5.5693 |
| vol | ours_only | formula/volume_basis | `004150` 한솔홀딩스 | Quantus none ratio 1.54 chg 2.77% / 우리 breakout ratio 2.2060 |
| vol | ours_only | formula/volume_basis | `012790` 신일제약 | Quantus none ratio 1.67 chg -0.15% / 우리 surge ratio 2.3529 |
| vol | quantus_only | market_range/FOREIGN_STOCK | `900270` 헝셩그룹 | Quantus `KOSDAQ`; 우리 universe `FOREIGN_STOCK` |
| vol | stage_differs | formula/up_day_required | `008260` NI스틸 | Quantus surge ratio 1.96 chg -0.15% / 우리 breakout ratio 1.9710 |
| vol | stage_differs | formula/up_day_required | `477760` DB금융스팩12호 | Quantus surge ratio 23.98 chg 0.0% / 우리 breakout ratio 23.9773 |
| vol | stage_differs | formula/up_day_required | `478390` KB제29호스팩 | Quantus surge ratio 3.92 chg 0.0% / 우리 breakout ratio 3.9207 |
| vol | stage_differs | formula/up_day_required | `496070` 신한제16호스팩 | Quantus surge ratio 20.3 chg -0.15% / 우리 breakout ratio 20.2952 |

### 12/8 (`board_all`)

| 신호 | 방향 | 분류 | 종목 | 근거 |
|---|---|---|---|---|
| high52 | ours_only | market_range/Quantus 보드에 행 없음 | `468760` 유진스팩10호 | Quantus board에 행 없음 / 우리 near (pct -0.018648 days 245) |
| high52 | ours_only | market_range/Quantus 보드에 행 없음 | `477380` 미래에셋비전스팩4호 | Quantus board에 행 없음 / 우리 near (pct -0.018779 days 198) |
| high52 | quantus_only | missing_bar/missing_session_bar | `473000` 에스케이증권제12호스팩 | 우리 `missing_session_bar`; Quantus breakout |
| high52 | quantus_only | missing_bar/missing_session_bar | `474490` 유안타제16호스팩 | 우리 `missing_session_bar`; Quantus near |
| rs | ours_only | formula/rs_blend | `206560` 덱스터 | Quantus rs 17 / 우리 percentile 96 |
| rs | ours_only | formula/rs_blend | `317240` TS트릴리온 | Quantus rs 8 / 우리 percentile 99 |
| rs | ours_only | market_range/Quantus 보드에 행 없음 | `073570` 리튬포어스 | Quantus board에 행 없음 / 우리 leader (percentile 90) |
| rs | ours_only | market_range/Quantus 보드에 행 없음 | `208640` 썸에이지 | Quantus board에 행 없음 / 우리 leader (percentile 99) |
| rs | quantus_only | formula/rs_cut | `001250` GS글로벌 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `001530` DI동일 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `001540` 안국약품 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `001800` 오리온홀딩스 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `002680` 한탑 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `002790` 아모레퍼시픽홀딩스 | Quantus rs 91 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `004835` 덕성우 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `004960` 한신공영 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `005440` 현대지에프홀딩스 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `006980` 우성 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `010060` OCI홀딩스 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | formula/rs_cut | `010660` 화천기계 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | formula/rs_cut | `012630` HDC | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `012790` 신일제약 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `020150` 롯데에너지머티리얼즈 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `020560` 아시아나항공 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `021240` 코웨이 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `025770` 한국정보통신 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `032830` 삼성생명 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `032960` 동일기연 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | formula/rs_cut | `033790` 피노 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `035760` CJ ENM | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `037460` 삼지전자 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `037760` 쎄니트 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `039830` 오로라 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `041830` 인바디 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `046310` 백금T&A | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `050890` 쏠리드 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `050960` 수산아이앤티 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `052710` 아모텍 | Quantus rs 91 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `052790` 액토즈소프트 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `055490` 테이팩스 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `059210` 메타바이오메드 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `066670` 디티씨 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `078930` GS | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `084695` 대상홀딩스우 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | formula/rs_cut | `086060` 진바이오텍 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `093050` LF | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `095610` 테스 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `104040` 디에스엠 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `104480` 티케이케미칼 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `134580` 엔키AX | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `148930` 에이치와이티씨 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `225220` 제놀루션 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | formula/rs_cut | `258790` 소프트캠프 | Quantus rs 91 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `280360` 롯데웰푸드 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `282720` 금양그린파워 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `296640` 이노에이엑스 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `307950` 현대오토에버 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `332570` PS일렉트로닉스 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `353200` 대덕전자 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `368770` 파이버프로 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `382800` 지앤비에스 에코 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `388870` 파로스아이바이오 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | formula/rs_cut | `412350` 레이저쎌 | Quantus rs 91 / 우리 percentile 89 |
| rs | quantus_only | formula/rs_cut | `415380` 스튜디오삼익 | Quantus rs 90 / 우리 percentile 88 |
| rs | quantus_only | formula/rs_cut | `452450` 피아이이 | Quantus rs 90 / 우리 percentile 87 |
| rs | quantus_only | market_range/FOREIGN_STOCK | `900260` 로스웰 | Quantus `KOSDAQ`; 우리 universe `FOREIGN_STOCK` |
| rs | quantus_only | price_basis/close | `005935` 삼성전자우 | 종가 Quantus 154800 / 우리 154500.0 |
| vol | ours_only | formula/boundary | `009160` SIMPAC | Quantus none ratio 1.76 chg 5.56% / 우리 breakout ratio 1.8117 |
| vol | ours_only | formula/boundary | `020180` 대신정보통신 | Quantus none ratio 1.76 chg 2.28% / 우리 breakout ratio 2.5137 |
| vol | ours_only | formula/boundary | `032620` GC메디아이 | Quantus none ratio 1.78 chg 1.16% / 우리 breakout ratio 1.8228 |
| vol | ours_only | formula/boundary | `035600` KG이니시스 | Quantus none ratio 1.78 chg 2.51% / 우리 surge ratio 1.8457 |
| vol | ours_only | formula/boundary | `052420` 오성첨단소재 | Quantus none ratio 1.63 chg 2.04% / 우리 breakout ratio 1.8376 |
| vol | ours_only | formula/boundary | `078070` 유비쿼스홀딩스 | Quantus none ratio 1.77 chg 2.24% / 우리 surge ratio 2.3638 |
| vol | ours_only | formula/boundary | `088910` 동우팜투테이블 | Quantus none ratio 1.78 chg 1.99% / 우리 surge ratio 2.1072 |
| vol | ours_only | formula/boundary | `131180` 딜리 | Quantus none ratio 1.79 chg -2.18% / 우리 surge ratio 1.8114 |
| vol | ours_only | formula/boundary | `298830` 슈어소프트테크 | Quantus none ratio 1.76 chg 3.69% / 우리 breakout ratio 1.9066 |
| vol | ours_only | formula/boundary | `304840` 타임X AI | Quantus none ratio 1.06 chg -11.96% / 우리 surge ratio 1.8340 |
| vol | ours_only | formula/boundary | `361390` 제노코 | Quantus none ratio 1.72 chg 6.53% / 우리 breakout ratio 1.8184 |
| vol | ours_only | formula/boundary | `388790` 라이콤 | Quantus none ratio 1.71 chg 3.73% / 우리 surge ratio 1.8449 |
| vol | ours_only | formula/boundary | `452450` 피아이이 | Quantus none ratio 1.77 chg 3.76% / 우리 breakout ratio 1.8314 |
| vol | ours_only | formula/quantus_no_ratio | `206560` 덱스터 | Quantus none ratio None chg 1.44% / 우리 breakout ratio 104.2226 |
| vol | ours_only | formula/volume_basis | `000490` 대동 | Quantus none ratio 0.59 chg 3.36% / 우리 surge ratio 7.1262 |
| vol | ours_only | formula/volume_basis | `006880` 신송홀딩스 | Quantus none ratio 1.11 chg 2.04% / 우리 breakout ratio 2.1150 |
| vol | ours_only | formula/volume_basis | `016450` 한세예스24홀딩스 | Quantus none ratio 1.6 chg -0.24% / 우리 surge ratio 1.8911 |
| vol | ours_only | formula/volume_basis | `019170` 신풍제약 | Quantus none ratio 1.67 chg 1.69% / 우리 breakout ratio 1.8782 |
| vol | ours_only | formula/volume_basis | `026940` 부국철강 | Quantus none ratio 1.7 chg 1.67% / 우리 surge ratio 2.4047 |
| vol | ours_only | formula/volume_basis | `030520` 한컴 | Quantus none ratio 1.61 chg 7.18% / 우리 breakout ratio 2.2933 |
| vol | ours_only | formula/volume_basis | `032500` 케이엠더블유 | Quantus none ratio 1.42 chg 8.33% / 우리 surge ratio 1.9478 |
| vol | ours_only | formula/volume_basis | `043610` KT지니뮤직 | Quantus none ratio 1.35 chg 1.68% / 우리 breakout ratio 2.1843 |
| vol | ours_only | formula/volume_basis | `049800` 우진플라임 | Quantus none ratio 1.69 chg -0.06% / 우리 surge ratio 2.1626 |
| vol | ours_only | formula/volume_basis | `054210` 이랜텍 | Quantus none ratio 0.66 chg 5.56% / 우리 breakout ratio 2.7175 |
| vol | ours_only | formula/volume_basis | `069640` 한세엠케이 | Quantus none ratio 0.79 chg 1.95% / 우리 surge ratio 2.0187 |
| vol | ours_only | formula/volume_basis | `230240` 에치에프알 | Quantus none ratio 1.22 chg 2.21% / 우리 surge ratio 2.4743 |
| vol | ours_only | formula/volume_basis | `250060` 모비스 | Quantus none ratio 0.84 chg 3.1% / 우리 surge ratio 1.9695 |
| vol | ours_only | formula/volume_basis | `275630` 에스에스알 | Quantus none ratio 1.54 chg -6.12% / 우리 surge ratio 2.9433 |
| vol | ours_only | formula/volume_basis | `347770` 핌스 | Quantus none ratio 1.12 chg 2.38% / 우리 surge ratio 2.2538 |
| vol | ours_only | formula/volume_basis | `430690` 한싹 | Quantus none ratio 1.66 chg 13.31% / 우리 breakout ratio 2.2936 |
| vol | ours_only | formula/volume_basis | `453450` 그리드위즈 | Quantus none ratio 0.4 chg 3.75% / 우리 surge ratio 2.5975 |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `0134X0` 대신밸런스제20호스팩 | Quantus board에 행 없음 / 우리 breakout (ratio 8.4950 near_high True) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `060900` 에이전트AI | Quantus board에 행 없음 / 우리 surge (ratio 2.0056 near_high False) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `065770` CS | Quantus board에 행 없음 / 우리 surge (ratio 19.3449 near_high False) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `070300` 퀀텀레일 | Quantus board에 행 없음 / 우리 surge (ratio 2.3984 near_high False) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `095910` 에스에너지 | Quantus board에 행 없음 / 우리 breakout (ratio 2.9178 near_high True) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `131760` 파인텍 | Quantus board에 행 없음 / 우리 surge (ratio 1.9631 near_high False) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `219550` 디와이디 | Quantus board에 행 없음 / 우리 surge (ratio 1.9553 near_high False) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `288180` 케이피항공산업 | Quantus board에 행 없음 / 우리 breakout (ratio 10.4256 near_high True) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `340360` 다보링크 | Quantus board에 행 없음 / 우리 surge (ratio 1.9861 near_high False) |
| vol | ours_only | market_range/Quantus 보드에 행 없음 | `354200` 엔젠바이오 | Quantus board에 행 없음 / 우리 surge (ratio 3.6270 near_high False) |
| vol | quantus_only | market_range/FOREIGN_STOCK | `900270` 헝셩그룹 | Quantus `KOSDAQ`; 우리 universe `FOREIGN_STOCK` |
| vol | quantus_only | market_range/INFRASTRUCTURE_FUND | `415640` KB발해인프라 | Quantus `KOSPI`; 우리 universe `INFRASTRUCTURE_FUND` |
| vol | quantus_only | market_range/REIT | `0030R0` 대신밸류리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `088260` 이리츠코크렙 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `293940` 신한알파리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `334890` 이지스밸류플러스리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `357120` 코람코라이프인프라리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `365550` ESR켄달스퀘어리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `377190` 디앤디플랫폼리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `395400` SK리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `396690` 미래에셋글로벌리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `400760` NH올원리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `404990` 신한서부티엔디리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `432320` KB스타리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `448730` 삼성FN리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `451800` 한화리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | market_range/REIT | `481850` 신한글로벌액티브리츠 | Quantus `KOSPI`; 우리 universe `REIT` |
| vol | quantus_only | missing_bar/missing_session_bar | `473000` 에스케이증권제12호스팩 | 우리 `missing_session_bar`; Quantus surge |
| vol | quantus_only | missing_bar/missing_session_bar | `474490` 유안타제16호스팩 | 우리 `missing_session_bar`; Quantus surge |
| vol | stage_differs | formula/up_day_required | `0037T0` KB제32호스팩 | Quantus surge ratio 10.93 chg -0.05% / 우리 breakout ratio 10.9328 |
| vol | stage_differs | formula/up_day_required | `0101C0` 하나36호스팩 | Quantus surge ratio 2.89 chg -0.1% / 우리 breakout ratio 2.8911 |
| vol | stage_differs | formula/up_day_required | `129260` 인터지스 | Quantus surge ratio 1.98 chg -0.37% / 우리 breakout ratio 1.9952 |
| vol | stage_differs | formula/up_day_required | `158430` 아톤 | Quantus surge ratio 3.11 chg 0.0% / 우리 breakout ratio 3.3333 |
| vol | stage_differs | formula/up_day_required | `256150` 한독크린텍 | Quantus surge ratio 2.19 chg 0.0% / 우리 breakout ratio 2.2046 |
| vol | stage_differs | formula/up_day_required | `477340` 에이치엠씨제7호스팩 | Quantus surge ratio 18.48 chg -0.24% / 우리 breakout ratio 18.5467 |
| vol | stage_differs | formula/up_day_required | `478390` KB제29호스팩 | Quantus surge ratio 11.8 chg 0.0% / 우리 breakout ratio 11.7995 |
