# 데이터 모델·심볼 계약

작업이 이 분야에 닿으면 관련 절을 처음부터 끝까지 읽는다. 절차는 루트 `AGENTS.md` 의 「작업 시작 전 필독 계약」이다. 아래 목차는 일부 절만 담으므로 `grep -nE '^#{2,6} '` 로 전체 절 목록을 본다.

## 목차

- 데이터베이스 정규화 구조
- 해외주식 심볼 변환 시스템
- API 서비스 클라이언트
- 데이터 구조
- Trading Policy YAML 단일 소스 (ROB-646)
- manual_cash 설정 화면 (#671)

## 기준 원문 계약

### 데이터베이스 정규화 구조

**주식 정보와 분석 결과 분리:**

```
stock_info (마스터 테이블)        stock_analysis_results (분석 결과)
├── id (PK)                      ├── id (PK)
├── symbol (UNIQUE)              ├── stock_info_id (FK) → stock_info.id
├── name                         ├── model_name
├── instrument_type              ├── decision (buy/hold/sell)
├── exchange                     ├── confidence (0-100)
├── sector                       ├── price_analysis (4가지 범위)
├── market_cap                   ├── reasons (JSON)
└── is_active                    ├── detailed_text (markdown)
                                 └── prompt
```

**장점:**
- 종목 정보 중복 방지
- 종목별 분석 히스토리 추적 용이
- `stock_info_service.py`의 `create_stock_if_not_exists`로 자동 생성/조회

**조회 패턴:**
- 최신 분석: Correlated Subquery 또는 Window Function 사용
- 히스토리: `stock_info_id`로 JOIN하여 시간순 정렬

### 해외주식 심볼 변환 시스템

**배경:** 해외주식 심볼은 서비스마다 다른 구분자를 사용함 (예: 버크셔 해서웨이 B)
- Yahoo Finance: `BRK-B` (하이픈)
- 한국투자증권 API: `BRK/B` (슬래시)
- DB 저장 형식: `BRK.B` (점) ← **기준**

**구조:**
```
app/core/symbol.py              # 심볼 변환 유틸리티
├── to_kis_symbol()             # DB → KIS API (. → /)
├── to_yahoo_symbol()           # DB → Yahoo Finance (. → -)
└── to_db_symbol()              # 외부 → DB (- 또는 / → .)
```

**적용된 파일:**
- `app/services/brokers/kis/` - KIS API 호출 시 자동 변환
- `app/services/brokers/yahoo/client.py` - Yahoo Finance 호출 시 자동 변환
- `app/jobs/` - 심볼 비교 시 정규화 (주요 브로커/job 호출부에 배선)
- `app/services/kis_holdings_service.py` - 보유주식 조회 시 정규화
- `app/services/kis_trading_service.py` - 매도 주문 시 정규화

**Alpaca 암호화폐 USD 페어 (hk 7994):** `to_alpaca_pair_symbol`은 `BTC/USD`(자산·시세 형식)를, `to_alpaca_position_symbol`은 `BTCUSD`(포지션·주문 조회 형식)를 만든다. 둘 다 입력이 `BTC/USD` 또는 `BTCUSD`인 USD 암호화폐 페어만 받고, USDT·점·하이픈 형식은 `ValueError`다. 암호화폐 계정 데이터에만 쓴다. 주식 심볼의 DB 점 표기 규칙과 별개이며 이 함수로 주식 심볼을 바꾸지 않는다.

**DB 테이블 (해외주식 심볼 저장):**
| 테이블 | 컬럼 | 설명 |
|--------|------|------|
| `stock_info` | `symbol` | 종목 마스터 |
| `manual_holdings` | `ticker` | 수동 잔고 (토스 등) |
| `stock_aliases` | `ticker` | 종목 별칭 매핑 |
| `symbol_trade_settings` | `symbol` | 종목별 거래 설정 |

**마이그레이션:** 기존 데이터가 `-` 또는 `/` 형식이면 `.` 형식으로 변환 필요
```bash
# scripts/migrate_symbols_to_dot_format.sql 실행
psql -d your_db -f scripts/migrate_symbols_to_dot_format.sql
```

**테스트:**
```bash
uv run pytest tests/test_symbol_conversion.py -v
```

### API 서비스 클라이언트

```
app/services/brokers/
├── upbit/       # Upbit API (암호화폐) — client.py, orders.py, public_trades.py
├── yahoo/       # Yahoo Finance API — client.py
├── kis/         # 한국투자증권 API — client.py, account.py, domestic/overseas_orders.py, market_data 등 (파일 분할)
└── toss/ · kiwoom/ · alpaca/ · binance/   # 기타 브로커
app/services/
├── upbit_websocket.py       # Upbit 실시간 시세
└── redis_token_manager.py   # Redis 기반 토큰 관리
```

**주의사항:**
- KIS 분봉 API는 `time_unit` 파라미터가 제대로 작동하지 않는 알려진 이슈 있음
- Upbit은 실시간 WebSocket과 REST API 모두 지원

### 데이터 구조

**KR/US 심볼 유니버스 (DB 단일 소스):**
```
app/services/
├── kr_symbol_universe_service.py   # KR 심볼 조회/동기화
├── upbit_symbol_universe_service.py # Upbit 심볼 조회/동기화
└── us_symbol_universe_service.py   # US 심볼 조회/동기화

scripts/
├── sync_kr_symbol_universe.py      # KR 유니버스 DB 동기화
├── sync_upbit_symbol_universe.py   # Upbit 유니버스 DB 동기화
└── sync_us_symbol_universe.py      # US 유니버스 DB 동기화

DB Tables:
├── kr_symbol_universe
├── upbit_symbol_universe
└── us_symbol_universe
```

**특징:**
- KR/US 종목 검색 및 라우팅은 DB 테이블을 단일 소스로 사용
- Upbit 심볼/마켓 해석도 DB 테이블(`upbit_symbol_universe`)을 단일 소스로 사용
- 배포/마이그레이션 직후 심볼 유니버스 sync 스크립트 실행이 필요

### 시장 별칭·KST 날짜·정렬 단일 원천

- **시장 별칭**: `app/core/market.py` 가 자유 입력 `market` 의 별칭 → `kr`/`us`/`crypto`
  매핑을 정한다. `tooling/shared.normalize_market`, `tooling/market_normalization`,
  `services/market_data/service._normalize_market` 은 이 표를 쓴다. 출력 어휘(`kr` vs
  `equity_kr`)와 미지 값 처리(예외 vs `None`)는 호출자가 유지한다. 별칭을 모듈별로 다시
  정의하지 마라(`tests/core/test_market_aliases.py`). 표에 없는 표기(`btc`, 브로커별 표기 등)를
  더 받는 호출자는 그 표기만 자기 모듈에 두고 나머지는 `market_key` 에 맡긴다.
- **국내 종목코드로 시장 추론**: 시장을 모르는 심볼이 국내 종목인지는
  `app.core.symbol.looks_like_kr_equity_code` 로 판정한다(숫자로 시작하는 6자 영숫자 —
  `005930`·`00680K`·`0256C0`). `isdigit()`·`\d{6}` 로 판정하면 영문이 든 단축코드가 미국
  종목으로 분류된다. 시장이 이미 KR 인 값의 형식 검사는 `KR_SHORT_CODE` 다.
- **오늘 날짜**: KST 기준 "오늘"은 `app.core.timezone.today_kst()` 를 쓴다. 호스트 시간대에
  의존하는 `date.today()` 는 UTC 호스트에서 00–09시 KST 동안 하루 늦다.
  미국 시장 날짜는 `today_us()`(뉴욕 달력일; 20:00 ET 에 넘어가는 원장 거래일이 아니다)다.
  Ruff `DTZ002`·`DTZ003`·`DTZ005`·`DTZ011` 이 `app/`·`scripts/` 의 시간대 없는 now/today 를 막는다.
- **USD/KRW 폴백**: 모든 실시간 소스가 실패했을 때의 마지막 값은
  `exchange_rate_service.USD_KRW_FALLBACK_RATE` 하나다. 시세가 아니며 쓰는 쪽은 경고/에러로
  드러내야 한다.
- **결정적 정렬**: `LIMIT`·`DISTINCT ON`·"최신 1행" 조회는 마지막 정렬 키로 `source`/`id`
  같은 tiebreaker 를 둔다(같은 날짜·같은 `computed_at` 의 여러 소스 행이 실행마다 바뀌지
  않게).

### Trading Policy YAML 단일 소스 (ROB-646)

`config/trading_policy.yaml` = 매매 판단 임계값/decision rule 단일 소스 (ROB-643 플레이북 policy_keys에서 시드). **operator PR로만 편집 — 쓰기 도구 없음.**
정규 발굴 독립 지지 계열 최소 개수는 `screen.independent_support_source_count_min`으로 reserve-net과 분리되며, 이는 완화가 아니다.

- **스키마/로더**: `app/schemas/trading_policy.py`, `app/services/trading_policy_service.py`
- **MCP 도구**: `get_trading_policy(market, lane)` — market×lane 임계값 + lane-scoped `decision_rules` + `{version, content_hash}` echo; 없는 키는 `success=false, error=unknown_key`
- **버전 스탬핑 계약**: 판정 기록(evidence_snapshot·trade_retrospectives·forecast)은 `{version, content_hash}` 인용. `get_operating_briefing`가 run-start에 `policy_version` echo.
- **강제 범위**: 섹터 클러스터 집중도는 매수 프리뷰와 reserve-net consumer에서 계산한다. `order_validation`은 `sector_concentration` 필드로, reserve-net은 `plan.sector_cluster_cap_advisories` 및 생성 proposal의 `source_asof.sector_cluster_cap_advisories`로 **fail-open 경고·기록만** 남긴다. `portfolio.sector_cluster_cap_pct` 초과 자체는 차단 근거가 아니다. 단, 섹터 미상·음수 집중도 데이터·`max_symbols_per_sector_cluster` 등 별도 코드 가드는 그대로 fail-closed다. 나머지 임계값은 advisory.
- **KR 1주 예외 (§664)**: `buy.per_symbol_notional_krw_range.one_share_exception`(`absolute_ceiling_krw` 10,000,000 · `max_deep_rungs` 1)은 US §139차 미러다. 코드 소비자는 `decision_table_validate` 하나뿐(`app/services/decision_table_validate/one_share_exception.py`) — 매수·1주·`price_max` ≤ 상한·정규 KRX 코드 단일 심볼·파킹 allowlist 심볼(459580/357870) 아님·행의 계좌/심볼에 **정확히 결속된** `position_quantity eq 0` 조건 1개·그 밖에는 **엄격한 무(無)자유텍스트 문법**(ASCII·Cc/Cf 금지, 닫힌 키, scenario_id·condition source 는 정확한 템플릿, invalidation 빈 리스트, thesis 필드 닫힌 enum, sector_concentration 숫자만, 값은 타입이 있는 숫자/bool)·표 전체(정규화 키) 심볼당 매수 rung 1개일 때만 밴드 초과를 허용한다(보유 침묵은 신규 진입이 아니다; 문법 정본은 `docs/runbooks/decision-table-validate.md`). per-order 자동승인 캡(KR 2,000,000)은 불변이며 초과 1주는 카드로 강등된다. 스키마는 밴드 `unit` 과 같은 통화의 상한 키 하나만 허용한다.
- **관할**: 판단 임계값/decision rule 전용. fail-closed 코드 가드(손실매도/ladder/RSI 스코어링)·`symbol_trade_settings`(라이브 사이징)·`trade_profile`(dead)와 분리. migration 0.

### daily_plan 정책 키 (5750 T0, hk 5949)

`config/trading_policy.yaml`의 최상위 `daily_plan` 블록은 KR 일일 계획 v0의 파라미터다
(`docs/design/5750-kr-daily-plan-v0.md` §9.2 Q2·Q5). 값은 `no_add_floor_pct: -8`(KR 전용,
기계식 손절 floor와 별개의 고정 상수), `max_adopt: 10`, `judged_top_n: 20`,
`carry_max_sessions: 5`다. 스키마 `DailyPlanPolicy`는 `extra="forbid"`이며 블록은 필수다.
T0 시점에는 이 블록을 읽는 코드가 없다. 🔴 변경 띠(§6.2 항목 5)는 설계상 봉인 때 고정되는
값이라 이 블록에 숫자로 두지 않는다(T7 봉인에서 정한다). 이 블록을 더하면 정책 `content_hash`가
바뀌므로 정책을 인용하는 기록은 새 해시를 따른다. 값은 operator PR로만 바꾼다.

### manual_cash 설정 화면 (#671)

`user_settings.manual_cash`(`MCP_USER_ID` 행)는 `get_available_capital_impl` 의 가용자금 합계와 §177차 `buy.deployment_cap` 분모의 **파킹 항**이다. `/invest/settings/manual-cash` 가 운영자 입력 전용 편집 화면이다.

- **서비스**: `app/services/manual_cash_settings.py` — 검증(0 이상 정수 KRW, 계좌당·합계 ≤ `MANUAL_CASH_MAX_KRW`=100억, bool/float/NaN/Infinity/문자열 거부) · stale 규칙 단일 정의(`MANUAL_CASH_STALE_AFTER`=3일, `portfolio_cash._is_stale_manual_cash` 가 위임) · 저장
- **라우터**: `app/routers/invest_manual_cash.py` — GET(세션 인증) / PUT(`require_admin`, `/invest/api/*` CSRF). 🔴 쓰기 대상은 로그인 사용자 행이 아니라 capital read 가 읽는 `MCP_USER_ID` 행이다.
- **저장 형태**: `{"amount": <합계 int>, "accounts": [{name, amount}], "source": "operator_confirmed", "origin", "confirmed_by_user_id", "confirmed_at"}` — JSONB 라 마이그레이션 0. 기존 reader 는 `amount` 만 읽는다.
- 🔴 **서버 강제 가드**: 저장값 대비 50% **초과** 변경(또는 없음/0/판독불가 → 양수)은 `confirm_large_change=true`(StrictBool) 없으면 409 `confirm_required`. `expected_updated_at` 불일치(MCP 등 다른 경로가 먼저 갱신)는 409 `stale_form`. 행이 없던 상태에서의 최초 저장은 `INSERT … ON CONFLICT DO NOTHING` 이라 그 사이 다른 경로가 먼저 넣은 행을 덮어쓰지 않고 `stale_form`. 모두 쓰기 0. 확인 대화상자의 초기 포커스는 '취소'(Enter 오확정 방지).
- **자동 추정·잔고 prefill 금지**: 행은 운영자가 마지막으로 저장한 breakdown 에서만 채운다.
- **reader 경화**: 저장된 `amount` 가 0~`MANUAL_CASH_MAX_KRW` 정수가 아니면(NaN/Infinity/음수/소수/상한 초과/판독불가) `invalid_amount=true`, 합계·deployment_cap 파킹 항 제외(`absent_treated_as_zero`) + `errors` 에 표면화. 어떤 경로로 들어온 행이든 파킹 항은 상한을 넘지 못한다.
- **stale 은 경고일 뿐이다 (hk 6017, 운영자 2026-11-21)**: `MANUAL_CASH_STALE_AFTER`(3일) 초과 저장값도 유효하면 `total_orderable_krw`·deployment_cap 파킹 항에 나이와 무관하게 그대로 포함된다. `stale_warning`(MCP)·`stale`/`stale_at`(화면) 표시는 유지되고, deployment_cap 은 `parking_balance_source="operator_value_stale_warning"` 을 방출하며 `cap_is_lower_bound=false` 다(파킹 항이 0이 아니라 측정값이므로). 폐기된 `stale_treated_as_zero` 어휘는 더 이상 방출되지 않는다. 제외되는 것은 invalid/unreadable 값뿐이다.
- MCP `set_user_setting("manual_cash", …)` 경로는 남아 있으나 같은 금액 규칙(0~100억 정수, 정수 float 는 int 로 정규화, `accounts` 는 합계 일치)으로 검증되고, 호출자가 넣은 출처 키(`source`/`origin`/`confirmed_*`)는 버린 뒤 `source="mcp_set_user_setting"` 로 찍는다 — 이 경로는 `operator_confirmed` 를 사칭할 수 없다. 단 50% 확인·`expected_updated_at` 가드는 화면 경로 전용이다. 다른 키는 영향 없음.

### parking_exclusion 설정 (#883)

`user_settings.parking_exclusion`(`MCP_USER_ID` 행)은 캐시 스윕 플레이북(#879)이 세션 종료 파킹 전에 읽는 통화별 제외 금액이다 — 스윕은 이 금액만큼 현금을 파킹하지 않고 남긴다.

- **저장 형태**: `{"KRW": <금액>, "USD": <금액>}` — 키는 `PARKING_EXCLUSION_CURRENCIES`(`KRW`·`USD`)의 부분집합만 허용, 값은 0 이상 유한 JSON 숫자 또는 10진 문자열. JSONB 라 마이그레이션 0.
- **서비스**: `app/services/parking_exclusion_settings.py` — 파서·쓰기 검증 단일 정의. 🔴 **어떤 요소라도 malformed 면 값 전체가 None 이다** (부분 유효한 객체도 적용하지 않는다): 비-객체·미지 통화 키·bool·중첩 객체/리스트·음수·비유한(NaN/Infinity)·파싱 불가 문자열 전부 거부.
- **읽기 경로**: MCP `get_parking_exclusion()` (인자 없음 — 이 키 하나만 읽는 typed read, 다른 user_settings 키는 절대 읽을 수 없다). `default` 프로파일에서 `ORDER_PROPOSALS_ENABLED` 게이트 뒤에만 등록되고, 레인 manifest 상으로는 kr/us 실행 레인만 노출된다. 응답은 닫힌 `status` 어휘: `"ok"`(행 없음 또는 well-formed — 없는 통화는 `"0"` 기본값, 금액은 정확한 10진 문자열) / `"unknown"`(malformed·읽기 실패 — `exclusions=null`). 🔴 **unknown 은 결코 0이 아니다** — 스윕 소비자는 `status=="ok"` 일 때만 파킹하고, `unknown` 이면 아무것도 파킹하지 않는다.
- **쓰기 경로(운영자 전용)**: `set_user_setting("parking_exclusion", …)` — default 프로파일의 기존 범용 writer 경로. 레인 세션에는 노출되지 않는다. 같은 닫힌 형태로 검증해 오타 저장이 나중에 `"unknown"` 으로 조용히 표면화되지 않게 하고, 금액은 10진 문자열로 정규화해 저장한다. 다른 키에는 영향 없음.

## 유지 규약

새 기능·안전 경계·계약을 추가하거나 변경할 때에는 관련 분야 계약을 같은 PR에서 갱신하고, 필요하면 루트 `AGENTS.md`의 최소 하드룰과 「계약 찾아보기」 표도 함께 갱신한다.

### 일봉 최초 수신과 값 개정 (hk 7095)

운영자 결정 `decision/2026-11-28/at-operator-list-recommended` 항목 6(a). 추가형이며 소급하지 않는다.

- **열**: `public.{kr,us,crypto}_candles_1d.first_received_at`(nullable). 첫 INSERT 때만 정해지고 갱신하지 않는다. 기존 행은 NULL 이다(최초 수신을 모른다). 마이그레이션 `20261129_hk7095_daily_rcpt` 는 기본값 없이 열을 더한 뒤 `DEFAULT now()` 를 설정하므로 저장소 밖의 insert-only 수집기(Alpaca·Kiwoom·NHPlug)가 넣는 새 행도 값을 받는다.
- **개정 표**: `public.{kr,us,crypto}_candles_1d_revisions` — 시장별 하나다. 식별자(KR `venue`, US `exchange`, crypto `instrument_id`)와 값(US `adj_close`, crypto nullable `quote_volume`·`is_closed`)이 달라 한 표로 합치면 키·이전값 열이 nullable 이 된다. 열은 봉 키, `prev_*`, `prev_ingested_at`(바꾸기 전 행의 기록 시각), `new_*`, `observed_at`(행의 새 `ingested_at` 과 같다), `batch_id`, `kind`(`change`|`confirmation`; CHECK 는 `confirmation` 의 `prev_*` 와 `new_*` 가 같음을 강제한다). FK 는 없다(캔들 표는 hypertable).
- **쓰기**: `DailyCandlesRepository` 가 개정 표의 유일한 writer 다. 배치마다 ① 새 봉 삽입(`first_received_at` = `ingested_at`, `DO NOTHING`) ② 기존 봉이 값이 다르고 기존 소스 우선순위가 허용할 때만 행을 잠근 뒤 같은 문장에서 개정 1행을 더하고 갱신한다. 한 배치에 같은 봉이 두 번 있으면 순서대로 적용된다. 🔴 **동일 값 재작성은 아무것도 쓰지 않는다**, 단 하나의 예외가 정착 확인이다(설계 세션 결정 2026-11-29, hk 7095): 저장된 `ingested_at` 이 봉의 정착 시각보다 이르고, 같은 값을 돌려준 제공자 요청이 정착 시각 이후에 **시작**했으면(`DailyCandleRow.fetch_started_at`) `kind='confirmation'` 개정 1행(같은 값)을 더하고 `ingested_at` 만 올린다. 쓰기 시각은 증거가 아니다 — 정착 전에 받은 값이 뒤에 저장될 수 있다(US 는 100종목을 모은 뒤 쓴다). `fetch_started_at` 은 일봉 동기화(`DailyCandleSyncService`)만 채운다. 읽기 경로 write-back 은 비워 두므로 확인하지 않는다. Upbit 일봉 캐시는 닫힌 봉만 담는다. 정착 시각은 retro 의 봉 마감과 같다: KR 20:00 KST, US 그 날짜의 XNYS 정규장 마감(조기 폐장·서머타임 반영, 확정 세션이 아니면 확인 없음), crypto 다음 UTC 자정. 확인은 값 변경이 아니며(값 변경을 세는 읽기는 `kind='change'` 만 센다) 값을 바꾸지 않으므로 소스 우선순위(crypto 마감 동일 소스 보존 포함)가 막지 않는다. 확인 뒤의 동일 값 재작성은 다시 아무것도 쓰지 않는다. 기존 행(`first_received_at` NULL)에도 같은 규칙이 적용된다. 따라서 `ingested_at` 은 "마지막 저장 시도"가 아니라 마지막 값 변경 또는 정착 확인 시각이다. 소스 변경은 숫자가 같아도 값 변경이다. 우선순위(KR/US fallback 교체 규칙, crypto 마감 동일 소스 보존, `update_adj_close=False`)는 바뀌지 않았다. 일봉 동기화의 `batch_id` 는 `daily-sync-<uuid>`, 그 밖의 쓰기는 `daily-upsert-<uuid>` 다.
- **DB 가드**: 개정 표의 UPDATE·DELETE·TRUNCATE 는 모든 역할에 트리거가 거부한다. `at_app` 은 조건부 SELECT·INSERT(+시퀀스)만(하드룰 18). downgrade 는 개정 행이나 `first_received_at` 값이 하나라도 있으면 거부한다.
- **KR 정착 규칙 (hk 7647)**: `kr_candles_1d` 의 KR 봉은 **KST 세션 날짜가 그 실행의 KST 오늘보다 엄격히 앞설 때만** 저장한다. 거래일 당일의 봉은 장중·애프터마켓 가격이지 정착 종가가 아니며, 위 정착 시각(20:00 KST)은 저장된 봉을 정착으로 읽는 시계일 뿐이다 — 당일 봉을 쓰면 애프터마켓 체결가가 정착 종가로 읽힌다(hk 7647 감사: 105,560 의 2026-12-01 KRX 행이 20:28 KST 에 151,000 으로 저장됐고 KRX 정규장 종가는 150,100). 규칙은 순수 헬퍼 `app/services/daily_candles/kr_daily_bars.py`(`kr_daily_bar_is_settled`·`kr_run_date`·`drop_same_day_kr_rows`) 하나에 있고 네 writer 가 모두 그것을 쓴다: 일봉 동기화(`DailyCandleSyncService._sync_kr`, hk 6245), 읽기 경로 write-back(`daily_candles.read_service.write_back_kr`, `mcp_server.tooling.market_data_indicators._cache_first_kr`), `kr_candles_1d` 에 직접 쓰는 운영 수집기(`brokers.kiwoom.stage2_daily_collect`, `brokers.nhplug.live_period_collect`). 읽기 경로는 저장만 거르고 호출자에게 라이브 프레임을 그대로 돌려준다. 읽기 게이트도 같은 규칙을 따른다: `cache_is_fresh_equity` 의 KR 신선 기준은 최신 **정착** 세션(오늘 이전 마지막 XKRX 세션)이므로, 장 마감 뒤 저장소의 최신 봉은 전일이고 그 상태가 신선이다 — 오늘 세션을 기준으로 두면 15:30 KST 부터 다음 동기화까지 모든 읽기가 저장될 수 없는 라이브 fetch 로 떨어진다. US(`XNYS`)는 당일 종가가 정착이라 규칙이 그대로다. 같은 날 봉은 저장소(`DailyCandlesRepository`, 개정 로그의 유일한 writer)에 도달하지 않으므로 그 봉의 개정 행도 생기지 않는다. 정착된 봉은 다음 KST 날짜의 실행(일봉 동기화 07:10 포함)이 쓴다.
- **KRX 공식 종가 대조 (hk 8568)**: 위 KR 정착 규칙을 통과한 봉도 정규장 종가라는 보장은 없다 — KIS `J` 일봉(`FHKST03010100`)의 행에는 종가가 확정값인지 알려 주는 필드가 없고 수집기는 `stck_clpr` 를 그대로 저장한다. 2026-12-04(금) 세션을 12-05(토) 07:11 KST 에 받은 005930 종가는 190,900, KRX 공식 종가는 188,800 이었다. 운영 읽기(2026-12-08): 11-30·12-01·12-04 의 `change` 개정은 날짜당 2,305–2,315행이고 모두 `kis`→`kis` 이며 종가 2,244–2,253행, 고가 344–965행, 저가 259–644행, 시가 12–15행, 거래량 6–7행이 바뀌었다. [추론] KIS 는 다음 영업일 처리를 하기 전까지 지난 세션 행에 애프터마켓 체결가를 남긴다(평일 아침에 받은 12-02·12-03 은 개정 10–11행, 토요일 아침에 받은 12-04 는 당일 20시에 받은 날과 같은 모양이다). 그래서 `krx_official_daily` 에 그 세션의 행이 있으면 `DailyCandlesRepository.reconcile_kr_with_official` 이 저장된 KRX 봉의 `open`·`high`·`low`·`close` 를 공식 값으로 맞추고 `change` 개정을 남긴다(`batch_id` 접두 `krx-official-`). `volume`·`value`·`source` 는 그대로이고 봉을 새로 만들지 않으며 개정 로그 밖의 쓰기는 없다. 🔴 **저장 시가와 공식 시가가 같을 때만** 고친다(hk 8568 설계 세션 승인): 저장 봉은 KIS 수정주가(`FID_ORG_ADJ_PRC="0"`)이고 공식 행은 그날 거래된 원주가를 한 번 저장한 것이라, 이후 기업행위로 다시 조정된 봉을 무조건 덮으면 수정주가가 원주가로 되돌아간다. 애프터마켓 거래는 시가를 움직이지 못하고 다시 조정된 봉은 시가가 다르다. 시가가 다르거나 공식 행에 정규장 시·고·저가 없는(0·NULL) 행은 그대로 두고 `left_unverified` 로 센다. 공식 행이 없는 세션은 아무것도 쓰지 않는다(값을 만들지 않는다). 실행 위치는 둘이다: `scripts.collect_krx_official_daily --commit` 이 성공한 뒤 그 세션, 그리고 KR 일봉 동기화 끝에 최근 21일(오늘 제외) — 대사 뒤의 동기화가 잠정값을 다시 써도 같은 실행에서 되돌린다. 읽기 경로 write-back 은 대사를 부르지 않으므로 그 쓰기는 다음 동기화까지 남을 수 있다. 21일보다 오래된 봉은 소급하지 않는다. 스케줄 등록은 늘지 않는다.
- **인덱스**: `(symbol, time, venue|exchange, id)`·crypto `(instrument_id, time, id)`. 동기화는 개정 표를 읽지 않고 바뀐 봉에만 INSERT 하므로 추가 비용은 PK 와 이 인덱스뿐이고, 조회 경로는 한 종목의 봉 시각 목록이다. 파티션은 이 삽입을 싸게 만들지 않아 두지 않았다.
- **읽기**: retro/v1 `retro_symbol_events`(MCP·분석 계약)만 개정 로그를 읽는다.
- **한계**: 저장소를 거치지 않는 UPDATE 는 개정을 남기지 않는다(리더의 로그 완결 검사가 그 행의 최초 수신 증명을 거부한다). 이전 코드로 되돌린 상태의 쓰기도 같다.

### 판단 근거와 주문 시도 연결 (hk 4182)

`review.decision_evidence`, `decision_evidence_rungs`, `decision_reference_prices`,
`decision_order_links`, `decision_order_link_outcomes`는 전향 기록 전용이다.
`DecisionEvidenceService`만 쓰며 호출자가 트랜잭션을 소유한다. 판단 입력의 정규화
JSON SHA-256을 저장하고, 금액에는 정확한 decimal을 쓴다. 다섯 테이블은 UPDATE ·
DELETE · TRUNCATE를 거부하며 downgrade는 행이 하나라도 있으면 거부한다. 시도는
`attempt_id`마다 별도 행이고 `(account_scope, send_key)`는 유니크가 아니다. 결과는
시도당 최대 한 행이다. rung·가격·시도는 존재하는 판단을 참조하고 rung 인덱스는
0 이상이다. 가격 관측 시각은 시간대가 있어야 한다. 제안 생성은 판단 행과 rung·참조
가격을 같은 트랜잭션에 기록하고 `order_proposals.decision_id`를 INSERT 때만 설정한다.
세션의 후보 참조는 실제 후보를 확인한 뒤 `recorded`로 기록한다. 매수 place에 한해
같은 KST 날짜의 admitted 후보를 서버가 찾은 경우는 `inference`다. 후보의 관측 가격이
양수이면서 저장 가능한 정확한 decimal이 아니면 연결은 유지하고 가격은 생략한다.
기각 forecast의 판단 근거 연결은 세 시장(`equity_kr`, `equity_us`,
`crypto`)만이며, `forex`·`index` forecast는 연결 없이 기존대로 저장한다. hk 5719 로 같은 기각 판단에 `declined_*` 입력(would-be 지정가·수량 또는 금액, 선택 시세·계좌 모드)을 주면 BUY rung 0 과 `limit` 참조가가 함께 기록된다. 입력이 없으면 종전 기록과 같다. 기존 행
소급은 없다. 판단의 stop·target 가격, rung의 수량·금액·지정가, 참조 가격은
`numeric(38,12)`로 원래 제안의 정밀도를 보존한다. 이 정밀도는 downgrade에서도 좁히지 않는다.

### 정산 일봉 파생 지표 (hk 8738)

`public.daily_indicators`는 KR KRX와 US 거래소별 정산 일봉을 세션 단위로 저장한다.
논리 키는 `(market, symbol, venue, session_date, definition_version)`이다. 전체 입력 봉의
시각·값·`ingested_at`을 해시한 `input_fingerprint`를 물리 키에 더한다. 같은 입력은
건너뛰며 수정 입력은 새 행으로 추가한다. barlab이 테이블을 소유할 때는 `DAILY_INDICATORS_REFRESH_ENABLED=false`로 AT 생산자를 끌 수 있다. `read_daily_indicators`는 지정 세션이 해당
시장 정산 기준을 충족할 때만 논리 키별로 `computed_at < known_at`인 최신 행을 반환한다.
RSI14와 ATR14는 MCP와 동일한 최근 250봉을 사용한다. 최대 255봉을 읽고 52주 고저는
최소 200봉으로 최근 252봉을 평가하며 동률은 가장 최근 봉을 사용한다. 수익률은
5/21/63/126/252 거래 봉 전 종가 대비 비율이다. 거래대금 중앙값은 현재 포함 최근 20봉,
거래량 비율은 현재 거래량을 직전 20봉 평균으로 나눈 값이다. 계산할 수 없는 값은
NULL과 `missing_reasons` 코드(`insufficient_history`, `invalid_input`, `undefined`,
`no_volume`)로 저장한다. KR은 기존 일봉 동기화와 공식 KRX 대사 끝에서 적재한다. US의
`fillwire-daily-candles-us`는 `us_candles_1d` 봉을 기록한다. Python 경로
`scripts.sync_daily_candles --market us`도 실행되면 `DailyCandleSyncService`가
`refresh_daily_indicators`를 호출해 `DAILY_CANDLE_SYNC_BARS_US` 정산 세션의 지표를 기록한다.
새 스케줄 구성에서는 `at-batch2-daily-indicators-us`가 Fillwire DAG를 child run으로 성공
완료한 뒤 최신 정산 XNYS 세션의 지표를 기록한다. 설계 세션은 이 orchestration을 등록하기
전에 기존 TaskIQ 및 `at-batch2-daily-candles-us` Python sync 일정을 비활성화해 두 경로가
겹쳐 쓰지 않도록 한다. Dagu 등록 자체는 저장소가 하지 않는다.
`python -m scripts.backfill_daily_indicators --market kr --sessions 5`는 기본 읽기 전용
미리보기이며 `--commit`을 명시하면 추가한다. 심볼은 기본 100개씩 묶고 묶음 사이 1초 쉬며,
각 INSERT 문은 최대 100행이다. `--batch-size`, `--pause-seconds`, `--max-rows`로 이 한도를
조정할 수 있다.

KR 52주 고저와 거래량 비율은 KR 신호의 세션 배열과 공식값 대사·정착·누락 검사를
공유한다. US는 단축장까지 반영한 정규장 마감 이후 수신한 봉만 확정 입력으로 사용한다.
이 검사는 위 사유 외에 `missing_session_bar`, `unsettled_bar`,
`official_close_conflict`, `invalid_bar`, `halted_suspect`를 남길 수 있다.
각 지표는 해당 시장 세션 배열에서 필요한 구간을 검사한다. 세션 중간에 누락 봉이
있거나 값에 NaN·무한대가 있으면 영향 지표를 NULL과 사유로 남긴다. 지문은 세션 배열,
명시된 봉·공식 값, epoch 수신 시각으로 계산한다. 동기화와 공식 대사 실행은 KR 최근
21일의 정산 세션과 US 동기화 봉 수에 해당하는 정산 세션을 다시 검사한다. KR 대사가
전체 KRX 봉을 수정할 수 있으므로 적재도 활성 유니버스로 제한하지 않는다. 범위 밖의
개정 영향을 반영하려면 백필 CLI에서 해당 세션을 포함해 실행한다.
스냅샷이 하나라도 있으면 마이그레이션 downgrade를 거부한다.

정의 버전 2(hk 8739)는 지표를 새 스케일 없는 `numeric` 열에 저장하며 기존 v1 수치 열은 보존한다. 원본 Decimal
값은 문자열로 전달해 JSON 숫자 역직렬화에서 생기는 정밀도 손실을 피하고, Wilder
RSI14는 응답용 반올림 전 값을 저장한다. RSI14와 ATR14의 지문은 계산에 실제 사용한
순서의 수치 배열을 식별한다. 일치하는 지문과 조회 시점에 유효한 세션 행이 있을 때만
저장값을 쓰며, 각 소비자는 기존 검증, 출처 표시, 응답 정밀도를 유지한다.
