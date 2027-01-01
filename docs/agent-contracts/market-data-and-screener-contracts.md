# 시장 데이터·스크리너 계약

작업이 이 분야에 닿으면 관련 절을 처음부터 끝까지 읽는다. 절차는 루트 `AGENTS.md` 의 「작업 시작 전 필독 계약」이다. 아래 목차는 일부 절만 담으므로 `grep -nE '^#{2,6} '` 로 전체 절 목록을 본다.

## 목차

- KR 공매도·대차·신용 일별 수집 (hk 7288)
- KRX 공매도 잔고 운영자 추출 이관 (hk 7347)
- get_orderbook 암호화폐 시각·시장 추론 (hk 6371)
- KR 시장 투자자 순매수 — 전 거래일 확정 재수집·장중 잠정 (hk 8034)
- KRX 일별 공매도 횡단면 — 거래일별 공매도·업틱 규칙 분할 (hk 7302)
- KRX Open API 일별 매매 — 공식 종가·거래 없음 사실 (hk 6586)
- KR/US Category Normalization & Lazy Fill (ROB-512)
- Save+ 뉴스 그림자 비교 소스·개인 관심도 스냅샷 (hk 6694)
- Market Events Ingestion Foundation (ROB-128)
- 경제 캘린더 — tradingview_calendar (hk 7202)
- Benzinga calendar ingestion (hk 6513)
- US 공매도 잔고 수집 — Benzinga short interest (hk 7289)
- Crypto exchange notices (hk 6787)
- KIS KSD dividend calendar (hk 6583)
- Research Reports Integration (ROB-140)
- TradingView 배당수익률·암호화폐 시가총액 필드 (hk 7205)
- Invest Screener US Activation (ROB-204)
- Screener pick log (prospective bakeoff)
- screen_stocks_snapshot / screen_stocks_enrich MCP 도구 분리 (ROB-1309)
- Negative-class(기각 코호트) 기록 — decision_bucket (ROB-1283)
- 정지 종목 오염 차단 — halted_suspect (ROB-1236)
- analyze quick fast projection (ROB-1311)
- get_ohlcv end_date 컷오프 (hk 6030)
- KR 1분봉 이벤트 수집기 — Toss → research.kr_candles_1m_toss (#1086) — 은퇴 (hk 8657)
- KR foreign net-flow ranking unit + provisional source (#1029)
- KRX 애프터마켓 세션×거래소 적격 (#925)
- crypto-universe-v1 — 상폐 포함 PIT 유니버스·일봉 재구축 (ROB-1432)
- 실험 레지스트리·manifest·heartbeat (ROB-1429)
- KR 상폐·종료결과 복구 + 인과 일봉 export (ROB-1430)
- US 상장 PIT 유니버스 — 상폐 포함 (ROB-1431)
- PIT 데이터 플레인 — universe·일봉·기업행위 일별 파티션 (ROB-1443)
- KR 부스팅 베이스라인·동결 대조군 (ROB-1441)
- Upbit KRW 15분 봉 장중 신호 사전등록·과거 재생 (hk 6035)
- Upbit 녹화 호가 주문 방식 재생 — 테이커 vs 지정가 대기 (hk 6024)
- Upbit 급락 지지 사다리 네 방식 비교 — 사전등록 연구 (hk 8590)
- 세션 분봉 타임라인 — research 분봉 수집·커버리지 진단 (hk 6145)
- 미국 데이마켓 Toss 1분봉 — `TOSS_INTEGRATED` venue·달력 기반 `US_DAY` (hk 6322)
- KIS 주간거래 분봉 — `KIS_DAY` venue·달력 기반 `US_DAY` (hk 7037)
- research 분봉 HTTP ingest·대상 읽기 (hk 6343)
- 장중 급등·급락 관측 로그 (hk 6154)
- KR 급등락 관측 장외 세션 (hk 6758)
- 미국 장중 급등·급락 관측 로그 (hk 6510)
- 선물 시세 읽기·분봉 수집 — KIS 실전 선물 시세 view + research 선물 분봉 (hk 6148)
- FnGuide 컨센서스·추정치·투자지표 일별 스냅샷 (hk 6508)
- KR 관리·시장경고·정리매매·거래정지 플래그 (hk 6503)
- Upbit 원화장 장중 그림자 신호·가상 원장 기록기 (hk 6036)
- Upbit 관찰 vs 실행 가능 후보 스냅샷 (hk 7356)
- US 장전 전향 기록 — 가격·가격+이벤트·대조군 신호 (hk 7360)
- 레벨 플랜 — fillwire 대기 주문 (hk 7464)
- KR 세션 재생 — 정규장 종가·15:40 창·NXT 애프터와 호가 기준 체결 판정 (hk 7589, NXT 호가 테이프 hk 7639)
- 후보 이벤트 방향 입력 `event_direction` (hk 7859)
- KR 종목 퍼널 추적 `get_kr_symbol_funnel` (hk 8013)
- KR 프로그램 매매 수급 — Naver trendProgram 차익·비차익·전체 (hk 8035)
- KOFIA FreeSIS 일별 통계 — 증시자금·신용공여·대차거래 (hk 8200)
- KR 확정 신호 v1 — 52주 신고가·거래량 급증·상대강도 (hk 8600)
- 시점 기준 시장 맥락 read-through — 저장 우선, 없으면 한 번 수집 (hk 8849)

## 기준 원문 계약

### KR 공매도·대차·신용 일별 수집 (hk 7288)

`scripts/collect_kr_short_credit_daily.py`는 Toss OpenAPI 국내 종목의 공매도(`GET /api/v1/stocks/{symbol}/short-selling`), 대차거래(`/securities-lending`), 신용거래(`/credit-trades`, 신용융자·신용대주)를 읽어 추가형 표에 쌓는 수동 수집기다. 공식 명세는 v1.2.31(https://openapi.tossinvest.com/openapi-docs/latest/openapi.json)이며 세 endpoint 모두 `STOCK_TRADING_TREND` 그룹이다. 기본은 드라이런이고 드라이런은 `--symbols`가 필요하며 DB 세션을 열지 않는다. `--commit`만 쓴다. `--symbols`를 생략하면 `kr_symbol_universe`에서 활성 KOSPI·KOSDAQ의 `security_type = STOCK` 종목을 읽는다(SELECT 전용).

- **요청 규율**: `count`는 1..100, CLI 기본 20. `until`은 응답의 `nextUntil`을 그대로 되돌린다. 커서가 뒤로 움직이지 않으면 그 종목은 실패다. `--max-pages 1`(기본)은 최신 페이지만 읽고 과거가 더 있으면 `history_complete=false`로 보고하며 완전하다고 주장하지 않는다. `--max-pages`가 1보다 크면 백필이고, 상한에 닿고도 다음 커서가 남으면 그 종목은 `truncated`로 보고하며 아무 행도 쓰지 않는다. 종목의 어느 endpoint든 실패하면 그 종목 전체를 쓰지 않는다. 요청 간격은 0.25초(약 4 req/s)로 같은 그룹 10 TPS의 절반을 넘지 않는다.
- **표**: `kr_short_selling_daily`(키 `symbol`, `trade_date`), `kr_securities_lending_daily`(키 `symbol`, `trade_date`), `kr_credit_trades_daily`(키 `symbol`, `trade_date`, `series` ∈ `margin_loan`·`stock_loan`). 세 번째 표가 `(symbol, date, series)` 키를 갖는다. 공매도와 대차는 각각 한 계열이라 계열을 키에 두지 않았다. 마이그레이션 `20261129_hk7288_short_credit`은 추가형이다.
- **단위**: 공매도·대차·신용 수량은 주(정수), 금액은 KRW(`*_amount`), 비율은 소수 비율이다(`0.03215` = 3.215%). 모든 수치는 공급자 문자열을 `Decimal`로 그대로 저장한다. float를 거치지 않는다.
- **결측**: 공급자가 `null`로 보낸 필드는 NULL이고 `null_reasons`에 `provider_null`, 레코드에 키가 없으면 `not_provided`를 남긴다. 0으로 채우지 않는다. 공매도 비율은 분모(당일 전체 거래량·대금, 정규장 외 포함) 데이터가 없으면 `null`이고 분모가 0이면 `0`이라고 공급자 명세가 정한다. 신용거래 레코드의 `marginLoan`·`stockLoan`이 `null`이면 그 계열은 NULL 값과 `series=provider_null` 사유를 가진 행으로 남는다.
- **시각(PIT)**: `trade_date`는 공급자 `date`(매매 기준일)다. `provider_updated_at`은 공급자 `updatedAt`(시간대 포함)다. `first_received_at`은 우리가 그 endpoint 응답을 받은 시각이며 최초 삽입에서만 정해진다. 재실행은 `ON CONFLICT DO NOTHING`으로 0행을 쓰고, 트리거가 모든 역할의 UPDATE·DELETE·TRUNCATE를 거부한다. `at_app`에는 조건부 SELECT·INSERT만 준다. downgrade는 행이 있으면 거부한다.
- **읽기**: `app/services/kr_short_credit/reader.py`의 `read_latest_short_credit(session, symbol)`는 계열마다 가장 최근 저장 행의 값(정확한 십진 문자열)과 `trade_date`, 사유를 준다. 행이 없는 계열은 `None`(unknown)이다. 0으로 주지 않는다. 이 읽기를 MCP 도구나 주문·승인·정책 경로에 연결하지 않았다.
- **경계**: 수집 패키지는 Toss 클라이언트 중 세 읽기 메서드만 노출하는 `KrShortCreditReadView`(`view.py`)로만 Toss에 닿는다. 주문·계좌·원장·승인·MCP·라우터·태스크 모듈에 도달하지 않는다(정적 가드 `tests/services/test_kr_short_credit_static_guard.py`). 스케줄 등록은 없다. Dagu 사본은 `deploy/dagu/at-kr-short-credit/`(평일 19:30 KST, 미등록)이며 정적 테스트가 등록되지 않았음을 고정한다.
- **미확인**: 실제 응답에서 `null`·누락 필드의 빈도와 공급자 확정 시각은 운영자 라이브 스모크 전에는 확정하지 않는다. CI DB 왕복 테스트는 `tests/services/test_kr_short_credit_db.py`다.

### KRX 공매도 잔고 운영자 추출 이관 (hk 7347)

`scripts/import_krx_short_balance.py <file.csv.gz> [--commit]`는 KRX MDCSTAT30501(공매도 잔고) 운영자 추출본을 `public.kr_krx_short_balance_daily`에 옮긴다. 추출본은 레포 밖에 있으며 레포는 데이터를 커밋하지 않는다. 기본은 드라이런이고 DB 세션을 열지 않는다. `--commit`만 쓴다. 종료 코드는 0 전 행 유효, 1 거부 행 존재 또는 쓰기 실패, 2 사용법·형식 오류다.

- **키·값**: 키는 `(trade_date, market, symbol)`다. 시장은 `KOSPI`·`KOSDAQ`(추출본 `mkt` 1·2)다. 잔고 수량·상장주식수·잔고 금액(KRW)·시가총액(KRW)은 정확한 decimal이다. `balance_ratio_pct`는 **퍼센트**다(0.06 = 0.06%). 추출본의 이름 열은 읽지 않으며 저장하지 않는다.
- **거부**: 날짜·시장·종목(`[0-9A-Z]{6}`이 아님)·수량·비율이 형식에 맞지 않는 행, 열 수가 다른 행, 같은 거래일·시장·종목의 중복(첫 행 유지), `available_at`을 계산할 수 없는 행(XKRX 달력이 두 후속 세션을 확인하지 못함)은 사유별로 세고 저장하지 않는다. 거래일 오름차순이 아닌 파일과 헤더 불일치는 형식 오류로 전체를 중단한다.
- **시각(PIT)**: `available_at`은 거래일 T 다음 두 번째 XKRX 세션의 09:00 KST다. 이 규칙은 `available_at_basis='inferred_t_plus_2_sessions'`로 표시한 **잠정 규칙**이다. KRX가 실제 공표 시각을 측정하기 전까지 관측된 사실로 읽지 않는다. `backfilled`는 항상 true다. `first_received_at`은 가져온 실행 시각이며 최초 insert에서만 정해지고 재실행은 바꾸지 않는다. `source_sha256`은 추출 파일 바이트의 sha256이다.
- **읽기**: 소비자는 `app/services/krx_short_balance/reader.py::read_visible_balance(session, symbol, decision_time)`만 쓴다. `available_at <= decision_time` 조건은 SQL 문장 안에 있고, `decision_time`은 시간대가 있어야 한다. 보이는 행이 없으면 `None`이며 0으로 채우지 않는다. 결과는 보이는 행 중 가장 최근 거래일 하나다.
- **쓰기 규율**: 유일한 writer는 `app/services/krx_short_balance/store.py`(`ON CONFLICT DO NOTHING`)다. 테이블은 UPDATE·DELETE·TRUNCATE를 모든 역할에서 거부한다. `at_app`에는 조건부 SELECT·INSERT만 준다(하드룰 18). downgrade는 행이 있으면 거부한다.
- **경계**: 가져오기 패키지와 CLI는 브로커·주문·승인·MCP·라우터·태스크 모듈을 import하지 않는다(`tests/services/test_krx_short_balance_static_guard.py`). 스케줄 등록은 없고, 전략·점수 입력으로 연결하지 않았다. 운영 추출 실행은 머지 뒤 설계 세션이 pi에서 한다.

- **보관 252세션 (hk 8657, 운영자 결정 `decision/2026-12-10/at-retire-three-datasets`)**: 표는 서로 다른 `trade_date` 최신 252개만 보관한다. 마이그레이션 `20261210_hk8657_short_bal_trim`이 252번째 최신 거래일보다 오래된 거래일의 행을 자동커밋 배치(거래일 20개씩)로 지우고, 이후는 수동 CLI `scripts/prune_krx_short_balance.py`(기본 드라이런 = SELECT만 하고 보존 기준일·지울 거래일·행 수를 센다, `--commit`이 지운다, 표 소유자 DSN을 `--database-url-env`로 받는다)가 그 기준을 유지한다. 지울 때만 배치마다 `DO` 블록 하나가 행 단위 insert-only 트리거 `trg_kr_krx_short_balance_daily_insert_only`를 끄고 그 거래일을 지운 뒤 다시 켠다(한 문장이라 실패하면 트리거 상태도 함께 롤백된다). TRUNCATE 트리거는 건드리지 않는다. 트리거·열이 기대한 모양이 아니면 거부한다. downgrade는 경고만 남기는 no-op이다(지운 행은 복구하지 않는다. 실DB 체인 테스트가 빈 DB에서 전 리비전을 내려가므로 거부하지 않는다). Dagu 사본 `deploy/dagu/at-krx-short-balance-retention/`은 미등록이다. 🔴 252세션보다 오래된 추출본을 가져오기(`import_krx_short_balance.py --commit`)로 다시 넣으면 그 행이 다시 생기므로 CLI를 한 번 더 돌린다.

### KR 시장-wide 일일 맥락 — breadth·투자자별 순매수·예수금/신용잔고 (hk 6786)

`scripts/collect_kr_market_daily.py [--date YYYY-MM-DD] [--dry-run|--commit]`는 기본 드라이런인 수동 수집기다. Naver 공개 JSON만 읽으며 요청은 전체 작업에서 초당 1회 이하, 호스트는 `m.stock.naver.com`과 `stock.naver.com`으로 제한하고 redirect를 따르지 않는다. 응답 `Content-Type`은 `application/json`이어야 한다. HTTP/shape/decimal 오류는 breadth·투자자·예수금/신용별 타입 오류로 남고 수집 CLI는 실패 종료(1)한다. 404를 정상 빈 데이터로 취급하지 않는다.

- Breadth는 `/api/stocks/marketValue/{KOSPI|KOSDAQ}`를 `pageSize=100`으로 끝까지 페이지 처리한다. 종목별 `compareToPreviousClosePrice` 부호로 상승·하락·보합을 세고 `fetched_count == total_count`일 때만 완전하다. 부분 응답도 정상 응답이면 불완전 상태로 보존한다. breadth는 실행 시점의 KST 오늘에만 저장한다. `session_segment_of("kr", "KRX", observed_at)`가 `KRX_REGULAR`이면 `intraday`, 그 외에는 `after_close`로 표시한다. 키는 시장·거래일·세션이며 두 세션 자료를 함께 보존한다.
- 투자자 자료는 `/api/domestic/market/trend/daily`의 `diffValue`, `buyPrice`, `sellPrice`, `buyQuant`, `sellQuant`를 소수점 손실 없이 저장한다. 단위는 KRW와 주다. 시장·거래일·원시 `investorGubun`이 키다. 알려진 코드만 이름에 연결하고 미등록 코드는 원시 코드와 `null` 이름으로 저장한다.
- 예수금/신용 자료는 `/api/domestic/market/trendDeposit`의 사업일자별 `customerDeposit`, `creditLoan`, `creditLoanDiff`, 제공 시 `beneficiaryCertificate`를 저장한다. 금액 단위는 페이지가 표시하는 억원이며 DB에도 `amount_unit="억원"`을 명시한다. 시장 공통 사업일자가 키다.
- 세 테이블은 추가형 마이그레이션으로 만들고 `Numeric`에 십진 값을 저장한다. `(market, trade_date, observed_at)`, `(market, trade_date, investor_code)`, `bizdate` 키를 insert-only로 유지한다. breadth의 `session_label`은 관측 시각과 함께 보존한다. `first_received_at`은 최초 관측이며 재수집이 덮어쓰지 않는다. 다운그레이드는 어느 테이블이든 행이 남아 있으면 거부한다. `at_app`이 있을 때 `SELECT, INSERT`만 조건부 부여한다.
- `read_market_daily_context(session, today)`는 최신 breadth, 지정한 날짜의 KOSPI/KOSDAQ 투자자 그룹, 독립 business date가 붙은 최신 예수금/신용 자료를 제공한다. 투자자 그룹은 확정 우선이고 각 행·시장에 `basis`를 싣는다(hk 8034, 아래). 소스가 없으면 값은 `null`이고 각 블록에 닫힌 `reason`을 넣는다. 이 저장소는 기존 closing summary나 intraday alert에 배선하지 않는다.
- `deploy/dagu/at-kr-market-daily/at-kr-market-daily.yaml`은 평일 15:40·18:30 KST 수집을 적은 정적 복사본일 뿐 등록하지 않는다(확정 재수집·장중 복사본은 아래 hk 8034). 주문·계좌 경로, KRX/KOFIA 대체 원천은 범위 밖이다.

### KR 시장 투자자 순매수 — 전 거래일 확정 재수집·장중 잠정 (hk 8034)

hk 6786은 투자자 행을 `(market, trade_date, investor_code)` 첫 관측으로 남기므로 18:30 잠정값이 영구히 남는다. 실측(2026-12-01 → 12-02, finance-ref-analysis@de61e9f)에서 Naver `trend/daily`의 T-1 행은 08:00 전에는 없고(`daily=None`), 이후 약 09:42까지 수정되며(KRX KOSPI 12개 그룹 중 6개 코드: 1000·5000·7100·8000·9000·9001) 18:30의 장중 마지막 행은 daily와 같다(잠정). 그래서 값을 덮지 않고 **개정 행을 추가**한다.

- **확정 재수집**: `python -m scripts.collect_kr_market_daily --mode confirm [--date YYYY-MM-DD] [--dry-run|--commit]`. `--date`가 없으면 오늘 직전 XKRX 세션 T를 재수집하며 오늘이 세션이 아니면 아무것도 읽지 않는 성공(`not_a_session`)이다. 명시한 `--date`는 이 검사를 건너뛴다. KRX KOSPI/KOSDAQ `trend/daily`만 읽는다(NXT daily는 저장하지 않는다 — 기존 표에 venue 키가 없다).
- **basis**: `tentative|confirmed`. 응답 수신 시각이 **T 다음 XKRX 세션 10:00 KST 이상**일 때만 `confirmed`이고(`revisions.basis_for`), 달력이 그 세션을 답하지 못하거나 그 전이면 `tentative`다. 최초 관측(`kr_market_investor_net`)은 항상 tentative로 읽힌다(개정 번호 0). 확정값은 tentative 관측으로 대체되지 않는다.
- **개정 표** `kr_market_investor_net_revisions`(키 `(market, trade_date, investor_code, revision_seq)`, `revision_seq >= 1`, 마이그레이션 `20261202_hk8034_flow_confirm`, 추가형): 값 열은 기존 표와 같고 `basis`, `first_received_at`(그 값을 처음 받은 시각)이 더해진다. 그룹마다 직전 저장값(마지막 개정, 없으면 최초 관측)과 순매수·매수/매도 금액·수량 중 하나라도 다르면 추가한다. 또 `basis=confirmed`인데 그 그룹에 확정 행이 아직 없으면 값이 같아도 추가한다(확정이라는 사실의 기록). 확정 뒤의 같은 값 재실행은 0행이다. `(market, trade_date)`별 `pg_advisory_xact_lock` 아래에서 읽고 쓰므로 `revision_seq`에 공백이 없다. 읽은 응답에 없는 그룹은 지우지 않는다.
- **종료 코드**: `--mode confirm`은 두 시장의 daily 행이 모두 있고 `confirmed=true`일 때만 0이다. 행이 없거나(`daily_row_absent`, 빈 목록을 "변화 없음"으로 읽지 않는다) 10:00 전이어서 `tentative`면 1이다(그때 얻은 tentative 개정은 이미 커밋된다).
- **장중 잠정** `python -m scripts.collect_kr_market_daily --mode intraday [--dry-run|--commit]`: `GET https://stock.naver.com/api/domestic/market/trend/time?tradeType=KRX|NXT&marketType=KOSPI|KOSDAQ&startIdx=0&pageSize=100`(공개, 무인증, 요청 간 1초 이상, 호스트·redirect 규칙은 6786과 같다)로 4개 계열의 당일 누적 12그룹 스냅샷 목록을 읽는다. `pageSize`는 100 이하이고 `bizdate`/`date` 파라미터는 무시된다(항상 당일). `startIdx`로 더 과거를 읽지 않는다(불규칙) — 2분 주기 폴링이 100개 스냅샷(60~120초 간격이므로 100분 이상)을 덮는다. 최상위 형태는 기록된 캡처의 스냅샷 객체 목록이며(`[unverified]` 실제 응답의 최상위 형태) `content` 목록을 가진 객체도 받는다. 순서에 의존하지 않고 같은 시각이 다른 값으로 반복되면 응답 전체가 오류다.
- **장중 표** `kr_market_investor_intraday`(키 `(venue, market, provider_at, investor_code)`, venue `KRX|NXT`, 삽입 전용): `provider_at`은 스냅샷 `bizdate`+`time`(HHMMSS, KST)이고 원문은 `provider_time_raw`, `trade_date`는 `bizdate`다. `first_received_at`은 그 시각을 처음 받은 실행의 수신 시각이다(재수신은 `ON CONFLICT DO NOTHING`). 값은 그 시각까지의 **누적**이며 확정값이 아니다. 시계열 저장은 늦게 시작한 실행이 이미 지나간 스냅샷을 나중에 받을 수 있으므로 `first_received_at − provider_at`이 폴링 주기보다 크면 실시간 관측이 아니다. 한 번의 INSERT는 1,000행 단위로 나눈다(asyncpg 바인드 상한). 한 계열의 실패는 `errors`에 기록하고 다른 계열은 계속 저장한다(종료 코드 1). 오늘이 XKRX 세션이 아니면 읽지 않는다.
- **읽기** `read_market_daily_context(session, today)`: `investor_groups`는 그룹마다 **최신 확정값, 없으면 최신값**을 고르고 행마다 `basis`·`revision_seq`·`first_received_at`을, 블록에 시장별 `basis`(`confirmed`는 그 시장의 모든 그룹이 확정일 때만, 그 밖은 `tentative`, 값 없음은 `null`)를 싣는다. 새 키 `investor_intraday`는 계열별 최신 스냅샷(`basis="provisional"`, `provider_at`, `first_received_at`, 12그룹)이며 `investor_groups`를 채우는 데 쓰지 않는다. 없으면 `null`과 닫힌 `reason`(`intraday_missing`·`intraday_series_missing`)이다. 기존 키와 값은 그대로다.
- **복사본**: `deploy/dagu/at-kr-market-daily/at-kr-market-daily-confirm.yaml`(평일 10:05 KST, `--mode confirm --commit`)과 `at-kr-market-daily-intraday.yaml`(평일 08:00–19:58 KST 2분 간격 + 20:00, `--mode intraday --commit`, 타임아웃 100초)는 등록하지 않는 정적 복사본이다. 스케줄 등록은 설계 세션이 한다.
- **경계**: 두 표는 UPDATE·DELETE·TRUNCATE를 모든 역할에 거부하고(6786의 `kr_market_daily_reject_mutation` 재사용) `at_app`이 있을 때만 조건부 `SELECT, INSERT`를 받으며, 행이 있으면 downgrade를 거부한다. 공개 무인증 Naver 읽기뿐이다 — 로그인·브로커·주문·시크릿·스케줄러 등록은 없다. 투자자 그룹 점수화나 매수 판단 입력으로 연결하지 않았다.
- **테스트**: `tests/services/test_kr_market_daily_flow_confirm.py`(기록된 캡처 픽스처 `tests/fixtures/kr_market_daily/`: basis 경계·개정 계획·저장 쿼리·수집기·읽기), `tests/scripts/test_collect_kr_market_daily.py`, `tests/scripts/test_dagu_kr_market_daily.py`, `tests/test_hk8034_flow_confirm_migration.py`. DB 왕복은 CI다.

### KRX 일별 공매도 횡단면 — 거래일별 공매도·업틱 규칙 분할 (hk 7302)

`scripts/collect_krx_short_daily.py [--date YYYY-MM-DD | --from-date D --to-date D] [--market kospi|kosdaq] [--min-interval-seconds S] [--dry-run|--commit]`는 KRX 데이터 포털의 공매도 화면(MDCSTAT301)이 쓰는 요청 형식을 그대로 보내 거래일별 종목 횡단면을 `public.krx_short_daily`에 저장하는 수동 수집기다. 기본은 드라이런이며 DB 세션을 열지 않는다. 🔴 로그인하지 않는다. 화면 요청에 필요한 세션은 화면 주소를 먼저 GET해서 얻고, 로그인·OTP·안티봇 우회·도전 응답 해결을 구현하지 않는다. 그런 단계가 요구되면 중단하고 보고한다. 주문·계좌·원장·승인 경로를 import하지 않는다(정적 테스트 `tests/services/krx_short_daily/test_static_guard.py`가 전이 import 폐쇄로 고정하고, 기존 로그인 스크레이퍼 `app.services.krx`에도 닿지 않는다).

- **출처와 요청**: 호스트는 `data.krx.co.kr` 하나이고 허용 URL은 정확히 두 개다 — 화면 주소(`/comm/srt/srtLoader/index.cmd?screenId=MDCSTAT301`, GET)와 데이터 주소(`/comm/bldAttendant/getJsonData.cmd`, POST). 소켓 열기 전에 검사하며 리다이렉트는 따르지 않는다(3xx는 실패). `bld`는 `dbms/MDC_OUT/STAT/srt/MDCSTAT30101_OUT`, 거래일 `trdDd`는 YYYYMMDD. `mktId`는 KOSPI `STK`, KOSDAQ `KSQ`다. 🔴 **KOSDAQ의 `KSQ`는 아직 캡처 응답으로 확인되지 않았다** — 등록 전 첫 드라이런에서 KOSDAQ 행이 나오는지 확인해야 한다. 한 종목 코드가 두 시장 응답에 모두 나타나면(화면이 시장 ID를 무시하고 같은 목록을 돌려준 경우) 세션 전체가 `cross_market_duplicate`로 실패하고 아무것도 쓰지 않는다. 실행당 화면 주소 GET은 한 번이고 세션 쿠키를 같은 실행의 모든 요청이 쓴다. 모든 HTTP 요청(화면 GET과 데이터 POST) 앞에서 최소 간격(기본 2초, 하한 1초)을 기다린다. 주말 날짜는 요청하지 않는다. `--commit`은 두 시장을 모두 요청할 때만 허용하며(`--market`과 함께 쓰면 거부), 반쪽 횡단면을 쓰지 않게 한다.
- **응답 형태**: `OutBlock_1`(행 배열)과 `CURRENT_DATETIME`(예: `2026.11.26 PM 11:08:16`). 행에는 거래일 필드가 없다. 거래일은 요청한 `trdDd`이고, 응답 날짜와 대조하지 않는다. `CURRENT_DATETIME`은 제공자가 응답을 만든 시각이며 거래 시각이 아니다. 12시간제(AM/PM)를 KST로 읽어 `provider_observed_at`에 두고 원문은 `provider_time_raw`에 남긴다. 형식이 다르면 시각은 NULL이고 `field_reasons.provider_observed_at`에 사유가 남는다(추측하지 않는다).
- **컬럼과 숫자**: 종목 코드 `ISU_CD`는 KRX 6자리 단축코드(`[0-9A-Z]{6}`, DB CHECK와 같음)여야 하며 아니면 행을 거부한다. 공매도 거래량·대금(`CVSRTSELL_*`), 업틱규칙 적용분(`UPTICKRULE_APPL_*`)과 제외분(`UPTICKRULE_EXCPT_*`), 전체 거래량·대금(`ACC_*`), 비율(`TRDVOL_WT`·`TRDVAL_WT`, 퍼센트)을 정확한 `Decimal`로 저장한다. 쉼표는 제거한다. 빈 값·`-`는 NULL이고 `field_reasons`에 `empty`, 없는 키는 `missing`, 해석 불가는 `unparsable`, 음수는 `negative`로 남는다. **보고된 0은 0이다**(공매도가 없었던 날은 사실이다). 적용분과 제외분의 합이 공매도 전체와 다르면 값은 그대로 두고 `field_reasons`에 `_uptick_split_vol`/`_uptick_split_val: sum_mismatch`를 남긴다(행을 버리지 않는다).
- **빈 응답**: `OutBlock_1`이 빈 배열이면 휴장일이거나 아직 공개되지 않은 날이다. 거래 없음으로 읽지 않으며 그 시장이 빈 세션은 전체를 쓰지 않는다(종료 코드 4, 단일 날짜 실행일 때). 행이 있었는데 전부 거부되면 실패다.
- **쓰기 규율**: 세션 하나는 두 시장을 모두 가져오고 파싱한 뒤, 두 시장 사이에 같은 종목이 없음을 확인한 뒤에만 쓴다. 한 시장이라도 실패하면 그 세션은 아무것도 쓰지 않는다(반쪽 횡단면이 완전한 날처럼 읽히지 않게). 유일한 writer는 `app/services/krx_short_daily/store.py`이고 `ON CONFLICT (symbol, session_date) DO NOTHING`만 쓴다. 재실행은 기존 행과 `first_received_at`을 바꾸지 않는다. 테이블은 UPDATE·DELETE·TRUNCATE를 모든 역할에서 트리거로 거부하며(하드룰 18: `at_app`에 조건부 `SELECT, INSERT`만), downgrade는 행이 하나라도 있으면 거부한다.
- **PIT 시계**: 거래일 = 요청 `trdDd`(응답에 없음). `first_received_at` = 우리 수신 시각(세션 응답을 받은 뒤, 쓰기 직전). `provider_observed_at` = 제공자 응답 시각(12시간제 KST, 거래 시각 아님). 이미 저장된 행은 소급해 다시 쓰지 않는다.
- **방지선**: 수집기는 주문·승인·스케줄러를 연결하지 않으며 신호·점수 입력이 아니다. 판단은 AT 데이터만으로 한다(TradingView·외부 사이트 결과는 판정이 아니다). 매 실행 요청 사이 최소 간격을 지킨다.
- **잔고 시계열은 별도 소스**: 샘플의 `bal_*` 열(`krx_short_balance_head.csv`의 `date,mkt,code,name,bal_qty,list_shrs,bal_amt,mktcap,bal_rto`)은 로그인이 필요한 별도 시계열이다. 이 PR은 구현하지 않으며 잔고 소스를 수집기·테이블에 섞지 않는다.
- **DAG 사본**: `deploy/dagu/at-krx-short-daily/`(화–토 08:30 KST, 최근 7일 창을 다시 읽음)는 등록되지 않는다. 늦게 공개되거나 실패했던 날은 다음 실행이 채운다. 이미 저장된 날짜는 0행이다. 등록은 KOSDAQ 확인 뒤 운영자가 한다.
- **테스트**: `tests/services/krx_short_daily/`(합성 픽스처 `tests/fixtures/krx_short_daily/`, 실제 응답 샘플은 커밋하지 않는다), `tests/scripts/test_collect_krx_short_daily_cli.py`, DB 왕복은 `test_store_db.py`(CI).

### KRX Open API 일별 매매 — 공식 종가·거래 없음 사실 (hk 6586)

`scripts/collect_krx_official_daily.py (--date YYYY-MM-DD | --recent-sessions N) [--market kospi|kosdaq] [--dry-run|--commit]`는 KRX Open API의 KOSPI(`sto/stk_bydd_trd`)와 KOSDAQ(`sto/ksq_bydd_trd`) 일별 매매 자료를 읽어 `public.krx_official_daily`에 저장하는 수동 수집기다. 기본은 드라이런이며 드라이런은 DB 세션을 열지 않는다. 🔴 브로커에 대해 읽기 전용이다. 주문·계좌·원장·승인 경로를 import하지 않는다(정적 테스트 `tests/services/test_krx_official_daily_static_guard.py`가 전이 import 폐쇄로 고정한다). hk 8568부터 `--commit`은 공식 행을 저장한 뒤 `DailyCandlesRepository`로 그 세션의 `kr_candles_1d` KRX 봉 시·고·저·종을 대조하고 개정 로그를 남긴다. KR 일봉 동기화도 끝에서 이 테이블을 읽어 같은 대조를 한다(규칙은 데이터 모델 계약 「일봉 최초 수신과 값 개정」). 기존 `app/services/krx.py`(data.krx.co.kr 회원 로그인 스크레이퍼)는 바꾸지 않는다.

- **출처와 시각**: 호스트는 `data-dbg.krx.co.kr` 하나뿐이고 https만 허용하며 리다이렉트는 따르지 않는다. 허용 여부는 소켓을 열기 전에 검사한다. 인증 키는 `AUTH_KEY` 헤더로만 보내고 `KRX_OPENAPI_AUTH_KEY` 환경 변수에서 읽는다. 키 값은 로그·출력·오류 문자열에 나가지 않는다. `session_date`는 응답 `BAS_DD`와 같아야 한다. `first_received_at`은 응답을 받은 뒤의 우리 시계다. 재실행은 기존 행을 바꾸지 않는다.
- **응답 해석**: 성공 본문 `{"OutBlock_1": [...]}`와 필드명(`ISU_CD`, `TDD_CLSPRC`, `ACC_TRDVOL` 등)은 2026-11-27 운영자가 승인된 키로 받은 실제 응답에서 확인했다(픽스처 `tests/fixtures/krx_official_daily/*_captured_20261125.json`은 실제 행을 줄인 것이다; 출처 `handoffkeep reference/2026-11-27/krx-openapi-real-fixture`). `ISU_CD`는 KRX 6자리 단축코드다: 숫자와 대문자 ASCII 영문자로만 이뤄진다(예: 005930, 060310, 0256C0 — 2026-11-27 첫 실행에서 KOSPI 27·KOSDAQ 69건이 영문 포함 코드로 확인됐다). 소문자나 6자가 아닌 값은 `symbol_not_short_code`로 거부하고 추측하지 않는다. ASCII 문자 집합은 `kr_symbol_universe`의 KR 종목 코드 규칙(6자, 영숫자)과 같다. 다만 그쪽은 입력을 대문자로 바꾼 뒤 보고, 이쪽은 소문자를 그대로 거부한다. DB CHECK도 `^[0-9A-Z]{6}$`다(마이그레이션 `20261127_hk6959_krx_alnum`이 `20261127_hk6586`의 6자리 CHECK를 교체했다). `session_date`는 응답 `BAS_DD`와 같아야 한다.
- **아직 공개되지 않은 날**: HTTP 200에 `OutBlock_1`이 빈 배열이면 `not_published_yet`이다(예: 2026-11-27 06:40 KST에 basDd 20261126을 요청했을 때). 거래 없음이 아니다. 시장 하나라도 빈 목록이면 그 거래일은 저장하지 않는다. 단일 날짜 실행의 종료 코드는 4다.
- **0거래일 행은 정상 데이터다**: 2026-11-25에 KOSPI 935행 중 26행, KOSDAQ 1837행 중 87행이 `ACC_TRDVOL = 0`이었다. 그 행의 `TDD_OPNPRC`·`TDD_HGPRC`·`TDD_LWPRC`는 거래소가 보고한 0이고 `TDD_CLSPRC`는 전일 종가다. 0 거래량은 증거일 뿐 거래정지가 아니다.
- **숫자와 NULL**: 쉼표를 제거한 정확한 `Decimal` 문자열만 쓴다. 필드가 없으면 `missing`, 빈 값·`-`이면 `empty`, 해석 불가이면 `unparsable`, 음수이면 `negative`로 NULL을 두고 `field_reasons`에 사유를 남긴다. 0으로 채우지 않는다. 행 수준 거부(`bas_dd_missing`·`bas_dd_mismatch`·`symbol_not_short_code`·`duplicate_symbol`)는 건수만 보고하고 저장하지 않는다. 시장의 행이 있었는데 하나도 통과하지 못하면(`all_rows_rejected`) 그 거래일은 저장하지 않고 종료 코드 1로 실패한다(hk 6925). 이 실행의 시장별 라벨은 all-rejected 시장이 `failed`, 빈 `OutBlock_1` 시장이 `not_published_yet`, 나머지가 `ok`다(hk 7059). 빈 `OutBlock_1`만 `not_published_yet`으로 판정한다.
- **거래 없음 사실 (증거이지 거래정지 확인이 아니다)**: `full_day_zero_volume`은 `ACC_TRDVOL == 0`일 때 참이고, 거래량이 NULL이면 NULL이다. `read_zero_volume_fact(session, symbol=, session_date=)`는 상태(`full_day_zero_volume`·`traded`·`unknown`), 기준 날짜, 출처, 최초 수신 시각을 돌려주며 `is_halt_confirmation`은 항상 false다. 행이 없으면 `unknown`이다. `halted_suspect`(ROB-1236)의 판정과 스크리너는 이 테이블을 읽지 않는다. 일봉 동기화는 hk 8568의 가격 대조에만 읽는다.
- **쓰기 규율**: 유일한 writer는 `app/services/krx_official_daily/store.py`이고 `ON CONFLICT (symbol, session_date) DO NOTHING`만 쓴다. 테이블은 UPDATE·DELETE·TRUNCATE를 모든 역할에서 거부하는 트리거가 있다(하드룰 18: `at_app`에는 조건부 `SELECT, INSERT`). downgrade는 행이 하나라도 있으면 거부한다.
- **목록 완전성 증거 (hk 8270)**: `public.krx_official_daily_market_completions`는 세션 날짜·시장별로 수집기가 받은 행 수와 거부 행 수를 append-only로 기록한다. 수집기는 KST 세션 다음 날 이후 응답의 행과 증거를 같은 트랜잭션에 쓴다. 행이 일부 거부된 시장도 증거를 남기되 `rejected_count > 0`이면 해당 시장 목록은 불완전하다. swing readiness는 같은 세션 날짜에 KOSPI와 KOSDAQ 각각 `row_count > 0` 및 `rejected_count = 0`인 증거가 있을 때만 공식 행 부재를 no-bar로 인정한다. `--market` 단독 실행은 그 시장 증거만 남기므로 양 시장 증거가 없으면 readiness가 거부한다. 증거 표는 UPDATE·DELETE·TRUNCATE를 모든 역할에서 거부하며 `at_app`에는 조건부 `SELECT, INSERT`만 준다. downgrade는 증거 행이 있으면 거부한다(마이그레이션 `20261203_hk8270_krx_completeness`). 과거 공식 종목 행을 증거로 소급 승격하지 않는다.
- **최근 거래일 수집 (hk 11081)**: `--date`와 `--recent-sessions` 중 하나만 지정한다. `--recent-sessions N`은 한국 시간 오늘을 제외한 직전 XKRX 거래일 N개(1–10)를 오래된 날부터 처리한다. 달력에서 거래일을 하나도 찾지 못하면 요청 없이 `no_sessions`로 종료한다. 드라이런은 DB 조회 없이 모든 날짜를 요청한다. JSON 한 건에 대상 날짜와 날짜별 수신 여부(드라이런은 `null`), 작업, 상태, 오류 코드, 시장별 건수와 삽입 건수를 담는다.
- **재시도**: `--commit`은 요청한 시장마다 `row_count > 0`인 증거가 있으면 해당 거래일을 수신한 것으로 본다. 여기서는 `rejected_count`를 따지지 않는다. 마지막 거래일은 항상 요청한다. 이전 거래일은 미수신이면 수집하고 수신했으면 일봉 대조만 다시 한다. 공식 행과 증거를 거래일별로 함께 커밋한 뒤 일봉을 대조한다. 대조가 실패해도 공식 행은 남는다. 일봉 지표는 수정한 봉이 있고 갱신 설정이 켜져 있을 때만 갱신한다. 한 거래일이라도 저장하면 마지막 처리 뒤 업종 강도를 한 번 갱신한다.
- **종료 코드**: 성공은 0이다. 키가 없거나 거부되면 2, 서비스가 미승인이면 3으로 즉시 추가 요청을 멈춘다. 그 외 실패(조회·해석·저장·대조·갱신 실패, 거래일 없음, 이전 거래일의 빈 목록)는 1이며 다음 거래일도 처리한다. 단일 날짜 또는 최근 거래일 중 마지막 날만 미공표이고 다른 실패가 없으면 4다. 시장 하나라도 조회에 실패하거나 빈 목록을 반환하면 그 날짜의 공식 행과 증거를 쓰지 않는다.
- **DAG 사본**: `deploy/dagu/at-krx-official-daily/`는 화–토 08:30 및 10:30 KST에 `--recent-sessions 5 --commit`으로 수집한다. 제한 시간은 900초다. 저장소가 등록하지 않는다. 08:30 실행에서 미공표(exit 4)이면 10:30 실행이 재시도하고, 마지막 시도에도 미공표이면 실패를 반환한다. 등록은 승인된 설계 세션이 하고, 키는 운영자가 pi의 env 파일에 둔다. 저장소가 키를 만들거나 기록하지 않는다.
- **테스트**: 수집·완전성 증거 단위 검사는 `tests/services/test_krx_official_daily.py`; readiness 결손 판정은 `tests/services/kr_swing/test_kr_swing_pipeline.py`다. migration replay 및 DB 왕복 검증은 CI에서 실행한다.
- **범위 밖**: 지수(`idx/*`)를 포함한 다른 KRX 서비스(ETF·파생·기본 정보 등 — 지수는 운영자가 승인했지만 이 PR 범위 밖), 지정한 거래일 범위 밖의 과거 공식 행 백필, 스케줄러 등록, `halted_suspect`·스크리너 변경.

**Fillwire 시장데이터 writer column grants (hk 9631)**: 마이그레이션 `20261221_hk9631_writer_grants`는 `public.kr_symbol_trading_flags`, `public.krx_official_daily`, `public.krx_official_daily_market_completions`, `public.kr_symbol_universe`, `public.us_symbol_universe`, `public.upbit_symbol_universe` 여섯 표에만 AT Python writer가 사용하는 열 단위 SELECT·INSERT·UPDATE를 조건부로 부여한다. fillwire는 cutover 뒤 이 여섯 표를 `at_marketdata_writer`로 쓴다. 두 KRX 공식 표는 insert-only 트리거가 그대로이므로 UPDATE를 부여하지 않고, 어떤 표에도 DELETE·TRUNCATE를 부여하지 않으며 기존 가드 트리거는 바꾸지 않는다. 후속 마이그레이션 `20261221_hk9645_writer_grants`는 `public.market_event_values`, `public.market_event_ingestion_partitions`, `public.market_event_sources`, `public.research_reports`, `public.research_report_ingestion_runs`, `public.kr_market_breadth`, `public.kr_market_investor_net`, `public.kr_market_investor_net_revisions`, `public.kr_market_investor_intraday`, `public.kr_market_deposit_credit`, `public.investor_flow_snapshots`에 writer 작업에 필요한 열 권한과 시퀀스 USAGE를 조건부로 부여한다. 후속 마이그레이션 `20261222_hk9652_breadth_lookup`는 `public.kr_market_breadth`의 `(market, trade_date, observed_at, source)` 네 열에만 `at_marketdata_writer`의 SELECT를 조건부로 부여해 재시작 중 fillwire가 기존 슬롯을 조회하게 하며 다른 권한은 바꾸지 않는다. 후속 마이그레이션 `20261221_hk9648_event_updates`는 `public.market_events`의 DART·Finnhub 갱신에 필요한 열 권한을 조건부로 추가하고 기존 트리거에서 원천 변경과 원천별 허용 열 밖의 변경을 거부한다. 후속 마이그레이션 `20261222_hk9663_ksd_updates`는 같은 가드에서 `kis_ksd`의 Fillwire PR #166 지정 열 갱신을 허용하고, 기존 writer 권한에 빠진 `public.market_events.currency`의 UPDATE와 `public.market_event_values`의 DELETE를 조건부로 부여한다. 값 삭제는 `trg_market_event_values_writer_ksd_delete_guard`가 상위 이벤트의 `source = 'kis_ksd'`를 확인한 경우에만 writer에 허용하며, 기존 수집기를 종료하기 전에 배포 역할로 Fillwire 시작 검사와 KSD 쓰기 스모크를 통과해야 한다. 후속 마이그레이션 `20261222_hk9670_benzinga`는 같은 가드에서 `benzinga`의 Fillwire PR #168 지정 UPDATE 열만 허용하고 빠져 있던 `public.market_events`의 `symbols`·`fiscal_year`·`fiscal_quarter` UPDATE를 `at_marketdata_writer`에 조건부로 부여하며(INSERT·SELECT와 값·리비전·파티션 권한은 앞선 마이그레이션이 이미 부여), 값 삭제 가드는 `kis_ksd`에 더해 `benzinga` 이벤트 값의 삭제를 허용한다.

### KR/US Category Normalization & Lazy Fill (ROB-512)

KR Naver 업종과 US Yahoo Finance Industry/Sector를 `symbol_sectors` 테이블로 통합 관리합니다.

- **마스터 모델**: `app/models/symbol_sectors.SymbolSector` (`source_key`가 식별자)
- **Lazy Fill**: 스크리너 조회 시(enrichment) 섹터가 없는 종목은 실시간 fetch 후 DB에 저장합니다.
- **서비스**: `app/services/symbol_sectors_service.py` (쓰기 전용), `app/services/us_sector_korean_map.py` (US 한글 매핑)
- **KR 전체 채우기 (hk 7846)**: `scripts/sync_kr_symbol_sectors.py`는 Naver 모바일 `GET /api/stocks/industry`와 산업별 구성원 API를 읽는 기본 드라이런 CLI다. HTTPS 호스트는 `m.stock.naver.com`만 허용하고 redirect를 따르지 않으며 JSON 응답만 받고 요청 간격은 최소 0.5초다. 산업 목록은 제공자가 선언한 `totalCount`에 도달할 때까지 읽고(끝난 뒤의 목록 페이지는 HTTP 404), 산업별 구성원은 빈 페이지까지 읽어 선언 건수와 대조한다. 요청·형식·페이지 누락·중복 종목이 있으면 전체 실행을 실패시키며 부분 맵은 쓰지 않는다. `--commit`은 완전한 맵을 받은 뒤 `kr_symbol_universe`의 활성 KOSPI/KOSDAQ `STOCK`과 대조하고, 쓰기는 `symbol_sectors_service`만 경유한다. `source="naver_upjong"`, `source_key=str(industry.no)`, `name_kr=industry.name`으로 lazy-fill 행을 재사용하며 업종 개명은 이름 열에 반영한다. 맵에 없는 기존 할당은 지우지 않는다. dry-run은 DB 세션을 열지 않으므로 산업·구성원 수만 계산 가능하며, 활성 우주 coverage와 변경 수는 commit 시 계산한다. `deploy/dagu/at-kr-symbol-sectors/`는 평일 07:20 KST 실행용 미등록 복사본이다.
- **적용 로더**: `investor_flow`, `consecutive_gainers`, `double_buy`, `fundamentals` 등 주요 스크리너 로더에 JOIN 배선 완료.
- **표시 규칙**: `SymbolSector.name_kr` ?? `SymbolSector.name_en` ?? "-" (US는 한글 매핑 우선).

### Market Events Ingestion Foundation (ROB-128)

시장 이벤트 (US earnings, KR DART 공시, 향후 crypto/economic) 수집·저장·조회 foundation.

- **모델**: `app/models/market_events.py` — `MarketEvent`, `MarketEventValue`, `MarketEventIngestionPartition`
- **서비스**: `app/services/market_events/` — `repository`, `ingestion`, `query_service`, `normalizers`, `taxonomy`
- **라우터**: `app/routers/market_events.py` — GET `/trading/api/market-events/today`, `/range` (read-only)
- **CLI**: `scripts/ingest_market_events.py` — `--source finnhub|dart --category earnings|disclosure --market us|kr --from-date --to-date [--dry-run]`
- **런북**: `docs/runbooks/market-events-ingestion.md`

**안전 경계**: read-mostly 마켓 데이터, 브로커/주문/감시 mutation 없음. `raw_payload_json` 은 저장 전 `_redact_sensitive_keys` 적용. Python의 DB 쓰기는 `MarketEventsRepository` 경유. Fillwire의 DART 장중 INSERT는 [hk 7715 writer 계약](../contracts/market-data-writer.md#kr-dart-intraday)을 따른다. Prefect 배포는 후속 작업.

**DART 일일 목록 — 공식 OpenDART list.json과 접수번호 식별 (hk 6408)**

- 시장 전체 일일 목록은 공식 `https://opendart.fss.or.kr/api/list.json`(공시검색)을 `bgn_de=end_de=<접수일>`, `page_count=100`으로 페이지를 넘기며 읽는다(`app/services/market_events/dart_helpers.py::fetch_dart_filings_for_date`). 스크래핑(`OpenDartReader.list_date_ex`)은 쓰지 않는다. 각 요청은 `dart_capital._request`의 닫힌 오류 처리 한 곳을 지난다. 한 접수일이 50쪽(`DART_LIST_MAX_PAGES`, 5,000건)을 넘으면 목록을 불완전으로 보고 실패한다. 같은 접수번호는 한 번만 남긴다(페이지 사이 이동 대비).
- 🔴 **[결론 — 확인됨]** 공식 `list.json`의 `rcept_dt`는 `YYYYMMDD`뿐이고 접수 시각 필드가 없다(공식 필드표, 2026-11-27 확인: https://opendart.fss.or.kr/guide/detail.do?apiGrpCd=DS001&apiId=2019001). 행의 출처와 식별은 공식 목록이다.
- **접수 시각 보강 (hk 6968 보존, hk 6408 라운드 7, hk 7434)**: 시각은 같은 날짜의 공개 `dsac001/search.ax` 목록 스크래핑에서만 온다 — 우리가 직접 페이지를 읽는 리더(`dart_helpers.scrape_dart_receipts_for_date`)다. 키도 디스크 캐시도 없다. Python 수집기의 이 보강은 **매일 실행(`ingest_market_events`)에만** 있다. 백필(`scripts/backfill_dart_disclosures.py`)은 공식 행을 날짜 정밀도로만 쓰고 스크래핑을 하지 않는다(`--receipt-times` 없음, 예산 대상 호출 없음). 백필된 과거 행은 날짜 정밀도로 남는다. 저장소의 시각 보존 장치(`_keep_known_receipt_time`)가 백필이 이미 있는 시각을 지우지 않게 한다.
- **[확인됨, hk 7434]** `GET dart.fss.or.kr/dsab007/detailSearch.ax`는 키 없이 되는 목록이지만 결과 표에 접수일자(`YYYY.MM.DD`)뿐이고 접수 시각 열이 없다 — 접수 시각 원천이 아니다(2026-11-30 확인). 시각이 있는 공개 페이지는 `dsac001/search.ax`(기간별 공시, `시간` 열)뿐이다.
- 보강 규칙: 접수번호가 정확히 일치하고 접수일이 같은 공식 행에만 `HH:MM`을 붙인다(`join_receipt_times`). 시각은 `raw_payload_json.rcept_dt`에 남고 발행 열(`published_*`)은 비운다. 그래서 `disclosure_timing`은 `dart_receipt_time` 출처·분 정밀도로 읽는다. 같은 접수번호가 여러 번 나오면 모든 등장이 같은 시각일 때만 그 시각을 쓴다. 서로 다른 시각이면 모호하므로 버린다.
- 🔴 **완전성은 적용 범위(coverage)로 판정한다**: 스크래핑 결과가 그날의 공식 접수번호 전부를 포함하지 않으면 보강은 `None`이고, 그날 파티션은 `pending`(`receipt_time_unavailable`)으로 남아 다음 실행이 다시 읽는다. 스크래핑 실패도 같다. 공식 행은 날짜 정밀도로 저장된다(fail-open, 버리지 않는다).
- 🔴 **페이지 수는 서버가 선언한 건수로 판정한다 (hk 7434)**: `search.ax` 첫 페이지 헤더의 건수(`txtCB`, 예: `2,118건`)를 읽고 그 수만큼 모을 때까지 다음 페이지를 읽는다. 선언 건수 전에 '검색된 자료가 없습니다' 조각이나 읽기 실패가 오면 그 페이지를 `DART_SCRAPE_PAGE_ATTEMPTS`회 재시도하고, 그래도 안 되면 읽기 실패로 둔다 — 과거 `list_date_ex`는 중간 페이지의 일시적 빈 응답을 목록 끝으로 읽어 스크래핑을 잘랐고, 그 잘린 결과가 coverage 판정을 영구히 실패시켰다. `SCRAPE_CEILING_PAGES = 99`는 방어용 상한일 뿐 기대 페이지 수가 아니다. 첫 페이지의 빈 응답은 정상적인 0건 날이다.
- 🔴 **백필 예산은 DART HTTP 시도를 센다**: `--max-calls`는 목록 페이지 요청뿐 아니라 각 시도(020 재시도 포함)를 센다. `dart_capital._request`가 시도마다 훅을 부르고, 그 훅이 예산을 차감한다. 예산이 다 떨어지면 그 날은 `failed`로 남고(성공 처리하지 않는다) 실행은 `call_budget_exhausted`로 멈춘다. 다음 실행이 그 날을 다시 읽는다.
- 🔴 **알려진 한계**: 백필로 쓴 과거 행은 날짜 정밀도다. 매일 실행이 그 날을 다시 보강하기 전까지 시각이 없고, 분 정밀도 트리거(`dart_minute_trigger`, hk 8657에서 제거됨)는 그 공시를 `receipt_time_unknown`으로 보고했다.
- 종목: 공식 행의 `stock_code`(6자리, 영문 포함 KRX 단축코드 포함)가 심볼이다. 없으면(비상장) hk 4591 registry 규칙을 따른다. `corp_code`는 심볼이 되지 않는다.
- 정정 묶음 `group_key`: `dart:<corp_code 또는 심볼>:<보고서명 base>`. base는 선행 정정 태그(`[기재정정]`·`[첨부정정]`·`[첨부추가]`·`[변경등록]`·`[연장결정]`·`[발행조건확정]`·`[정정명령부과]`·`[정정제출요구]`)를 뗀 뒤 공백을 모두 뺀 것이다. 원본과 그 정정들은 같은 키다. 같은 회사가 같은 제목으로 낸 독립 공시도 같은 키를 받는다. 이 키는 제목 기준 묶음이며 정정 관계의 증명이 아니다. 접수번호 행은 각자 따로 남는다.
- 식별: 접수번호(`rcept_no`, 14자리)가 DART 행의 식별자다. `report_nm` 분류가 바뀌어도 같은 접수번호의 행은 하나이고, 저장소는 그 행의 `category`·`market`만 옮긴다(`MarketEventsRepository._align_dart_identity`). 같은 접수번호의 행이 둘 이상 있으면 `DartIdentityConflict`로 그 날을 실패시키고, 어떤 행도 합치거나 지우지 않는다.
- 🔴 **유니크 인덱스 전환은 이 변경에 없다.** `(source, category, market, source_event_id)` 인덱스는 그대로다. DART 전용 `(source, source_event_id)` 부분 유니크 인덱스는 기존 DB에 같은 접수번호의 여러 행이 없다는 보고 뒤에만 별도 마이그레이션으로 낸다. 확인은 `uv run python -m scripts.report_dart_identity_conflicts --database-url-env NAME`(읽기 전용 트랜잭션·8초 제한, 개수만 출력, 충돌이 있으면 종료 코드 1)으로 한다. 이 스크립트는 행을 고치지 않으며 충돌을 자동으로 정리하지 않는다. 실행은 pi에서 별도 작업으로 한다.
- 닫힌 실패 코드: DART 수집 실패는 `market_event_ingestion_partitions.last_error`에 메시지가 아니라 closed v2 코드만 남긴다. `http_4xx`(010/011/012/901 인증·키 거절, 021/100 요청 거절, 키 없음), `http_5xx`(800, 5xx), `quota`(020, 재시도 뒤), `timeout`, `transport`, `bad_response`(900·알 수 없는 상태·형식 오류·쪽 한도 초과). 그 밖의 실패(0건 판정 가드, 식별 충돌, 저장 오류)는 기존처럼 우리가 쓴 문장을 남긴다. 키 값은 어떤 경우에도 로그·저장 문자열에 들어가지 않는다.
- hk 3845 규칙(오늘·미래 날짜의 빈 결과 = pending, 확정 거래일의 빈 결과 = 실패, 달력 미상 = 실패)은 그대로다. 공식 API에는 디스크 페이지 캐시가 없어 `use_cache` 인자와 캐시 분기는 제거됐다.
- 구조화 자본 이벤트(hk 6582)는 여전히 접수번호로 결합하며, 공식 목록의 `corp_code`를 그대로 쓴다.
- 범위 밖: `get_disclosures` 라이브 경로, 경제 이벤트 원천, DART 유니크 인덱스 마이그레이션, 스케줄러 등록.

**DART 공시 — 아직 끝나지 않은 날 (hk 3845)**: 07:00 KST 실행은 대상 날짜가 오늘이고 DART 가 오늘
목록을 아직 올리지 않아 0건이 정상이다. 규칙은 하나: 대상 날짜 ≥ 실행 시점의 KST 오늘(`today_kst()`, 테스트는
`today=` 주입)이면 "미완료"다.
- 🔴 미완료 날짜가 **행 0건**이고 XKRX 가 **거래 세션**으로 확정한 경우만 실패가 아니다.
  `ingest_kr_disclosures_for_date` 는 `status="pending"` 을 반환하고 파티션을 `pending` 으로 남긴다
  (`mark_partition_pending`; `succeeded` 도 `failed` 도 아니다). 다음 실행(18:30, 다음 07:00)이 그 날을 다시 받는다.
- 🔴 지난 날짜의 확정 세션 0건은 지금처럼 `RuntimeError`(failed)다. 캘린더 unknown 분기도 오늘에 대해서 그대로 실패한다.
  행이 있었지만 전부 파싱 불가인 경우(#1085)는 오늘이어도 pending 이 아니다. 확정 비세션 0건은 오늘이어도 `succeeded` 다.
- 🔴 접수 시각 스크래핑은 항상 새 페이지를 읽는다 — 디스크 캐시가 없다(hk 7434). 과거 OpenDartReader 의
  `docs_cache/` 는 이른 "검색된 자료가 없습니다" 페이지를 계속 되돌려 줘 이후 실행에서 늦게 올라온 공시를 가렸다.
- CLI 요약 JSON 은 기존 키를 그대로 두고 `pending`(미완료 파티션 수)을 추가한다. `failed == 0` 이면 pending 이 있어도 종료 코드 0이다.
  `pending` 키는 날짜 단위 루프 경로(dart 등)에만 있고 finnhub 범위 경로는 바뀌지 않았다.

**DART 최초 수신 시각 (hk 6968)**: `ingest_kr_disclosures_for_date`는 제공자 응답을 받은 뒤의 우리 시계를
`market_events.first_received_at`에 새 행에만 기록한다. 재수집은 바꾸지 않고 기존 NULL 행은 채우지 않는다.
`get_disclosures`의 시각 투영 규칙은 MCP·분석 계약의 hk 6968 절을 따른다.

**DART 공시 심볼 연결 (hk 4591)**: `list_date_ex` 행에 `stock_code`가 없으면 공식 OpenDART `corpCode.xml`
레지스트리의 `corp_name`을 공백 정규화한 뒤 정확히 비교한다. 디스크 캐시는 7일 TTL이며 갱신은 원자적으로 수행한다.
정규화 이름에 해당하는 레지스트리 항목 중 유효한 KRX 단축코드 `stock_code`를 가진 상장사가 정확히 하나일 때만
그 코드를 `symbol`로 사용한다. KRX 단축코드는 `app.core.symbol.KR_SHORT_CODE`(`[0-9A-Z]{6}`, 숫자 6자리 또는
대문자 영문을 포함한 6자리 — 예: `0256C0`)이며 레지스트리 조회·명시 `stock_code`·백필이 이 한 규칙을 쓴다(hk 7031).
소문자, 6자가 아닌 값, 구분자가 있는 값은 `unlisted`로 거부하고 추측하지 않는다. 정확한 이름이 없으면 `no_registry_match`, 이름에 해당하는 항목은 있으나
유효한 상장 코드가 없으면 `unlisted`, 상장사가 둘 이상이면 `ambiguous_corp_name`, 레지스트리를 읽을 수
없으면 `registry_unavailable`을 `raw_payload_json.symbol_resolution_reason`에 기록하고 `symbol`은 `null`로 둔다.
퍼지 매칭은 하지 않으며 `corp_code`는 심볼로 대체하지 않는다. 행에 기존 `stock_code`가 있으면 기존 정규화 동작을
유지한다. 레지스트리 실패는 공시 수집을 실패시키지 않는다.

**DART 심볼 백필 (hk 5623)**: hk 4591 이전에 저장되어 `symbol IS NULL`인 KR DART 행은
`scripts/backfill_dart_symbols.py --from-date D --to-date D [--commit]`로 채운다. 기본은 미리보기이고 `--commit`만 쓴다.
대상 날짜의 공시 목록은 기존 `fetch_dart_filings_for_date`(`use_cache=False`)로 다시 받고, 행마다 같은 hk 4591 규칙
(`normalize_dart_disclosure_row`)으로 해석한다. 해석된 행은 `symbol` 열 하나만 `symbol IS NULL` 조건으로 갱신한다.
`first_received_at`, `raw_payload_json`, 다른 값은 건드리지 않으며 재실행은 아무것도 쓰지 않는다. 심볼 채움은
`updated_at`을 바꾸지 않는다: 일일 계획 번들은 `updated_at > created_at`인 행을 `observed_time_unproven`으로 보므로
(설계 5750 §7.1), 값 변화 없이 갱신 시각을 올리면 이 행들이 까닭 없이 강등된다. 해석되지 않은 행은
`NULL`로 남고 사유는 보고서(CLI 출력의 사유별 건수)에만 센다. `raw_payload_json`은 다시 쓰지 않는다.
쓰기는 `MarketEventsRepository.fill_dart_symbol_if_null` 하나뿐이다.
스케줄 등록은 없다. 날짜별 DART 실패는 보고서에 남고 종료 코드 1이다.

**DART 구조화 자본 이벤트 (hk 6582)**: 기존 날짜별 공시 수집은 주요사항보고서의 유상·무상증자, 감자,
전환·신주인수권·교환사채 및 자기주식 취득·처분 결정과 5% 보유·임원/주요주주 소유 공시에 대해
[주요사항보고서 API](https://opendart.fss.or.kr/guide/main.do?apiGrpCd=DS005)와
[지분공시 API](https://opendart.fss.or.kr/guide/main.do?apiGrpCd=DS004)의 해당 응답을 조회한다.
공시 이벤트는 기존 접수번호를 유지하고, 동일 접수번호와 회사 고유번호의 행만 결합한다. 주요사항보고서 조회는
최초접수일 구간을 최대 366일(양 끝 포함)로 제한한다. 유상증자 결정 응답에는 발행가와 납입일이 없다.
임원·주요주주 공시일은 접수번호의 날짜와 응답의 접수일 중 늦은 날짜를 반영한다.

- 금액·주식수·보유비율·비율 증감은 단위와 함께 `market_event_values`에 저장한다.
  `value_details`의 출처 기반 십진 문자열은 공용 Numeric 열의 소수점 자릿수 제약을 받지 않는다.
  보유비율 전 값은 공시된 이후 비율에서 증감(퍼센트포인트)을 뺀다. CB/BW 최저 조정가 기준 희석률(%)은
  권면총액 ÷ 최저 조정가 ÷ 발행주식수 × 100이다. 발행주식수는 공시 신주 수와 총수 대비 비율에서 역산하므로
  공시 반올림을 계승한다. 양수 입력이 하나라도 없으면 값은 `null`이고 누락 항목을 `reason`에 남긴다.
  최저 조정가 근거는 이벤트 원본에 보존한다.
- 배당 공시에 명시된 배당기준일을 [공시 원문 API](https://opendart.fss.or.kr/guide/detail.do?apiGrpCd=DS001&apiId=2019003)에서
  읽어 `YYYYMMDD` 값으로 저장하며, 접수번호 XML 항목에 담긴 HTML 원문도 UTF-8로 읽고 `배당기준일` 또는 허용된 `기준일` 표 셀 규칙을 적용한다. 확인 가능한 회계연도 종료월은
  [기업개황 `acc_mt`](https://opendart.fss.or.kr/guide/detail.do?apiGrpCd=DS001&apiId=2019002)를 따른다.
- HTTP 200의 본문 상태 `013/014`는 정상 빈 결과다. `020`은 1초·2초 백오프 후 재시도하고,
  `010/011/012/901`(인증 거절), `800`(서비스 불가), `021/100`(요청 제약/인자 오류)은 유형별 실패다.
  상세 조회 실패는 목록 행과 확보한 값을 저장한 뒤 해당 파티션을 실패 처리한다. 구조화 대상 공시의 같은 접수번호를 상세값 없이 다시
  수집하면 이전 수치와 원본 payload, 상세로 보정한 공시일을 보존한다. 페이싱 백필에도 같은 규칙을 적용한다.
- 기존 시장 이벤트 조회의 `values`에 구조화 수치가 포함되고 MCP `get_disclosures(include_values=True)`는
  저장된 수치를 접수번호별로 조회한다. MCP 기본 응답은 기존과 동일하다.

### 네이버 종목별 공시 접수 시각 및 KRX/NXT 세션 대조 (hk 6777)

`scripts/collect_naver_disclosures.py`는 공개 네이버 종목별 공시 JSON을 읽어 `MarketEventsRepository`로만
`market_events`에 기록한다. 기본은 dry-run이고 `--commit`만 삽입한다. taxonomy의 source는
`naver_disclosure`, category는 `disclosure`, market은 `kr`, symbol은 6자리 코드, provider ID는
`disclosureId`다. 네이버의 zone-less `datetime`은 `Asia/Seoul`로 해석해 UTC `provider_created_at`에,
원 문자열은 `provider_created_raw`와 raw payload에 함께 보존하고, `event_date`는 KST 날짜다.
`first_received_at`은 응답 후 수집기 시계이며 provider ID 충돌 시 기존 행·최초 수신 시각을 그대로 둔다.
종목별 페이지 조회는 최신 저장 시각보다 모든 행이 새로울 때만 다음 페이지로 진행하고 최대 5페이지다.

같은 심볼·KST 날짜·공백과 Unicode 호환형만 정규화한 제목이 유일하게 일치하는 저장 DART disclosure가
있으면 그 접수번호만 네이버 행 `raw_payload_json.dart_rcept_no`에 기록한다. DART 행은 갱신하지 않는다.
`scripts/diagnose_kr_sessions.py --date YYYY-MM-DD`는 네이버 세션 JSON을 한 번 읽어 exchange × market별
창을 `session_segment_of`가 해당 날짜에 내는 경계와 대조한다. 진단은 read-only이며 mismatch가 하나라도
있으면 exit 1, 그 밖에는 exit 0이다. HTTP 실패는 `unavailable` verdict로 출력한다.
`deploy/dagu/at-naver-disclosures/`는 평일 07:30–20:00 KST 5분 주기의 미등록 사본이다.

### 경제 캘린더 — tradingview_calendar (hk 7202)

`scripts/collect_economic_calendar.py [--from-date D] [--to-date D] [--countries KR,US,CN,JP,EU] [--commit]`
은 tvscreener 0.8.2 `get_economic_calendar`(익명 공개 엔드포인트, 키 없음)를 KST 날짜 창으로 읽어
`market_events`에 쓴다. 기본은 드라이런이며 DB 세션을 열지 않고, `--commit`만 쓴다. 창은 최대 31일이다.

- **출처·카테고리·시장**: source `tradingview_calendar`, category `economic`. 시장은 KR→`kr`, US→`us`,
  CN·JP·EU→`global`이다. 이 source는 `MARKET_EVENT_RETIRED_TRIPLES`에 없어 prune이 지우지 않는다
  (`tests/services/market_events/test_economic_calendar.py`가 고정한다). `EXPECTED_SOURCES`에는 넣지 않았다:
  DAG 사본은 미등록이므로 빈 파티션이 '누락'으로 보이지 않게 한다(Benzinga 캘린더와 같은 결정). 등록할 때 함께 정한다.
- **반환 필드와 시각 의미(라이브러리 DataFrame)**: `date` = 발표 시각, UTC, 분 정밀도. `reference_date` = 기간 기준일, UTC.
  `actual`·`forecast`·`previous` = float64이며 없으면 NaN. `period` 텍스트(예: `Nov. 2026`, `w/o Nov. 16, 2026`),
  `unit`·`scale` 텍스트, `importance` = `low`|`medium`|`high`, `ticker` = 지표 코드(예: `ECONOMICS:KRINTR`, 없을 수 있음),
  `id` = 문자열. 라이브러리는 원본 JSON을 주지 않으므로 발표 시각의 원문 오프셋은 공개 API로 얻을 수 없다.
  라이브러리가 정규화한 UTC 값을 `raw_payload_json.release_time_raw`에 둔다.
- **읽기와 창**: 라이브러리의 공개 래퍼 `get_economic_calendar`는 오류 본문(HTTP 200 + `result` 없음)을
  `response.json().get("result") or []`로 빈 결과로 바꾼다. 그래서 같은 엔드포인트·헤더·시간 제한·국가 목록을
  쓰되 직접 읽고, `result`가 목록이 아니면 `EconomicCalendarBadResponse`로 실패한다(성공 0건이 아니다). 라이브러리의
  요청 한도(`ECONOMIC_CALENDAR_LIMIT`)에 닿으면 자르지 않고 `EconomicCalendarTruncated`로 실패한다. 창은 라이브러리와
  같은 UTC 날짜 단위(양끝 포함)이며 KST 날짜 D는 UTC `[D-1 15:00, D 15:00)`이므로 요청은 UTC 날짜 `from-1 .. to`다.
  결과는 발표 시각의 KST 날짜로 다시 거른다. 창 밖 행은 `outside_window`로 센다.
- **키와 행**: `source_event_id` = 엔드포인트 `id`. 없으면 건너뛴다(`no_provider_id`). `event_date` = 발표 시각의 KST
  날짜(파티션 날짜). 발표 시각은 `published_at`(UTC), `published_precision`(`minute`|`second`), `published_offset`
  `+00:00`과 `release_time_utc`에 둔다. 지표 코드는 종목이 아니므로 `symbol`은 비우고 원문 payload에만 둔다.
  `importance` 열은 low=1, medium=2, high=3이며 `/invest`의 고영향 판정(3)과 맞춘다.
- **값**: `market_event_values`에 행 하나(`metric_name` = `actual`, `period` = 공급자 텍스트). `actual`·`forecast`·
  `previous`는 정확한 decimal로 저장한다(라이브러리 float의 최단 repr, 공급자 표기 정밀도 안에서 정확하다).
  값이 없으면 NULL이고 `value_details.missing`에 사유가 있다: `not_released`(발표 시각이 관측 시각보다 늦은 actual),
  `not_provided`(그 밖). 0은 0이다(예: 도쿄 CPI MoM `0.0`). `value_details.first_observed_at`은 각 값(actual,
  forecast, previous)이 **그 값으로** 처음 보인 실행의 관측 시각이다. 값이 바뀌면 그 실행이 새 시각을 받는다. 값이
  그대로면 시각을 유지한다. `value_details.observed_values`에 마지막으로 본 값 텍스트를 함께 둔다.
- **개정**: 정규 내용(제목·국가·통화·지표·기간·단위·발표 시각·값)을 sha256으로 해시한다. 최신 개정과 같으면 아무것도
  쓰지 않는다. 다르면 `market_event_revisions`에 판본을 붙이고(관측 시각 = 그 실행), 현재 행을 갱신한다.
  `first_received_at`은 최초 삽입에서 고정된다. 1회차에 actual이 없고 2회차에 있으면 2회차가 개정이다.
  더 오래된 관측(같은 행의 최신 개정보다 관측 시각이 이른 읽기)은 `stale`로 건너뛴다. 최신 행을 되돌리지 않는다.
- **파티션**: 요청 국가의 시장 × KST 날짜마다 하나다. 시장은 `COUNTRIES_BY_MARKET`의 국가를 **모두** 요청해야
  완료된다(`global` = CN·JP·EU). 일부만 요청한 실행은 그 시장의 파티션을 `succeeded`로 만들지 않는다. 이미
  `succeeded`면 그대로 두고, 아니면 `pending`으로 둔다(행은 쓴다). 수집 성공은 행 0건이어도 `succeeded`(공급자가 정상 응답했다는 뜻).
  조회 실패는 그 창의 모든 파티션을 `failed`(`economic_calendar_fetch_failed:<예외 이름>`)로 남기고 아무것도 쓰지 않는다.
  쓰기 실패는 그 파티션만 롤백하고 `failed`(`economic_calendar_write_failed:<예외 이름>`)로 남긴다. 🔴 `succeeded`
  파티션도 매번 다시 읽는다. 개정은 재조회로만 보이기 때문이다.
- **읽기**: `/invest` 캘린더의 중복 제거(`calendar_service._source_priority`)는 `tradingview_calendar`를 `tradingview`와
  같은 우선순위(20, ForexFactory 10보다 높음)로 둔다. 다른 읽기 경로는 바뀌지 않았다. 다만 KR·US 국가의 행은
  market `kr`·`us`로 저장되므로 그 시장의 `/invest` 캘린더에 그대로 나타난다. 이것은 읽기 변경이 아니라 데이터
  배치의 결과이며 PR에 명시했다.
- **범위 밖**: 전략·점수 입력, 스케줄러 등록(DAG 사본은 `deploy/dagu/at-economic-calendar/` 미등록), tvscreener의
  다른 기능, 기존 행 삭제, `ForexFactory`·`tradingview`(prune 대상) 행의 처리.

### Benzinga calendar ingestion (hk 6513)

운영자 결정 `hk:doc decision/2026-11-25/at-benzinga-trial-front-use`: 체험 요금제 기간에는 Benzinga 캘린더를 결정
흐름 앞단에서 쓰고, 체험 종료 전에 자체 소스로 대체할 수 있도록 원본 증거를 남긴다.

- **표면**: `app/services/benzinga_http.py`(공유 HTTP·시각 헬퍼 — hk 6511 이 바꾸는 `app/services/benzinga_news.py`
  는 건드리지 않는다), `app/services/benzinga_calendars/`(`spec`·`client`·`normalizers`·`ingestion`·`compare`),
  CLI `scripts/ingest_benzinga_calendars.py`. 행은 `market_events` 에 `source="benzinga"`, `market="us"` 로
  들어가며 쓰기는 `MarketEventsRepository` 하나뿐이다(직접 SQL 금지).
- **게이트**: `BENZINGA_CALENDARS_ENABLED` 가 정확히 `"true"`(기본 false)이고 키는 env `BENZINGA_API_KEY` 에서만
  읽는다. 인증은 query 파라미터 `token=<key>` 뿐이다(헤더 토큰은 401 — 2026-11-25 실호출 확인). 게이트가 꺼져
  있으면 CLI 는 **네트워크 호출·DB 접근·키 읽기 전에 exit 2** 다. 키 값은 로그·에러·저장 payload 어디에도 남지
  않는다(`redact_token`).
- **카테고리 → 엔드포인트**(필드 이름은 아래 문서의 응답 예시 그대로):
  | category | endpoint | 문서 |
  |---|---|---|
  | earnings | `GET /api/v2.1/calendar/earnings` → `earnings[]` | https://docs.benzinga.com/api-reference/calendar-api/get-earnings |
  | analyst_rating | `GET /api/v2.1/calendar/ratings` → `ratings[]` | https://docs.benzinga.com/api-reference/calendar-api/get-ratings |
  | guidance | `GET /api/v2.1/calendar/guidance` → `guidance[]` | https://docs.benzinga.com/api-reference/calendar-api/get-guidance |
  | dividend | `GET /api/v2.2/calendar/dividends` → `dividends[]` | https://docs.benzinga.com/api-reference/calendar-api/get-dividends |
  | economic | `GET /api/v2.1/calendar/economics` → `economics[]` | https://docs.benzinga.com/api-reference/calendar-api/get-economics |
  | conference | `GET /api/v2.1/calendar/conference-calls` → `conference[]` | https://docs.benzinga.com/api-reference/calendar-api/get-conference-calls |
  | short_interest | `GET /api/v1/shortinterest` → `shortInterestData{}` | https://docs.benzinga.com/api-reference/market-data/get-short-interest-data |
  | wiim | `GET /api/v2/news?channels=WIIM` → 배열 | https://docs.benzinga.com/api-reference/news-api/wiims/get-wiims |
  | split | `GET /api/v2.1/calendar/splits` → `splits[]` | https://docs.benzinga.com/api-reference/calendar-api/get-splits |
  | merger_acquisition | `GET /api/v2.1/calendar/ma` → `ma[]` | https://docs.benzinga.com/api-reference/calendar-api/get-ma |
  | offering | `GET /api/v2.1/calendar/offerings` → `offerings[]` | https://docs.benzinga.com/api-reference/calendar-api/get-offerings |
  | fda | `GET /api/v2.1/calendar/fda` → `fda[]` | https://docs.benzinga.com/api-reference/calendar-api/get-fda |
  | ipo | `GET /api/v2.1/calendar/ipos` → `ipos[]` | https://docs.benzinga.com/api-reference/calendar-api/get-ipos |
  | option_activity | `GET /api/v1/signal/option_activity` → `option_activity[]` | https://docs.benzinga.com/api-reference/calendar-api/get-optionactivity |
  | insider_trade | `GET /api/v1/sec/insider_transactions/filings` → `data[]` | https://docs.benzinga.com/api-reference/calendar-api/insider-transaction/get-insider-transaction-filing |
  | congress_trade | `GET /api/v1/gov/usa/congress/trades` → `data[]` | https://docs.benzinga.com/api-reference/calendar-api/government-trades/get-government-trades |
  | analyst_insight | `GET /api/v1/analyst/insights` → `analyst-insights[]` | https://docs.benzinga.com/api-reference/calendar-api/analyst-insights/get-analyst-insights |
  | call_summary | `GET /api/v1/transcripts/summaries` → `data[]` | https://docs.benzinga.com/api-reference/delivery-api/summaries/fetch-summaries |

  캘린더 계열은 `page`/`pagesize` + `parameters[date_from]`/`parameters[date_to]`(선택 `parameters[tickers]`),
  short interest 는 `symbols`(필수)/`from`/`to` + `page`/`pageSize`, news/WIIM 은 `dateFrom`/`dateTo` +
  `page`/`pageSize`(최대 100)를 쓴다. `shortInterestData` 는 심볼별 `{data: []}` 맵이라 평탄화한다.
  추가 캘린더(`split`, `merger_acquisition`, `offering`, `fda`, `ipo`)도 같은 page/pagesize/date 필터를 쓴다.
  FDA 심볼 필터 이름은 `parameters[securities]`다(그 밖의 해당 캘린더는 `parameters[tickers]`).
  옵션 이상거래는 `page`/`pageSize`와 `parameters[date_from]`/`parameters[date_to]`를 쓴다. SEC 내부자 filing은
  `page`/`pagesize`/`date_from`/`date_to`를 쓰며, 선택 `--symbols`는 `search_keys_type=symbol`과 `search_keys`로
  보낸다. 의회 거래는 `page`/`pagesize`와 `updated_since`를 쓴다(`updated_since`는 요청 창 시작의 UTC Unix 초).
  ingestion은 disclosure를 놓치지 않도록 category 조회/파티션 창을 30일 뒤로 확장하며 `report_date`를 event_date로 쓴다;
  선택 `--symbols`는 `search_keys_type=ticker`와 `search_keys`로 보낸다. analyst insights는 `page`/`pageSize`와
  `date_from`/`date_to`(선택 `symbols`)를 쓴다.
  Transcript summaries(hk 7920)는 delivery API라 `page`(1부터)+`page_size`와 ET 날짜 경계를 UTC 로 바꾼 RFC 3339
  `from`/`to`(ET 자정~23:59:59, DST 반영 — UTC 자정 경계는 ET 저녁 콜을 빠뜨린다), `sort_by=created_at`을 쓰고,
  선택 `--symbols`는 `symbol` 하나로 보낸다(여러 티커는 계약 오류로 거부 — 콤마 결합값은 어느 티커와도 맞지 않아 빈 읽기가 된다).
  `call_summary`=`created_at`(ISO instant, 오프셋 없음은 UTC)의 ET 날짜(`event_date`), `symbol`, `released` 상태이며,
  정체성은 `summary_id`→`call_id`→`transcript_id`→`symbol:date` 순이다. 서사는 bounded raw payload에만 두고
  수치 `sentiment`만 `score` 단위 값 행으로 저장한다(없으면 값 없이 보관, 있으나 숫자가 아니면 행 실패).
  수집 CLI는 `scripts/ingest_benzinga_call_summaries.py`(dry-run 기본, `--date`/`--from-date`/`--to-date`·선택
  `--symbols`·`--commit`·`--force`·`--max-pages`, 미지정 창은 ET 오늘-6일~오늘)이며 같은
  `BENZINGA_CALENDARS_ENABLED` 게이트·키·토큰 규칙을 따른다. DAG 사본은
  `deploy/dagu/at-benzinga-call-summaries/`(평일 ET 07:15, ET 3일전~오늘 `--force` — 월요일 실행이 금요일 실행 뒤 요약을 받는다, 미등록)뿐이다.
  새 category의 날짜·값 정규화는 문서 필드에 한정한다: split=`date_announced`(ratio 분자/분모, shares),
  merger_acquisition=`date`(deal_size, 통화), offering=`date`(주식 수와 금액은 각각 shares/통화), fda=`date`,
  ipo=`date`(`pricing_date`는 date가 유효하지 않을 때만 대체; 둘 다 날짜 정밀도가 없으면 해당 row를 건너뜀),
  option_activity=`date`(가격·계약 수·비용 basis는 USD/contract·contracts·USD), insider_trade=`filing_date`
  (중첩 transaction shares·price_per_share는 shares·USD/share, transaction_code·acquired_or_disposed는
  거래별 텍스트 값), congress_trade=`report_date`
  (amount 구간의 최소/최대는 USD, 값 period에는 `transaction_date`), analyst_insight=`date`(pt는 USD/share,
  action·rating·rating_prior는 텍스트 값, pt_prior는 USD/share; prior 둘은 있을 때만 저장).
  IPO status는 `deal_status`를 따라 Priced→released, Withdrawn→cancelled, Postponed→tentative, 기타→scheduled다.
  `date`가 연도뿐이고 유효한 `pricing_date`도 없으면 정밀도를 꾸며내지 않고 행을 건너뛴다. `ipo_doc_example.json`은
  이 비정밀 실제 응답을 그대로 보존하고, 유효한 정규화 예제는 docs의 schema field examples를 표시한
  `ipo_schema_doc_example.json`을 사용한다.
  비수치 FDA 본문은 raw evidence에만 둔다.
  Insider filing의 provider id는 filing `id`, 각 나머지는 row `id`다. 이 아홉 예시 응답은
  `tests/fixtures/benzinga_calendars/*_doc_example.json`에 문서 예시 그대로 보존하고 출처를 README에 기록한다.
  `ok=false` 오류 봉투·키 누락·비객체·비리스트 행은 **페이지 전체 실패**이고, 캘린더 계열의 읽기 종료는
  `len(rows) < pagesize` 가 아니라 **빈 페이지**로만 판정한다 — 제공자가 요청한 `pagesize` 를 조용히 낮게
  캡해도 페이지 0,1,2… 를 끝까지 읽으므로 잘린 첫 페이지를 완전한 읽기로 오인하지 않는다. 페이지 상한
  (기본 20)에 닿았는데 그 페이지가 비어 있지 않으면 잘린 읽기이므로 실패다 — 빈 날로 읽지 않는다.
  **news/WIIM 예외(hk 7919)**: `/api/v2/news` 는 `pageSize` 와 무관하게 페이지를 25행에서 자른다
  (2026-12-01 실측: 50·100 요청 모두 25행). 그래서 news 모양 읽기(그림자 `fetch_benzinga_news_all`,
  캘린더 클라이언트의 `row_key is None` 경로)는 25행보다 짧은 페이지를 빈 페이지와 같은 읽기 종료로 본다.
  상한에서 멈췄는데 마지막 페이지가 가득 찼으면 잘림을 기록한다 — 그림자는 poll_status 에
  `truncated=true`·`pages_fetched`·`count` 를 남기고, 캘린더 클라이언트는 모은 행 수와 함께 상한 초과를
  실패로 올린다. 요청한 `pageSize` 와 비교해 짧다고 끝내지 마라 — 기준은 유효 페이지 크기 25다.
  **빈 결과의 정본은 제공자 문서의 404 다**: Benzinga 캘린더·WIIM 문서는 행이 없는 답을
  `HTTP 404` + `{"ok": false, "errors": [{"code": "no_data_found", …}]}` 로 적는다. 그래서 **정확히 그 404**
  (모든 `errors[].code` 가 `no_data_found`)만 **빈 페이지**로 읽는다 — 0페이지면 빈 날(파티션 `succeeded`,
  `event_count=0`), 데이터 뒤 페이지면 읽기 종료(모은 행 유지)다. 그 밖의 non-200(5xx·429·그 밖의 4xx)·본문
  불일치와 **200 + `ok=false`** 는 실패다: 200 봉투를 빈 날로 읽으면 파티션이 `succeeded` 가 된다. 읽기를 끝내는
  나머지 형태는 오류 플래그 없는 `{"earnings": []}` 다. **200 최상위 빈 배열도 빈 페이지**다: 2026-11-26
  실호출에서 earnings(11-26·11-25)와 ratings(11-26)가 HTTP 200 `[]`를 반환했으며, earnings는 US 공휴일의
  빈 날이었다. 따라서 캘린더 응답은 최상위 `[]`도 빈 날 또는 페이지 종료로 읽는다. 비어 있지 않은 최상위
  배열과 스칼라 본문은 계약 오류다.
- **게이트 범위**: `BENZINGA_CALENDARS_ENABLED` 는 **모든 모드**(수집·`--compare-earnings` 포함)에 걸린다.
  꺼져 있으면 어떤 모드도 네트워크·DB 세션·키 읽기 없이 exit 2 다(비교 모드도 예외가 아니다).
- **taxonomy 확장(추가형)**: `CATEGORIES` 에 `analyst_rating`·`guidance`·`dividend`·`short_interest`·`wiim`·
  `split`·`merger_acquisition`·`offering`·`fda`·`ipo`·`option_activity`·`insider_trade`·`congress_trade`·
  `analyst_insight`, `SOURCES` 에 `benzinga`. 컨퍼런스콜은 기존 `conference`, 경제지표는 기존 `economic`(미국 행만)을 쓴다.
  hk 7920 추가분: `CATEGORIES` 에 `call_summary`.
  기존 값은 그대로이고 `market_events` 에 category/source CHECK 는 없다(코드가 정본).
- **시각 계약**: `first_received_at` 은 **우리 시계의 최초 관측**이며 재수집이 덮어쓰지 않는다(리포지토리
  갱신 열에서 제외). 제공자 시각은 `provider_created_at`/`provider_updated_at`(aware UTC)과
  `provider_created_raw`/`provider_updated_raw`(받은 그대로)로 함께 남긴다. 캘린더 계열 `updated` 는 Unix
  seconds, WIIM `created`/`updated` 는 RFC 2822(`-0400`)다. 해석 불가는 `null` 이며 0 으로 채우지 않는다.
  WIIM 의 `event_date`(파티션 날짜)는 제공자 오프셋대로 `America/New_York` 날짜다 — 20:00 ET 이후 기사는
  UTC 로는 다음 날이지만 ET 로는 같은 날이며, 그 시간대가 WIIM 의 주 모집단이다.
- **WIIM 다중 태그(hk 7919)**: WIIM 항목은 기사 속 모든 이동 종목에 태그된다(업종 단위 항목은 수십 개).
  정규화는 태그 전부를 정렬·중복 제거해 `market_events.symbols` 배열(v2 공통 형식)에 저장하고, 레거시
  `symbol` 열에는 첫 태그를 남겨 옛 리더가 그대로 동작한다. WIIM 을 읽는 리더는 두 열을 함께 본다
  (`symbol == X OR symbols @> [X]` — `us_mover_causes`·`retro_symbol_events`·시장 이벤트 조회가 같은 규칙):
  이벤트는 태그된 모든 심볼에서 발견된다. 다른 카테고리는 `symbols` 키를 보내지 않으므로 저장된 합집합
  (예: SEC 티커 병합)을 지우지 않는다. 개정 해시는 원문 행 기준이라 태그 목록은 개정으로만 바뀐다.
- **revision**: `market_event_revisions`(append-only, UPDATE/DELETE/TRUNCATE 는 **모든 역할**에 대해 트리거가
  거부). 레코드의 정규화 payload 해시가 최신 revision 과 같으면 아무것도 쓰지 않고(값·`first_received_at`·
  `updated_at` 불변), 다르면 새 revision 행을 추가한 뒤 현재 `market_events` 행을 갱신한다 — **덮어써서
  이전 상태를 잃지 않는다**. 유일키는 `(source, category, market, source_event_id, revision_seq)` **하나뿐**이다:
  A→B→A 처럼 같은 내용이 다시 관측되면 그대로 세 번째 revision 이고, 최신 행이 항상 최신 관측을 설명한다.
  `append_revision` 이 False(동시 writer 가 같은 seq 를 가져감)면 현재 행을 갱신하지 않고 파티션을 실패로
  남긴다. `source_event_id` 로 식별되는 행은 개정으로 **`event_date`·`symbol`·`fiscal_year`·`fiscal_quarter`
  가 움직일 수 있으므로** 갱신 열에 포함된다(자연키 행은 그 값들이 키 자체라 불변). 다만 `None` 은 저장된
  값을 지우지 않는다 — 해석 실패는 "이제 모른다"가 아니라 그 실행이 증명하지 못한 것이다.
  `market_event_values` 도 **제공자 행이 그 레코드의 현재 전체 상태**라는 규칙을 따른다
  (`replace_values=True`, Benzinga 경로만): 개정이 회계 기간을 옮기면 이전 기간의 값 행은 남기지 않고
  지운다(`period` 가 값 키의 일부라 그대로 두면 같은 지표의 옛 값이 새 값 옆에 남아 first-match 리더가
  낡은 값을 낸다). 다른 writer 의 기존 upsert 동작은 바뀌지 않는다.
- **raw payload**: `raw_payload_json` 은 2,000자 넘는 문자열을 절단하고(`…(truncated)`) 리포지토리에서
  redaction 을 거친다. 대체 비교에 필요한 증거는 남기되 무한 blob 은 남기지 않는다.
- **리더(union/prefer 규칙 명시)**: `get_earnings_calendar` US 성공 응답은 Finnhub 행에 **저장된 Benzinga
  earnings 행을 union** 한다. 적용 조건은 (a) 게이트 on, (b) 창 안에 저장된 `source="benzinga"` earnings 행이
  존재, (c) 그 (symbol, date) 를 Finnhub 이 보고하지 않을 때뿐이다. 즉 **Finnhub 이 이긴다** — 같은
  (symbol, date) 에 Benzinga 행을 겹쳐 넣지 않는다. 추가 행은 `source="benzinga"` 로 표시되고, 최상위에
  `sources`·`benzinga_union`(added_rows·rule)이 붙는다. 위 조건이 하나라도 없거나 저장소 읽기가 실패하면
  Finnhub payload 는 **바이트 동일**하게 그대로 나간다(게이트 off golden, fail-soft). Finnhub 실패 시의
  ROB-1384 fail-closed 계약(저장분 degraded 폴백·`earnings_lookup_failed`)은 변경 없고, 그 폴백 행은 이미
  `source` 별로 라벨링된다. market events 읽기 표면(`/trading/api/market-events/...`)도 `source` 필드로
  벤징가 행을 그대로 노출한다. 추가 행의 `hour` 는 소비자(`earnings_context._TIMING_MAP`)가 매핑하는
  **제공자 코드**(`bmo`/`amc`/`dmh`, 판단 불가는 `unknown`)이고 우리 닫힌 값은 `time_hint` 에 그대로 남는다 —
  `hour` 에 `after_close` 같은 닫힌 값을 넣으면 소비자가 시점을 unknown 으로 읽는다.
- **파티션·재실행**: `(benzinga, category, us, date)` 파티션. `--force` 없이는 `succeeded` 파티션을 건너뛰므로,
  개정을 잡아야 하는 날짜는 **매 실행 `--force` 로 다시 받는다**(같은 payload 는 payload 해시 비교로 0행).
  fetch 실패는 그 창의 처리 대상 파티션 전부를 `failed` 로 남긴 뒤 예외를 다시 올린다. 개정으로
  `event_date` 가 움직이면 새 날짜 파티션에 기록되고 이전 날짜 파티션에는 그 행이 없다(파티션은 그 날짜에
  관측된 행의 수를 센다). **`--symbols` 로 좁힌 읽기는 파티션을 완료시키지 않는다** — 그 부분집합만 덮으므로
  파티션은 `pending` 으로 남고(이미 완료된 파티션을 `pending` 으로 내리지는 않는다) 다음 전체 읽기가 그 날을
  다시 받는다. AAPL 전용 읽기가 `succeeded` 를 찍으면 이후 MSFT 전용·전체 읽기가 fetch 전에 건너뛰어
  결손이 영구화된다. `first_received_at` 은 **fetch 가 돌아온 뒤**의 시계다(요청 시각이 아니다).
  `requires_symbols` 카테고리(현재 `short_interest`)는 클라이언트가 symbols 없는 fetch 를 거부하므로
  전체 읽기 경로가 없고 모든 쓰기가 symbol-scoped라 파티션이 영구 `pending`으로 남는다 — invest coverage 의
  stuck 집계는 spec 의 `requires_symbols` 에서 도출한 그 카테고리들의 `pending` 파티션을 제외한다(hk 7059).
- **CLI**: `scripts/ingest_benzinga_calendars.py` — `--category`(콤마/반복, 필수), `--date` 또는
  `--from-date/--to-date`, `--symbols`(short_interest 필수, 그 밖에는 선택 필터), `--commit`(없으면 dry-run,
  네트워크 0), `--force`(succeeded 파티션 재수집 — 개정 포착에 필요), `--max-pages`,
  `--compare-earnings`(읽기 전용, 게이트는 동일하게 적용).
- **비교 도우미**: `app/services/benzinga_calendars/compare.py::compare_earnings` — Finnhub 대비 coverage
  (심볼 공통/한쪽만, 항목 한쪽만)와 **양쪽이 모두 관측한 항목에 대해서만** 시간대 일치/불일치/unknown 을 낸다.
  대체 판정용 읽기이며 어떤 정책·게이트도 바꾸지 않는다.
- **DAG 사본**: `deploy/dagu/at-benzinga-calendars/`(장전 1회, 장중 30분). 둘 다 스케줄이
  `America/New_York` 이므로 **날짜도 `TZ=America/New_York date +%F`** 로 계산한다(KST 날짜는 10:00 ET 이후
  하루 앞서고, Benzinga 캘린더의 `date` 도 미국 날짜다). 장전은 `--from-date` 에 ET 3일 전을 주어
  장후 실적 실제값·가이던스·개정 행을 다음 날 다시 읽는다(hk 7917; 등록본은 2026-12-01 설계 세션이 바꿨다).
  개정을 잡기 위해 두 DAG 모두 `--force` 를 준다 —
  없으면 장전이 오늘 파티션을 `succeeded` 로 만들어 장중 틱이 fetch 전에 건너뛴다. **등록되지 않았다** —
  등록은 설계 세션 몫이다. `short_interest` DAG 사본(`deploy/dagu/at-benzinga-short-interest/`)은
  2026-12-01 설계 세션이 등록했다(hk 7917). 그래서 캘린더 쪽은
  `market_events/expected_sources` 의 `EXPECTED_SOURCES` 에 넣지 않았다 — 스케줄이 없는데 기대 소스로 두면
  신선도·`data_gaps` 가 매일 누락을 보고한다. DAG 를 등록할 때 같은 PR 에서 함께 정한다.
- **마이그레이션** `20261125_hk6513_benzinga`: 추가형. `market_events` 에 5개 nullable 열과
  `market_event_revisions` 표를 더하고 `at_app` 에 조건부 GRANT(SELECT·INSERT, 시퀀스 USAGE·SELECT)를 준다.
  downgrade 는 revision 행이나 provider 증거 열이 채워진 `market_events` 행이 있으면 거부한다.
- **범위 밖**: 뉴스(hk 6511·후속), Benzinga Pro 웹 엔드포인트, short interest 의 기본 symbol 목록 자동 결정,
  스케줄 등록, 주문 경로.
- **테스트**: `tests/services/benzinga_calendars/`(픽스처 정규화·idempotency·revision·client 계약·비교,
  hk 7919: WIIM 전 태그 저장·`symbols` 중복 제거·news 짧은 페이지 종료·상한 초과 행 수),
  `tests/mcp_server/test_benzinga_earnings_union.py`(union·게이트 off golden), `tests/test_benzinga_calendars_cli.py`,
  `tests/services/benzinga_calendars/test_call_summary.py`(hk 7920: docs형 픽스처·ET 날짜·sentiment·delivery 페이징),
  `tests/test_ingest_benzinga_call_summaries_cli.py`(게이트·드라이런·키 실패),
  DB 왕복 `tests/services/benzinga_calendars/test_ingestion_db.py`(CI),
  `tests/services/test_market_events_query_service.py`(CI, hk 7919: WIIM 비첫 태그 조회).
  뉴스 그림자 페이징·잘림 기록은 `tests/services/test_benzinga_news.py`·
  `tests/scripts/test_benzinga_news_shadow.py`(합성 픽스처, 네트워크 없음).

### US 공매도 잔고 수집 — Benzinga short interest (hk 7289)

`scripts/collect_benzinga_short_interest.py`는 Benzinga `GET /api/v1/shortinterest`(`token` 쿼리 파라미터,
키 `BENZINGA_API_KEY`)를 hk 6513 캘린더 ingestion의 writer로 적재하는 수동 수집기다. 🔴 기본은 드라이런이며
드라이런은 네트워크·DB 세션·키 읽기를 하지 않는다(게이트만 본다). `--commit`만 쓴다. 게이트
`BENZINGA_CALENDARS_ENABLED`가 정확히 `"true"`가 아니면 어떤 모드도 exit 2다. 주문·브로커·원장·승인·MCP
  모듈을 import하지 않는다(정적 테스트). 스케줄 사본은 `deploy/dagu/at-benzinga-short-interest/`이며
  2026-12-01 설계 세션이 등록했다(hk 7917).

- **키와 행 정체성**: `source_event_id` = `benzinga:short_interest:<심볼>:<settlementDate>`. 같은 결제일의 다른
  payload는 `market_event_revisions`에 판본을 더하고 현재 행을 갱신한다(삭제·덮어쓰기 없음). 같은 payload 재수집은
  행·revision 0건이다. `settlementDate`가 없는 행은 `recordDate`로 대체하지 않고 거부한다(정체성이 바뀌므로).
- **시각 (PIT)**: `event_date` = `recordDate`(공시일, 결제일 뒤 약 7영업일로 관측, hk 7289 확인 2026-11-29). 공시일은
  date-only 발표 사실로 `published_date`·`published_precision=date`에 저장한다. 가용 시각은 **`recordDate` 당일의
  America/New_York 끝**이다(소비자 규칙; 별도 열 없음). `first_received_at`은 최초 insert 시각이며 재수집이 바꾸지
  않는다. `settlementDate`·`exchangeReceiptDate`·`sector`·`industry`·`exchange`는 원본 payload에 남는다.
- **값**: `short_interest`(shares), `days_to_cover`(days), `short_percent_of_float`(%),
  `short_interest_prior_month`(shares, `previous`), `short_interest_change_pct_mom`(%), `shares_float`·
  `average_daily_volume`·`shares_outstanding`(shares)이다. 값 period는 결제일이다. 정확한 decimal 문자열이며
  빈 값은 0이 아니라 행이 없다.
- **심볼 선택**: 기본은 `us_symbol_universe`의 활성 보통주(`is_common_stock = true`; 미상은 제외) ∪ 운영 ETF
  (`SESSION_MINUTES_FIXED_SYMBOLS_US`, 기본 SPY·QQQ·SMH). DB 조회는 `--commit`에서만 한다. `--symbols`를 주면
  보통주 목록을 대체하고 ETF는 `--no-etfs`가 아니면 더한다. 심볼은 DB 점 표기(`BRK.B`)이며 `KRW-*`·`005930`·`^GSPC`
  같은 비미국 토큰은 거부한다. 점 표기를 Benzinga가 받는지는 **검증되지 않았다**(라이브 확인 대상; 모르는 심볼은 행이 없을 뿐이다).
- **배치 크기**: 요청당 기본 **50 심볼**(`--batch-size`, 1–100). 제공자가 받는 최대 심볼 수는 이 변경에서 라이브로
  측정하지 않았다(빌드 환경에 키가 없었다). 첫 운영자 `--commit`이 확인한다. 배치가 거부되면(HTTP 4xx/5xx) 그 배치의
  파티션이 failed로 남고 나머지 배치는 계속되며 exit 1이다. 오류는 예외 클래스 이름만 보고한다.
- **기간**: 기본 최근 200일(약 12 결제 주기), 정기 DAG는 최근 30일을 다시 읽는다. `from`/`to`가 공시일과 결제일 중
  무엇으로 거르는지는 **검증되지 않았다**. 창은 양쪽을 넉넉히 덮도록 잡았다.
- **파티션**: 심볼 필터 읽기는 파티션을 `succeeded`로 만들지 않는다(기존 hk 6513 규칙). 그래서 이 카테고리는 항상
  `pending`이며 커버리지의 `requires_symbols` 제외가 그대로 적용된다.
- **기존 행**: hk 6513의 short_interest 행은 키가 `symbol:recordDate`였다. 이 변경은 그 행을 다시 쓰지 않는다. 같은
  심볼·같은 결제일의 옛 키 행은 공존할 수 있으며, 정리 여부는 설계 세션이 결정한다(프로덕션 행 존재 여부는 이 변경에서 확인하지 않았다).
- **테스트**: `tests/services/benzinga_calendars/test_short_interest_collector.py`(정규화 키·PIT·값·심볼·배치·배치 격리·
  revision), `tests/scripts/test_collect_benzinga_short_interest_cli.py`(게이트·드라이런 DB 무접근·키 실패·exit 코드·정적 경계),
  `tests/scripts/test_dagu_benzinga_short_interest_dag.py`. 픽스처 `tests/fixtures/benzinga_short_interest/synthetic_rows.json`은 합성이다.

### Benzinga NewsQuantified 뉴스 가격 반응 (hk 7188) — 은퇴 (hk 8657)

운영자 결정 `decision/2026-12-10/at-retire-three-datasets`로 이 수집을 은퇴했다. 읽는 코드가 없었고
(`news_reaction`은 이름을 지정해야만 돌려주는 opt-in 범주였다) 마지막 쓰기는 2026-12-03이었다. 다시 만들려면
새 결정이 필요하다.

- **제거됨**: `app/services/benzinga_news_quantified/`, `scripts/ingest_benzinga_news_quantified.py`,
  `deploy/dagu/at-benzinga-news-quantified/`(미등록 사본)와 각 테스트·픽스처.
- **데이터**: 마이그레이션 `20261210_hk8657_news_rxn_purge`가 `category='news_reaction'`인
  `market_event_revisions`(append-only 행 트리거는 배치마다 한 `DO` 블록 안에서만 껐다 켠다)·`market_event_values`·
  `market_events`·`market_event_ingestion_partitions` 행을 id 창 단위 자동커밋 배치로 지운다. 다른 범주·출처는
  고르지 않는다. 범주의 출처·시장이 `benzinga`/`us`가 아니거나 `market_event_sources`(append-only, cascade 없음)가
  그 이벤트를 가리키면 아무것도 지우지 않고 거부한다. downgrade는 경고만 남기는 no-op이며 지운 행은 복구하지 않는다.
- **유지됨**: opt-in 분리 장치(`taxonomy.OPT_IN_CATEGORIES`와 그것을 읽는 리더들 — `MarketEventsQueryService`,
  freshness·coverage, retro/v1 `retro_symbol_events`·`data_gaps`, spike attribution, 수집 범위 읽기)는 그대로다.
  `news_reaction` 범주 이름도 `taxonomy.CATEGORIES`에 남겨 두므로 이 범주 행이 다시 생기면 같은 규칙으로 가려진다.
  `us_mover_causes`는 이 범주를 읽지 않는다.
- 공간은 `VACUUM`으로 재사용되며 파일을 줄이려면 `VACUUM FULL`/`pg_repack`이 필요하다.

### 공식 이벤트 공통 형식 v2 (hk 6406, 설계 §2)

| §2 필드 | 저장 위치 | 조치 |
|---|---|---|
| `event_ref` | `market_events.event_uuid` | UUID 바이트의 SHA-256 앞 20자에 `evt-`를 붙여 파생 |
| `source`, `source_event_id`, `source_url`, `market`, `status` | `market_events` 동명 열 | 기존 값과 어휘 사용 |
| `event_type` | `market_events.category` | 원천별 기존 카테고리 사용 |
| `symbols[]` | `market_events.symbols`, 레거시 `symbol` | 복수 심볼은 새 배열, 빈 배열은 시장 전체, NULL은 미기록 |
| `instrument_type` | `market_events.instrument_type` | `equity_kr/equity_us/crypto/index/fx` |
| `relevance`, `relevance_state`, `relevance_basis` | `market_events` 동명 열 | 각각 `direct/sector/market`, `known/unknown`, `recorded/inferred`. 판단할 수 없으면 `unknown` |
| `published_at`, `published_offset`, `published_precision` | `market_events` 동명 열 및 `published_date` | 발표 순간은 UTC, 오프셋은 원천 표기. 날짜만 있으면 `published_date`와 `date`를 저장한다. `datetime`, `minute`, `second`는 시간대가 있는 순간을 저장한다. `datetime`은 원천 시각의 분·초 정밀도가 미기록인 경우다 |
| 기존 릴리스/공급자 증거 | `release_time_utc/local`, `source_timezone`, `provider_created_at`, `provider_updated_at`, `provider_created_raw`, `provider_updated_raw` | 레거시 일정 시각·공급자 추적에 사용. 실제 발표가 확인된 경우에만 새 발표 열을 채운다 |
| `first_received_at` | hk 6513의 `market_events.first_received_at` | 최초 삽입 시 서버가 관측한 시각. `fetched_at`은 최신 수집 시각 |
| `revised_at`, `effective_at` | `market_events` 동명 열 | 원천이 알린 수정 시각·효력 시작 시각. 공급자의 레코드 갱신 시각은 `provider_updated_at`에 보존 |
| `group_key`, `redistributable`, `backfilled` | `market_events` 동명 열 | 호출자가 증거를 바탕으로 명시. `backfilled`와 실제 최초 관측 시각은 최초 삽입에서 기록 |
| provenance | `market_event_sources` | `event_id`, 원천 ID/링크, 발표 시각 튜플, 최초 관측·수정 시각, `raw_hash` |
| 개정 `event_id`, `seq`, `known_at` | `market_event_revisions`의 기존 원천·카테고리·시장·원천 ID 조인 키, `revision_seq`, `observed_at` | repository에서 기존 판본 순번과 관측 시각 재사용 |
| 개정 `changed_fields`, `source_revision_id` | `market_event_revisions` 동명 새 열 | 호출자가 파생 필드와 원천 개정 ID를 주고 append한다. 파생 필드와 원문 스냅숏을 동시에 받지 않는다 |
| 수집 결과 | 기존 분할 `status`, `event_count`, `last_error` | `succeeded`는 건수에 따라 `stored` 또는 `no_notice`, `pending/running/partial`은 `incomplete`, `failed`는 `failed`. 저장을 거치지 않는 라이브 읽기는 후속 reader의 `read_ok_not_stored` 응답 상태 |

발표 시각은 정밀도가 같거나 높을 때 튜플 전체를 갱신한다. 기존 행의 메타데이터는 소급 채우지 않는다.
`append_source`는 원천 ID별로 최초 관측만 삽입하며 `UPDATE/DELETE/TRUNCATE`는 DB에서 거부한다.
원천에서 ID를 제공하지 않으면 채택할 수집기가 canonical URL 해시 규칙을 적용한다.
개정 호출자는 수정 증거와 최신 판본 여부를 판단하고 `append_revision`이 성공한 뒤 같은 트랜잭션에서 현재 행을 갱신한다.
동시 개정은 기존 순번 충돌 처리 규칙을 따른다.
v2 수집기는 실패 시 `failure_code`에 `http_4xx/http_5xx/timeout/transport/bad_response/unparseable/quota` 중 하나를 전달한다. 기존 수집기의 오류 필드는 그대로 읽힌다.

현재 행의 `(source, category, market, source_event_id)` 키와 repository의 `ON CONFLICT` 대상은 유지한다.
`UNIQUE(source, source_event_id)`는 새 provenance 테이블에 적용한다.
현재 행의 키 전환은 원천별 전환 티켓으로 미룬다. DART hk 6408부터 다음 사항을 확인한다.

- 원천별 ID 범위와 재분류 시 동작, 기존 중복을 확인한다. 충돌이 남으면 중단하고 행을 자동으로 삭제하거나 병합하지 않는다.
- 해당 원천의 수집기·재시도·백필을 새 키에 맞춰 전환하고 구버전 쓰기 종료 시점을 조율한다.
- 기존 값과 개정 이력·provenance 연결을 보존하고, 원천 ID가 없는 자연키 경로 및 기존 reader 응답을 검증한다.
- 원천별 전환 전에 보관 정리 정책을 점검한다. provenance가 참조하는 현재 행은 FK가 삭제를 거부한다.

### 공식 이벤트 운영 — Dagu 사본·한정 보충 요청·수집 범위 읽기 (hk 6409, 설계 6400 §3)

런타임 수집 경로는 바꾸지 않는다. 주문·계좌·원장·승인 접근 0, 스케줄러 등록 0.

**Dagu 사본** `deploy/dagu/at-official-events/` (미등록, 하드룰 6 — `deploy/dagu/**` 는 `deploy_approval` 대상):
`official-events-kr-0700`(DART `[어제, 오늘]` 07:00 KST)·`official-events-kr-1830`(DART `[오늘]` 18:30 KST)·
`official-events-us`(07:30 KST, finnhub 실적 `[-7일, +60일]` + `scripts.collect_sec_edgar` — 티커는 dotenv
`AT_OFFICIAL_EVENTS_SEC_SYMBOLS`, 비면 step 실패)·`official-events-crypto`(06:30 KST `scripts.collect_crypto_notices --commit`;
유의 상태 스냅숏은 기존 `at-batch2-upbit-symbol-universe` 가 만들며 여기서 다시 돌리지 않는다). 🔴 US 의 finnhub
step 은 `--force` 다: 없으면 한 번 `succeeded` 가 된 날(0건인 미래 날짜 포함)을 건너뛰어 뒤의 발표·실적 값이 저장되지
않는다(창 전체를 Finnhub 한 번 호출로 읽는다). 겹치는 `at-batch1-dart-*`·
`at-batch1-market-events-daily`·`at-crypto-notices` 사본과 함께 등록하지 않는다. 정적 검사
`tests/scripts/test_dagu_official_events_dags.py`(실제 수집 CLI `parse_args` 로 명령 해석).

**한정 보충 요청** `scripts/request_market_event_backfill.py`(수동, 기본 드라이런 = DB 연결 없음, `--commit` 기록,
`--commit --run` 기록 후 1회 실행) + `review.market_event_backfill_requests`.

- **닫힌 원천**: `dart`(kr)·`finnhub`(us) → `scripts.ingest_market_events`, `sec`(us, 티커 1..20) →
  `scripts.collect_sec_edgar --commit`, `benzinga`(us, `--category` 하나, short_interest 는 티커 필수) →
  `scripts.ingest_benzinga_calendars --commit`. 요청 창은 그대로 CLI 인자가 되며 새 fetch·쓰기 경로는 없다.
  `--force` 는 넘기지 않으므로 이미 `succeeded` 인 finnhub·benzinga 파티션은 다시 받지 않는다.
- **거부 사유는 닫힌 목록** `policy.REFUSAL_CODES` 이며 목록 밖 코드는 만들 수 없다.
- 🔴 **날짜 창이 없는 수집기는 거부한다**: `naver_disclosure`·`upbit_notice`·`bithumb_notice` 는 제공자의 최신 목록을
  읽고 저장된 ID/시각에서 멈추므로 과거 창을 채울 수 없다(`source_has_no_date_window`). `company_ir` 는 수집기가 없다
  (`unsupported_source`). 창을 조용히 무시하는 요청을 만들지 마라.
- **범위**: `from <= to`, `to <= 시장 현지 오늘`(kr=KST, us=ET), 최대 31일(양끝 포함). benzinga 는 카테고리의
  `lookback_days` 를 수집 일수에 더해 같은 상한을 적용한다. 부분 실행·절단 없음.
- **중복**: `request_hash = sha256(source, market, category, 정렬된 symbols, from, to, reason_code)`. 사유 문장과 요청자는
  해시에 들어가지 않는다. `reason_code` 는 닫힌 목록(`gap_fill`·`collection_failure`·`correction_recheck`·`new_symbol`·
  `retry_after_failure`·`verification`). 같은 요청 재실행은 `duplicate` 이고 행이 늘지 않는다.
- **쿼터**: 원천별 UTC 일 요청 1건(`requested`)과 실행 1건(`started`). 요청 시점과 실행 시점 양쪽에서, 원천별
  `pg_advisory_xact_lock` 아래 DB 시계로 판정한다. `--commit --run` 의 요청 행과 실행 claim 은 한 트랜잭션이므로
  거부는 아무것도 쓰지 않는다. 종료 코드 2 = 쓰기 0 거부, 1 = 수집 CLI 실패.
- **실행 상태**: 같은 행을 갱신하지 않고 `(request_hash, state)` 유일 행을 더한다 — `requested` → `started`(수집 시작
  **전** 커밋) → `done`(exit 0) 또는 `failed`(`exit_nonzero`·`timeout`·`spawn_failed`). 각 행의 `reason`·`requested_by` 는
  그 행을 쓴 호출의 값이다. `done` 은 수집 CLI 의 종료 코드일
  뿐 범위 완결의 증거가 아니다(아래 collection 으로 확인). 중단돼 `started` 로 남은 요청은 다시 실행하지 않으며
  (`run_unresolved`), 결과가 있는 요청도 다시 실행하지 않는다(`already_run`) — 새 `reason_code` 로 새 요청을 낸다.
  수집 게이트가 닫혀 있으면(`SEC_EDGAR_USER_AGENT` 빈 값, `BENZINGA_CALENDARS_ENABLED` off) `--run` 은 기록 전에
  `producer_gate_closed` 로 거부한다.
- **저장**: append-only — UPDATE·DELETE·TRUNCATE 를 모든 역할에 트리거가 거부하고, `at_app` 은 조건부
  SELECT·INSERT(+시퀀스) 만, downgrade 는 행이 있으면 거부(`20261128_hk6409_backfill_req`). 유일 writer
  `app/services/market_events/backfill/store.py`.
- 🔴 **누구도 수집을 깨우지 않는다**: 이 패키지를 import 하거나 CLI 를 부르는 `app/` 모듈·router·MCP·retro/v1(Factortrail)·
  task·workflow·DAG 는 없어야 한다(`tests/services/market_events/test_backfill_static_guard.py`). 요청 행은 작업을 깨우지 않는다.

**수집 범위·결측 사유 읽기** `app/services/market_events/collection.py` — 설계 §3.3 투영의 단일 정본이며 retro/v1
`retro_symbol_events` 의 `collection` 블록이 같은 함수를 쓴다(응답 불변). 기대일은 `expected_sources.EXPECTED_SOURCES`
의 `(source, category, market)` 와 그 시장 거래소 달력으로만 정한다(휴장·주말은 결측이 아니고, 분류 불가 날짜는
`calendar_unknown`). 증명된 0건의 cutover 와 범위 한정 원천(`sec` 의 `pending` 은 gap 아님, `scoped_collection`)
규칙(hk 7093)도 이 함수에 있고, retro 는 자기 모듈의 상수를 인자로 넘긴다. 운영자 읽기는 `request_market_event_backfill.py --show-collection --market kr|us|crypto
--from-date … --to-date …`(`REPEATABLE READ READ ONLY`, 8초 timeout)이며 KR=`dart`·`naver_disclosure`, US=`finnhub`·`sec`·
`benzinga`, crypto=`upbit_notice`·`bithumb_notice` 를 본다. 읽기 창은 최대 366일(양끝 포함)이며 넘으면 `window_too_long` 으로 DB 접근 전에 거부한다. 읽기 실패·상한 초과는
`null` 이며 빈 gap 목록이 아니다(실패는 `status=unknown`, 사유 `upstream_error`, 종료 코드 1).

### Research Reports Integration (ROB-140)

브로커 리서치 리포트 (Naver Research / KIS Research 등) `research-reports.v1` 페이로드의 thin ingest/read-layer 통합.

- **모델**: `app/models/research_reports.py` — `ResearchReport`, `ResearchReportIngestionRun`
- **스키마**: `app/schemas/research_reports.py` — `ResearchReportIngestionRequest`, `ResearchReportCitation`, copyright 가드
- **서비스**: `app/services/research_reports/` — `repository`, `ingestion`, `query_service`
- **라우터**: `app/routers/research_reports.py` — GET `/trading/api/research-reports/recent`
- **CLI**: `scripts/ingest_research_reports.py` — `--file path/to/payload.json [--dry-run]`
- **런북**: `docs/runbooks/research-reports-integration.md`

**안전 경계**: 풀 PDF 본문 / 전체 추출 텍스트는 스키마 단계에서 거부 (`full_text_exported`/`pdf_body_excluded=true` 페이로드는 reject). `summary_text` 1000자, `detail.excerpt` 500자로 트렁케이트. 모든 DB 쓰기는 `ResearchReportsRepository` 경유. 브로커/주문/감시 mutation 없음.

**네이버 리서치 공개 JSON 수집 (hk 6681)**: `app/services/research_reports/naver_client.py`는 `https://stock.naver.com/api/stockSecurity/researches/v2`의 `market`·`company`·`industry`·`invest`·`economy` 목록, `/{category}/{nid}` 상세, `/company/by-items`만 읽는다. `httpx` timeout, redirect 거부, 고정 User-Agent, 요청 간 최소 0.5초 간격 및 응답 shape 검증을 적용한다. API 목록의 `index`는 0부터 시작하는 페이지 번호이며 `page`를 사용하지 않는다. `content` HTML은 텍스트로 바꿔 `summary_text` 1000자·`detail.excerpt` 500자로 제한한다. PDF는 상세의 `attachUrl`·`attachName` 참조만 보존하며 내려받거나 본문을 읽지 않는다. 상세 응답은 2026-11-27 기준 `researchContent` 래퍼 없이 객체 자체(flat)다. `nid`가 있는 객체만 받고, 옛 `researchContent` 래퍼는 호환으로만 받는다. `nid` 불일치·객체가 아닌 본문·`nid` 없는 본문은 오류이며, 목표가·의견이 없는 카테고리(industry·market·invest·economy)는 `NULL`이고 0으로 채우지 않는다(`tests/fixtures/naver_research/2026-11-27/`).

`app/services/research_reports/naver_collector.py`는 카테고리마다 페이지 0부터 읽어 이미 저장된 `source_report_id`(NID)를 만나면 기본 incremental 폴링을 멈춘다. 한 항목의 코드·날짜·가격·PDF 참조 매핑 오류는 `<category>:<nid>` 오류로 기록하고 그 항목만 건너뛰며, 목록이나 상세 요청 실패는 해당 카테고리 전체를 버린다. 다섯 카테고리는 독립 실행되어 한 카테고리 실패를 기록하고 나머지는 계속 수집한다. NID는 `source_report_id`와 dedup key에 보존한다. `writeDate`는 `published_at_text`에 `YYYY-MM-DD` 정밀도로만 기록하고 `published_at` 시각은 만들지 않는다. 목표주가는 정확한 decimal 문자열로 심볼 후보 메타데이터에 기록하고(종목 코드가 없는 보고서는 허용된 report detail metadata에 둔다), 값이 없으면 NULL과 `not_provided` 사유를 보존한다. `scripts.ingest_naver_research --rescan-pages N`은 각 카테고리의 페이지 0부터 N-1까지 알려진 NID에서 멈추지 않고 읽으며 알려진 NID의 상세는 요청하지 않는다. 첫 수신 시각 전용 열은 현재 모델에 없으며 이 작업에서 추가하지 않는다.

수동 실행은 `python -m scripts.ingest_naver_research --dry-run`(DB 세션 없이 미리보기) 또는 `--commit`(기존 ingestion service 경유)이다. `deploy/dagu/at-naver-research/at-naver-research.yaml`은 07:00–20:00 KST 30분 간격 실행을 기술한 미등록 복사본이다. 스케줄러 연결은 없다.

### TradingView 배당수익률·암호화폐 시가총액 필드 (hk 7205)

tvscreener 0.8.2는 `StockField.DIVIDEND_YIELD_FORWARD`, `CryptoField.MARKET_CAP`, `CryptoField.VALUE_TRADED`를 deprecated("TradingView returns no data")로 표시한다. 이 셋은 더 이상 요청하지 않는다. 2026-11-29 로컬 읽기 전용 라이브 프로브 기록: `tests/fixtures/tvscreener/hk7205_live_probe_2026-11-29.json`.

- **KR 배당수익률**: 쓰는 필드는 `StockField.DIVIDENDS_YIELD_CURRENT`(wire `dividends_yield_current`, 프레임 열 `dividend_yield_current`)다. 4000행 중 2680개가 값을 가졌다. `DIVIDEND_YIELD_FORWARD`는 4000행 중 0개였다. 요청 열은 KR 펀더멘털 스냅샷 작성기(`invest_kr_fundamentals_snapshots/provider.py`)와 라이브 KR 스크리너(`screening/kr.py`)에서 같다. **단위는 퍼센트다**(0.94 = 0.94%). 스냅샷 작성기는 퍼센트 값을 그대로 저장하고 읽는 쪽이 비율로 바꿔 비교한다(`kr_fundamentals_tv_screener`). 라이브 KR 스크리너 항목(`screening/kr.py`)과 라이브 US 스크리너 항목(`screening/us.py`)은 임계값·업종 보충값과 같은 **비율**로 바꿔 저장한다(`_percent_to_ratio`, `/100`, 변환은 어댑터에서 한 번만). 그렇지 않으면 `min_dividend_yield=3`(3%)이 0.03%짜리 종목까지 통과시킨다. US 서버측 where 절은 퍼센트 필드를 `min_dividend_yield_normalized * 100`(3%면 `3.0`)과 비교한다. 값이 없는 행은 NULL이다. 0으로 채우지 않는다.
- **암호화폐 시가총액**: 페어 단위 `CryptoField.MARKET_CAP`은 빈 값이고, 업비트 페어에 대한 `MARKET_CAPITALIZATION`도 300행 중 7개만 채워진다. 코인 단위 값은 `CoinScreener`의 `CoinField.MARKET_CAP_CALC`(2000행 중 1958개; 거래대금 상위 200개 중 200개)에서 온다. 작성기는 이 값을 업비트 KRW 마켓의 기초 티커(예: `KRW-XRP` → `XRP`)와 `<BASE>USD` 코인 행을 매칭해 붙인다. 이 매칭은 추론이다. 같은 기초 티커가 둘이면 `TOTAL_VALUE_TRADED` 내림차순에서 먼저 나온 행을 쓴다. 코인 유니버스(상위 2000개)에 없거나 코인 스크리너를 읽지 못하면 `market_cap=NULL`과 사유(`coin_not_in_tradingview_coin_universe` 또는 `coin_market_cap_unavailable`)를 남긴다. 0을 쓰지 않는다. CoinScreener 값은 USD다(`_fetch_coin_market_caps`는 환율을 읽지 않는다). **저장 단위는 표면마다 다르다**: ① 스냅샷 행(`pure_market_snapshot=True`)의 `market_cap`은 **USD**다. /invest `$` 표시(`_format_market_cap`)가 그렇게 읽고, 스냅샷 경로는 환율을 읽지 않는다. ② 대화형 스크리너(`pure_market_snapshot=False`)의 `market_cap`은 **KRW**다. 화면당 한 번 읽은 USD/KRW 실시간 중간가(`get_usd_krw_rate_details`)를 곱한 값이며(`_coin_market_caps_for_surface`), CoinGecko KRW 병합이 이긴다. 환율을 얻지 못하면 `coin_market_cap_fx_unavailable`로 NULL을 남기며, USD 값을 KRW 필드로 내보내지 않는다. 코인 시가총액 자체가 없으면 `coin_market_cap_unavailable`(CoinScreener를 읽지 못했거나 이름·유효 값 없는 프레임) 또는 `coin_not_in_tradingview_coin_universe`다.
- **암호화폐 거래대금·정렬**: `VALUE_TRADED`는 요청하지 않는다. 거래대금은 기존처럼 업비트 시세 `acc_trade_price_24h`다. TradingView 정렬 키는 `VOLUME_24H_IN_USD`(300행 중 300개)다. `sort_by`가 `market_cap`이면 TradingView 쪽은 24시간 USD 거래량 상위 `limit×5`행을 받고, 그 안에서 코인 시가총액으로 파이썬 정렬한다. 거래량 상위 바깥의 시가총액 상위 코인은 이 정렬에 들어오지 않는다.
- **판독 공백 (데이터 공백 ≠ 실패)**: 배당 조건(`min_dividend_yield`)을 가진 KR 프리셋이 값이 전혀 없는 파티션을 읽으면 빈 성공 대신 `DIVIDEND_YIELD_DATA_GAP_WARNING`을 낸다(`kr_fundamentals_tv_screener.dividend_yield_gap_warnings`). 부분적으로 값이 있으면 행별 거절만 하고 경고는 없다. 암호화폐 스냅샷 읽기에서 서비스된 모든 행의 시가총액이 없으면 `CRYPTO_MARKET_CAP_DATA_GAP_WARNING`을 낸다(`screener_service.crypto_market_cap_gap_warnings`). 임계값과 게이트는 바뀌지 않는다.
- **기존 행과 다음 빌드**: 기존 스냅샷 행은 다시 쓰지 않는다. 다음 예약 빌드가 새 행을 채운다: KR은 `deploy/dagu/at-batch/at-batch1-kr-fundamentals.yaml`, 암호화폐는 `deploy/dagu/at-batch/at-batch1-crypto-screener.yaml`(등록 상태는 각 DAG 헤더를 따른다; 이 PR은 등록을 바꾸지 않는다). 과거 파티션은 백필하지 않는다.
- **범위 밖**: 새 소비자, 다른 tvscreener 기능, 과거 파티션 백필, 데이터 삭제.

### Invest Screener US Activation (ROB-204)

US `consecutive_gainers` 스크리너는 `invest_screener_snapshots`를 통해 스냅샷 기반 결과를 제공합니다. 첫 번째 US 프로덕션 write는 다음을 요구합니다:

- **additive 컬럼**: `us_symbol_universe.is_common_stock` (nullable Boolean, alembic: `1a2b3c4d5e6f`)
- **분류 CLI**: `scripts/sync_us_common_stock_flags.py` — NASDAQ Trader 파일 기반, dry-run 기본값
- **bounded commit**: `scripts/build_invest_screener_snapshots.py --market us --all --common-stocks-only --commit` (dry-run 증거 + 리뷰어 승인 후에만)
- **user-facing warning**: `app/services/invest_view_model/screener_service.py` — `dataState ∈ {"missing", "stale"}`이면 `"미국 스크리너 데이터 준비중 — 일부 결과만 표시됩니다."` 경고 추가
- **프론트엔드 chip**: `frontend/invest/src/desktop/screener/ScreenerFreshnessLine.tsx` — non-fresh `dataState`에 freshness chip 렌더링
- **Prefect flow**: `app/flows/invest_screener_snapshots_us_flow.py` — `INVEST_SCREENER_SNAPSHOTS_COMMIT_ENABLED` 환경 변수로 게이트 (기본 `False` → dry-run). **배포 등록은 이 PR에 포함되지 않음.**

**운영 활성화 절차**: `docs/runbooks/invest-screener-snapshots.md` §7 (US 활성화) 및 §8 (Prefect 배포, 연기됨) 참고.

**안전 경계**: TaskIQ 반복 스케줄 없음. 브로커/주문/감시 mutation 없음. DB write는 `InvestScreenerSnapshotsRepository.upsert`만 허용.

### Screener pick log (prospective bakeoff)

13. **screener pick log**: `buy_candidate_fanout` 안에서 쓰지 마라 (no-write
    계약). 관측 레코더는 바깥, `SCREENER_PICK_LOG_ENABLED` 기본 false,
    fail-open, 스케줄러 금지. 가격은 exact decimal 문자열. #884부터
    `collection_version="funnel-a1"` 아래 A-record는 채택 여부와 무관하게
    고려된 소스 후보 전수를 기록하고(admission+reason 포함) 과거 행은
    소급 채우지 않는다.

`discover_buy_candidates_fanout` itself still performs no writes. When
`SCREENER_PICK_LOG_ENABLED=true` (default false), an outer observer in
`buy_candidate_fanout_registration` records to `review.screener_pick_log`.
Fail-open. Prices are exact decimal text, never
float. Additive migration only — the design session runs `alembic upgrade head`.
No scheduler. Not a policy/weight input.

The outer wrapper creates one `call_id` per fanout invocation and passes it to
the recorder. It returns that value as the optional top-level
`pick_log_call_id` only when the gate is enabled, at least one row is written,
and the write succeeds. The key is omitted when logging is disabled, there are
no rows, or the write fails. The discovery implementation remains write-free.

fanout 바깥 wrapper는 호출마다 `call_id`를 하나 만들고 recorder에 전달한다.
기록 게이트가 켜져 있고 행을 하나 이상 성공적으로 쓴 경우에만 같은 값을
최상위 선택 키 `pick_log_call_id`로 반환한다. 기록이 꺼져 있거나 행이 없거나
쓰기에 실패하면 이 키를 생략한다. 후보 발굴 구현은 계속 쓰기를 하지 않는다.

Since task #884 (`collection_version="funnel-a1"`) the log is a full A-record:
one row per (call, source, symbol) for every source top-10 row that entered
the bounded slice — admitted or not — carrying `family`, `rank` (ordinal in
the source emission), `admission` ∈ `admitted | not_admitted |
dropped_preselection`, `admission_reason`, `selection_seq`, `source_status`,
`data_asof`, `fetched_at`, `raw_row`, `gate_features` (conditional funnel
features for revalidated candidates), and `call_context` (policy stamp,
selection method, per-source call statuses). Pre-884 rows keep NULL
`collection_version`; they are never backfilled. Full-analysis admission is
per-source-family round-robin (declared family order, one new symbol per
family per round, empty families yield) so a dominant family cannot take the
whole 10-slot pool.

**`screen_stocks`·`screen_stocks_snapshot` 관측 기록 (hk 5622, `collection_version="screener-tools-v1"`)**:
KR/US 라이브 세션은 fanout이 아니라 이 두 도구로 후보를 본다(fanout은 H1/H3 파일럿 프롬프트뿐이라 파일럿이
멈춘 10/30 이후 로그가 비었다). 그래서 두 도구가 돌려준 후보도 같은 바깥 관측자 패턴으로
`review.screener_pick_log`에 기록한다 — `app/services/screener_tool_pick_log.py`, 호출은 MCP 등록 계층
`analysis_registration.py` 한 곳뿐이다(`test_only_the_registration_layer_wires_the_observer`).
🔴 `screen_stocks_impl`·`screen_stocks_snapshot_impl`·`screen_stocks_enrich_impl`·`buy_candidate_fanout`은 계속 쓰기가 없다 —
`screen_stocks_impl`은 fanout과 웹 스크리너가 재사용하므로 impl 안에서 기록하면 하드룰 13이 깨진다.
`SCREENER_PICK_LOG_ENABLED` 기본 false, fail-open(기록 예외는 도구 출력을 바꾸지 않는다), 스케줄러 금지, 과거 소급 없음.
- **행**: 반환된 후보마다 1행(`admission='admitted'`, `admission_reason='returned_to_session'`, `selection_seq` = 반환 목록 안 1-based 위치(offset 포함),
  `rank` = `screen_stocks`는 반환 순서, snapshot은 도구의 rank — 다중 preset 병합 행은 첫 매칭 preset에만 rank가 있고 나머지 preset 행은 null).
  도구 자신이 이미 아는 제거는 `not_admitted` + 닫힌 사유: `halted_suspect`(screen_stocks, `meta.halted_suspect_excluded`),
  `exclude_symbols`·`exclude_watched`·`below_min_market_cap`·`market_cap_missing`·`above_max_market_cap`·`invalid_market_cap_bound`(snapshot; `exclude_held`는
  snapshot이 fail-closed로 거부하므로 행이 생기지 않는다). `invalid_market_cap_bound`(hk 5763)는 `min_market_cap`/`max_market_cap_eok`가 NaN 또는 무한대일 때 그 경계로 빠진 행의 사유다. 비교가 정의되지 않으므로 `below_min_market_cap`/`above_max_market_cap`으로 표시하지 않는다. 페이지 내용은 바뀌지 않는다. 반환 페이지 밖의 행은 세션이 보지 못했으므로 기록하지 않는다(`call_context.pagination`에 총수만).
  `screen_stocks_enrich`의 만성 실패 제외·`isHeld`는 이 변경 범위 밖이며 enrich는 기록하지 않는다. 시장은 kr/us만 기록한다(kospi/kosdaq/konex/all → kr, crypto 미기록).
- **source**: `screen_stocks` / `screen_stocks_snapshot:<preset>`(다중 preset 스윕에서도 (call, source, symbol) 유일키 유지). `family`는 `screen_stocks_live`/`screener_snapshot`.
  US 심볼은 DB 형식(`BRK.B`, `app/core/symbol.py`)으로 저장해 `decision_evidence`의 candidate ref(`call_id`+정규 심볼)가 그대로 해석된다.
- **가격**: 정확한 decimal 문자열. `screen_stocks`는 도구의 `price` 필드(float는 `Decimal(str())`), snapshot은 `priceLabel`("75,000원", "$12.30")을
  파싱한 값이라 라벨 정밀도다(`call_context.price_basis`). 해석 불가·비유한 값은 null이다.
- **source_status/data_asof**: 기록 행은 모두 `ok`다 — snapshot 자체의 fresh/partial/stale 판정은 컬럼 어휘에 대응이 없어 `call_context.freshness.<preset>`에 둔다.
  `data_asof`는 snapshot은 snapshotDate(없으면 computedAt), `screen_stocks`는 응답 timestamp다. 원 행은 JSONB-safe(NaN/Inf→null)로 `raw_row`에 둔다.
  마이그레이션은 없다(기존 컬럼·CHECK로 모두 표현된다).
- **call id**: 도구 호출마다 `call_id` 하나. 게이트가 켜져 있고 행을 하나 이상 썼을 때만 응답 최상위에 선택 키 `pick_log_call_id`가 붙는다
  (꺼짐·0행·오류 응답·기록 실패는 키 생략, 출력은 바이트 동일). 세션은 이를 `decision_evidence` 후보 ref로 인용한다.
  🔴 `decision_evidence`는 후보 ref 없는 같은 KST 날짜 매수 place에서 `admitted` 행을 `inference`로 연결하므로, 세션이 반환받은 후보는 이제 그 추론 대상이 된다.
- **스냅샷 provenance**: 병합 행의 표시 가격은 첫 매칭 preset의 것이므로, 그 가격을 싣는 모든 행의 `data_asof`/`fetched_at`도 첫 매칭 preset 기준이다
  (`source_params.price_provenance_preset`). 행 자신의 preset freshness는 `source_params.matched_preset_freshness`에 따로 둔다.
- **쓰기 예산**: 기록은 `WRITE_TIMEOUT_SECONDS`(10초)로 제한된다 — MCP 도구 데드라인(120초) 안에서 이미 성공한 스크리닝을 DB 지연이 잡아먹지 못한다. 도구 호출 안에서는(hk 5763) 기록 예산이 `min(10초, 남은 도구 데드라인 − 2초)`로 줄어든다. 남은 예산이 1초 미만이면 기록을 시작하지 않고 태그 없는 결과를 그대로 반환한다. 남은 데드라인은 `app/core/tool_deadline.py`가 `ToolTimeoutMiddleware`의 호출별 데드라인에서 읽으며, 도구 호출 밖(데드라인 없음)에서는 기존 10초다. 호출자 취소는 그대로 전파된다.
  초과하면 태그 없는 원 응답을 돌려주고, 호출자 취소는 그대로 전파된다. `raw_row`/`gate_features`/`call_context`는 `JSONB(none_as_null=True)`라
  파이썬 None이 JSON `null`이 아니라 SQL NULL로 저장된다(`*_object` CHECK는 SQL NULL 또는 객체만 허용).
- **fanout 규칙은 그대로**: `funnel-a1` A-record(소스 top-10 전수·admission·`dropped_preselection`)는 `discover_buy_candidates_fanout` 전용이고 이 두 도구는 위 규칙을 따른다.
- 테스트: `tests/services/screener_pick_log/test_screener_tool_pick_log.py`(순수·fail-open·게이트 off 동일성·등록 배선·경계), `..._db.py`(CI DB 왕복).

### screen_stocks_snapshot / screen_stocks_enrich MCP 도구 분리 (ROB-1309)

Sentry 실측(p50 38.11s / p95 54.73s, 호출당 ~214 HTTP call, 120s 예산 내 타임아웃 8건)에서
`screen_stocks_snapshot`이 기본 경로에서 매 호출마다 섹터 lazy-fill + 애널리스트 컨센서스 +
실시간가 fetch를 무조건 수행하던 것이 원인으로 확인되어, 두 도구로 분리했습니다.

| | `screen_stocks_snapshot` (기존 이름, 계약 변경) | `screen_stocks_enrich` (신규) |
|---|---|---|
| 기본 동작 | **DB-only** — `invest_screener_snapshots`/`invest_crypto_screener_snapshots` 읽기 + 필터/페이지네이션만 | 동일 preset/filter/pagination 파이프라인 실행 후 라이브 enrichment |
| HTTP 호출 | **0회** (KR/US/crypto 전부) — 섹터 lazy-fill 없음, 애널리스트 컨센서스 fetch 없음, quoteSummary/timeseries/crumb 없음, 실시간가 fetch 없음 | 심볼당 섹터(KR Naver/US yfinance) + 애널리스트 컨센서스(KR/US 둘 다 Redis 캐시-어사이드, 아래 참고) + 실시간가 fetch |
| `min_analyst_count`/`min_analyst_buy_count` | **거부** — `{"error": ..., "redirectTool": "screen_stocks_enrich"}` fail-closed (무시하거나 네트워크 호출하지 않음) | 지원 — 페이지네이션 전에 컨센서스 COUNT를 해석해 필터링 |
| 응답의 `analysisContext`/`analystLabel` | 없음 | 있음 (`enrich_snapshot_page` 결과) |
| write 부작용 | 없음 — `screen_stocks_snapshot`은 KIS-live holdings lookup을 포함해 어떤 external HTTP call도 만들지 않는다(ROB-1309 회귀수정: `isHeld`는 항상 `false`, `exclude_held`는 `screen_stocks_enrich`로 fail-closed redirect) | 섹터 lazy-fill이 기존 `symbol_sectors_service`(ROB-512) 경로로 씀. KIS-live 보유종목 조회 1회(`isHeld`/`exclude_held` 표시용, ROB-1309 이전부터 존재하던 bounded call)도 이제 이 도구에서만 수행됨. `invest_screener_snapshots` 자체에 대한 쓰기는 없음(그 테이블의 유일한 writer는 여전히 `InvestScreenerSnapshotsRepository.upsert`이며, 오프라인 스냅샷 빌더/flow 전용 — 이 두 MCP 도구 어느 쪽도 호출하지 않음) |
| 음성 캐시 | 해당 없음 | 있음 — `app/services/invest_view_model/enrichment_negative_cache.py` (재시도 차단 TTL 30분 + 실패 이력/카운트 보존 TTL 24시간 분리, 에러 분류, 연속 실패 카운트). 실패/스킵은 `meta.enrichment_excluded`에 항상 명시적으로 보고(조용히 사라지지 않음). **연속 3회 이상 실패한 chronic 후보는 그 호출의 `results`에서는 제외되고 `meta.chronic_failure_candidates`에 별도로 non-silent 보고된다** — "절대 제거 안 됨"이 아니라 "제거는 항상 명시적으로 보고되고, 두 TTL 중 어느 쪽이든 경과하거나 성공 시 자동 회복되어 영구 은닉이 불가능"이 정확한 계약이다. **유니버스 mutation은 의도적으로 구현하지 않음** — 아래 "negative cache = universe cleanup 범위" 참고 |
| 공유 로직 | `app/mcp_server/tooling/screener_snapshot_tool.py::_build_snapshot_page` → `build_screener_results(..., snapshot_only=True)` (DB-only 빌드/필터/페이지네이션; 스냅샷이 없거나/stale이거나 스냅샷 분기 자체가 없는 preset/market 조합은 generic `ScreenerService.list_screening`으로 fall-through하지 않고 빈 결과 + 명시적 warning으로 fail-closed) | 동일 `_build_snapshot_page`를 `snapshot_only=False`(기본값)로 재사용 — snapshot이 없는 일부 preset(예: `consecutive_gainers`/`growth_expectation`(US)/`crypto_high_volume` 파티션 미적재)에 한해 live discovery로 fall-through하는 pre-existing 동작을 유지한다. live fallback은 오직 이 explicit 도구를 통해서만 노출된다 |

**구현**: `app/mcp_server/tooling/screener_snapshot_tool.py`(DB-only 도구 + 공유 빌더),
`app/mcp_server/tooling/screener_enrich_tool.py`(신규 enrichment 도구),
`app/services/invest_view_model/enrichment_negative_cache.py`(신규 음성 캐시).

**US 애널리스트 컨센서스 캐시(ROB-1309 완결)**: `analyst_consensus_cache.py`는 이제 KR(Naver, KST-date
bucket)뿐 아니라 US(yfinance, `analyze_cache.PROVIDER_YFINANCE` US/Eastern-date bucket)도 동일한
Redis cache-aside로 캐싱한다 — `_PROVIDER_BY_MARKET = {"kr": PROVIDER_NAVER, "us": PROVIDER_YFINANCE}`.
캐시 hit 시 US도 KR과 동일하게 전체 yfinance opinion fetch(`analyst_price_targets` +
`recommendations` + `upgrades_downgrades` + `info`)를 건너뛰고, upside 재계산용 실시간가만
`app.services.brokers.yahoo.client.fetch_fast_info`(가벼운 `fast_info` 단일 호출)로 갱신한다.

**negative cache = "universe cleanup" 범위 (의도적 설계 결정)**: 원 요구사항은 "실패/상장폐지 심볼에
대한 negative cache + universe cleanup"이었다. 이 레포는 `kr_symbol_universe`/`us_symbol_universe`
행을 실제로 mutate하는 "universe cleanup"을 구현하지 **않았다** — 대신 요구사항 자체가 명시한
제약("must not permanently hide valid symbols")과 이 레포의 기존 관례(ROB-1236 `halted_suspect`가
정지 의심 종목을 DB mutation 없이 **탐지+보고**만 하는 것과 동일 패턴)를 따라, "universe cleanup"을
**TTL 경과 시 자동 회복되는 활성-fetch 대상에서의 일시 제외**로 해석했다: `enrichment_negative_cache`는
재시도 차단 TTL(`NEGATIVE_CACHE_TTL_SECONDS`, 30분)과 실패 이력/카운트 보존 TTL
(`NEGATIVE_CACHE_HISTORY_TTL_SECONDS`, 24시간)을 분리해 둔다(bounded) — 실패를 분류하고
(error_class), `meta.enrichment_excluded`로 항상 보고하며(non-silent), 성공 시
`record_success`가 즉시 엔트리를 지워 자동 해제된다. **연속 3회 이상 실패(`_CHRONIC_FAILURE_THRESHOLD`)한
chronic 후보는 그 호출의 `screen_stocks_enrich` `results`에서는 제외되지만**(DB/영구 mutation은
아님 — 다음 호출에서 재시도 TTL이 지나 있거나 성공하면 즉시 복귀), **그 제외는 항상
`meta.chronic_failure_candidates`(및 `meta.enrichment_excluded`)로 non-silent 보고된다** —
"조용히 사라짐"이 아니라 "제거는 항상 보고되고, 두 TTL 중 어느 쪽이든 지나거나 성공하면 자동
회복되어 영구 은닉이 불가능"이 정확한 계약이다. `meta.chronic_failure_candidates`는 운영자가
직접 `kr_symbol_universe`/`us_symbol_universe`를 검토할 수 있는 advisory 신호이기도 하며, 이
신호 자체가 자동 삭제/비활성화를 트리거하지는 않는다. 실제 DB 테이블 mutation(예: soft-delete
플래그, 별도 정리 스크립트)이 필요하다고 판단되면 별도 Linear 이슈로 분리해야 한다 — 이 PR
범위에서는 스키마 변경/마이그레이션을 추가하지 않았다.

**주의**: `halted_suspect`(ROB-1236) 시맨틱은 이 분리와 무관합니다 — `screen_stocks_snapshot`/
`screen_stocks_enrich` 어느 쪽도 `halt_filter.py`/`analysis_analyze.py`/`buy_candidate_fanout.py`를
import하거나 건드리지 않습니다(halted_suspect 판정은 `screen_stocks`/`analyze_stock` 전용 경로).

**ROB-207 activation:** `POST /trading/api/research-reports/ingest/bulk` is the news-ingestor → auto_trader bridge (token-authed via `RESEARCH_REPORTS_INGEST_TOKEN`). `GET /trading/api/research-reports/freshness` returns the readiness signal. A TaskIQ task `research_reports.ingest_bulk_smoke` is registered but ships **scheduleless**; production recurrence lives in `robin-prefect-automations` and remains `paused=true` until the unpause checklist in `docs/runbooks/research-reports-integration.md` is satisfied. Production cutover (`paused=false`) is approval-gated.

### Negative-class(기각 코호트) 기록 — `decision_bucket` (ROB-1283)

"매수 후보가 정말 없었나"에 정본 데이터로 답하기 위한 기각 기록 경로. 🔴 **관측 전용**
(주문·승인 경로 영향 0).

- **어휘 정본**: `app/models/decision_vocabulary.DECISION_BUCKETS` — 리포트 아이템 CHECK ·
  Pydantic 스키마 · `review.trade_forecasts` CHECK 가 **같은 튜플**에서 생성됨(3층 드리프트 불가)
- **기록**: `forecast_save(decision_bucket="deferred_no_action", ...)` — 세션이 실제로 부르는
  표면. bucket + resolvable target + review_date + outcome/brier 가 한 행이라 리포트 아이템이
  없어도 **채점 가능**(고아 아님)
- **조회**: `get_forecasts(decision_bucket=...)`; `summary.by_decision_bucket` 의
  `unclassified` 는 **사각지대 크기**이지 0 이 아님
- **가드**: `get_operating_briefing` → `negative_class_recording` 섹션. route-stamp
  (`operator-compliance/v1`)가 브리핑 응답을 통째로 박제하므로 **운영자 레포 변경 0으로**
  세션 준수 스탬프에 도달
- **진단**: `scripts/diagnose_negative_class_recording.py` (SELECT only, exit 1 = stalled)
- **런북**: `docs/runbooks/negative-class-recording.md`

**주의**:
- 🔴 2026-06-15~ 결손 구간은 **메우지 않는다**. `gap.backfilled=false` 로 명시 보고 —
  가짜 연속성 금지. 이 구간을 가로지르는 코호트는 정확히 그만큼 불완전
- 🔴 원인은 핸들러 파손이 아니라 **호출 지점 부재**(라이브 프롬프트 5종이 `deferred_no_action`
  어휘만 쓰고 그걸 기록하는 도구 이름을 대지 않음). 기록 재개는 **운영자 레포 프롬프트 수정**이
  선행돼야 함 — 이 레포 변경만으로는 완결되지 않는다
- 🔴 bucket 없는 일반 forecast 는 카운트 안 됨. 실제 정지가 숨은 방식이 정확히 이것
  (`trade_forecasts` 는 66일 내내 바빴다)
- `decision_bucket=NULL` = "미분류"이지 "기각 아님"이 아니다. 오타는 fail-closed(거부)

**기각 판단의 '샀다면 넣었을' 지정가 (hk 5719)**: `forecast_save`에 `decision_bucket='deferred_no_action'`과 함께
`declined_limit_price`(정확한 decimal 문자열 또는 정수, 소수 JSON 숫자는 거부), `declined_quantity` 또는 `declined_notional`(같은 형식, 정확히 하나), 선택 `declined_quote_price`+`declined_quote_asof`(시각대 포함 ISO), 선택 `declined_account_mode`(`kis_live`·`toss_live`·`upbit`)를 주면 그 기각 판단의 `decision_evidence`에 BUY rung 0 의 `limit_price`·수량/금액과 `limit`(및 `quote_at_decision`) 참조가를 함께 기록한다. 🔴 이 값은 기각이며 주문이 아니다 — 판단 행은 `decision_kind='declined'`이고 `decision_order_links`를 만들지 않는다. retro/v1 은 계획 필드만 채우고 주문·체결로 세지 않는다. 기록은 `equity_kr`·`equity_us`·`crypto` 이고 `decision_bucket` 이 정확히 `deferred_no_action` 인 새 생성 행에만 된다. 입력 검증은 쓰기 이전에 끝나며 닫힌 코드(`declined_bucket_required`·`declined_market_unsupported`·`declined_limit_price_required`·`declined_size_required`·`declined_size_ambiguous`·`declined_quote_incomplete`·`declined_value_invalid`·`declined_account_mode_invalid`)로 실패한다. 생성되지 않은 갱신에 입력을 주면 `declined_not_created`로 롤백한다. 입력이 전혀 없으면 기록은 종전과 바이트 동일하다(evidence hash 고정 테스트). 실험 짝의 모집단은 `docs/design/5624-entry-ab-mock.md` §2 를 따른다.

### 정지 종목 오염 차단 — `halted_suspect` (ROB-1236)

일봉이 **3거래일 연속 죽어 있으면**(`volume=0` **또는** `high==low==close` 이면서
직전 close 와 동일) `data_state: "halted_suspect"`. 🔴 **`fresh` 금지 · 지표 null ·
스크리너/정책표에서 제외.** 실사례 = 000880 한화(8거래일 동결인데 `fresh` + RSI 35.40 로
매수 후보 rank 2 랭킹).

- **판정기**: `app/services/halt_detection.py` (순수·stdlib, DB/네트워크/시계 없음)
- **소비자 3곳**: `analyze_stock_impl::_apply_halt_suspect`(indicators·support_resistance
  = None, quote/top-level 양쪽 data_state 덮어씀) · `screening/halt_filter.py`
  (`screen_stocks_unified` 단일 깔때기) · `scripts/policy_table/adapters/{kr,us,crypto}.py`
- **런북**: `docs/runbooks/halted-suspect-data-state.md`

**주의**:
- 🔴 **`halted_suspect` 는 확정이 아니라 의심.** KRX 거래정지 마스터가 레포에 **없다**
  (`krx_halt_master: "unavailable"` 를 응답에 명시). 확정 정지로 단정 금지.
- 🔴 **N=3 은 양방향 오차를 감수한 값** — 1~2일 정지는 못 잡고(위음성), 3일 연속 무거래
  초저유동 종목은 잡힌다(위양성). 그래서 **제외는 항상 심볼·근거와 함께 보고**된다
  (`meta.halted_suspect_excluded` / `universe.halted_suspect`). 조용한 삭제 금지.
- **상한가/하한가 잠김**은 `open=high=low=close` 지만 직전 close 와 가격이 다르므로
  잡히지 않는다 — 0-변동 조건의 "직전 close 동일" 절을 제거하지 말 것.
- 봉 이력 조회 실패는 **fail-open**(행 유지 + warning). DB 장애는 정지의 증거가 아니다.
- 🔴 스크리너는 **최신봉 거래량 > 0 이면 이력 조회를 건너뛴다**(장중 일봉 캐시 우회 →
  100행 스크린이 KIS 라이브 100회를 때리는 것 방지). 감수하는 구멍 = 거래량 있는
  0-변동 구간. analyze/정책표는 이력을 무조건 읽으므로 그쪽에서 잡힌다.

### analyze quick fast projection (ROB-1311)

Quick에서 제거된 필드는 다음과 같다. `nxt_tradable`, `price_source`, `session_state`, `krx_prev_close`, `change_pct`, `venue`, `quote_asof`, `delayed`, `price_data_state`, `fresh_artifact_exists`. 현재 호가는 `get_quote`로 조회한다.

`analyze_stock_batch(quick=True)` 는 full analyzer의 formatter-only 변형이 아니다.
MCP registration → `analysis_tool_handlers.analyze_stock_batch_impl` →
`analysis_quick.load_quick_projection_batch` 로 분기해 `daily_candles` DB에서 모든
요청 심볼의 일봉 이력을 batch read하고, 가격/OHLCV/RSI/지지·저항을 로컬 계산한다.
기존 compact consumer가 요구하는 `decision_history`와 `earnings` 의미도 각각
set-based review/market-events read model로 batch read해 canonical 심볼에 붙인다.
KR/US는 시장별 window query 1회씩, crypto는 instrument identity 1회와 candle query
1회를 사용하며, history/earnings read model을 포함한 batch당 DB execution 상한은
12회로 고정한다. 외부 HTTP는 0회다.

Quick allowlist는 `symbol`, `market_type`, `source`, `current_price`, 최신 `ohlcv`,
`rsi_14`, `rsi_source`, `bars_used`, `supports`, `resistances`,
`decision_history`, `earnings`,
ROB-1048 freshness envelope 및 `halt_suspect`다. 뉴스/profile/consensus/
recommendation/holdings와 provider 기반 earnings는 quick에서 실행하지 않는다.
`quick=False` 는 기존 `analysis_screening._analyze_stock_impl`
→ `analysis_analyze.analyze_stock_impl` 호출과 full output을 유지한다.

ROB-1382 — RSI-14 단일 원천·단일 산식: 모든 MCP 표면의 RSI-14는
`market_data_indicators._calculate_rsi_series`(Wilder ewm `alpha=1/14`,
`min_periods=14`, `adjust=False`) 하나만 사용한다. 정의는 브로커를 import 하지
않는 `app/services/technical_math.py` 에 있고(hk 6902, 지지·저항 계산 포함)
`market_data_indicators` 는 같은 함수를 기존 이름으로 다시 내보낸다 — 두 번째 구현을
만들지 마라. quick는 `daily_candles`
최신 250봉(`QUICK_CANDLE_COUNT`) 위에서 계산하고 `rsi_source="daily_candles_db"`,
`bars_used=<사용 봉 수>`를 담는다. `get_ohlcv(period="day", include_indicators=True)`는
같은 `daily_candles` 창(`fetch_recent_batch`, 같은 market/partition/count)을 읽어
행 `date`로 매핑하며 canonical 행이 없는 날(형성 중 봉)은 `null`을 보고한다.
canonical을 읽지 못하면 provider 프레임 위에서 같은 Wilder 산식으로 계산하고
`rsi_source`는 provider 이름(`yahoo`/`kis`/`toss`/`upbit`)을, `bars_used`는 그
프레임 행 수를 담는다. `end_date` 지정 또는 `day` 외 period는 canonical을 건드리지
않는다. zero-loss 구간(avg_loss=0)은 quick과 마찬가지로 `null`이다.

지지/저항 단일 원천: `get_support_resistance` 와 quick 의 레벨 입력(피보나치 +
20-bin 거래량 프로파일 POC·value area + 볼린저)은
`market_data_indicators._collect_support_resistance_price_levels` 하나에서 만든다.
`volume_poc` 는 거래량 프로파일 POC 이며 거래량 가중 종가가 아니다. quick 은 같은
60봉 창을 쓰고, 쓸 수 있는 거래량이 없으면 volume 레벨만 빠진다.
`research/screener_bakeoff/indicators.support_resistance` 는 이 빌더의 미러이며
`tests/research/test_screener_bakeoff_contract.py` 가 동일성을 고정한다.

🔴 **`current_price`는 라이브 시세가 아니다.** quick의 `current_price`는
`daily_candles`의 가장 최근 **마감된** 일봉 종가이며 `data_state="stale"`,
`data_state_reason="db_only_projection"`로 항상 스탬프된다. 라이브 가격·세션
상태(NXT 체결가능 등)가 필요하면 반드시 `get_quote`를 호출할 것 — quick만으로
판단하지 말 것.

**PR #1915 축소 필드 (quick 전용, `quick=False`는 불변)**: 구 quick 요약이
가지고 있던 `nxt_tradable`/`nxt_tradable_source`/`nxt_tradable_asof`/
`nxt_tradable_stale`(ROB-668) · `price_source`/`session`/`session_state`/
`krx_prev_close`/`change_pct`(ROB-725/ROB-888) · `venue`/`quote_asof`/`delayed`
(quote provenance) · `price_data_state`(ROB-1048) · `fresh_artifact_exists`
(ROB-648) · `consensus`/`recommendation`/`position`/뉴스/profile/provider
earnings는 전부 quick allowlist에서 제거됐다. 라이브 가격/세션 provenance가
필요하면 `get_quote`를 사용할 것 — quick은 그 값들을 더 이상 담지 않는다.

🔴 ROB-1236: quick도 모든 심볼의 일봉 이력을 반드시 읽고 `classify_ohlcv_frame`을
적용한다. 동결 3세션이면 `data_state=halted_suspect`, RSI와 supports/resistances는
null이며 `halt_suspect` 근거를 보존한다. DB 장애는 해당 행을 `missing`으로 남기며
외부 provider로 우회하지 않는다.


### get_market_index 추가 심볼·날짜 분리 (task 6301)

`get_market_index`는 `SOX`(Yahoo `^SOX`), `KOSPI200`(기존 Naver 지수 소스, 코드 `KPI200` [unverified]), `NQ=F`·`ES=F`(Yahoo 연속 최근월, `contract.kind=continuous`, 지연 여부는 미검증이라 `delayed=null`), `USDKRW`(Yahoo `KRW=X`)를 받는다. `KOSPI200_NIGHT`(코스피200 야간선물)는 항상 `unsupported=true`와 `unsupported_reason`을 준다: KIS 공식 샘플에 야간 선물 시세 TR이 없고, hk 6148 view의 현재가 TR은 정규 `F` 시장이라 낮 세션 값이므로 야간 심볼 아래에 올리지 않는다(`KIS_FUTURES_QUOTES_ENABLED`가 켜져 있어도 KIS를 호출하지 않는다). 모든 행은 `as_of`(UTC)와 `as_of_basis`(`quote_time`|`fetched_at`)를 가진다. KR 행은 현재값의 시세 날짜를 `session_date`에, OHLC의 날짜를 `ohlc_date`에 따로 둔다. OHLC가 이전 세션의 것이면 최상위 `open/high/low/volume`은 null이고 그 세션 값은 `previous_session`(자기 `date`)에만 있어 한 레코드가 두 세션을 섞지 않는다. 이전 세션 OHLC가 있을 때의 ROB-464 frozen 판정은 `previous_session.open`으로 비교한다. 미지의 심볼은 `Unknown index symbol '<X>'. Supported: …`(지원 목록 정렬)로 거부한다.

### get_ohlcv end_date 컷오프 (hk 6030)

`get_ohlcv`의 `end_date`는 모든 시장·period·데이터 경로(캐논컬 DB, OHLCV Redis 캐시 hit/miss, provider fetch)에서
**포함 상한**이다. 날짜만(`YYYY-MM-DD`) 주면 그 시장 로컬 달력일 전체를 포함하고(크립토·KR=`Asia/Seoul`,
US=`America/New_York`), 시각이 있으면 그 로컬 시각에서 자른다. 일/주/월 봉은 봉의 날짜 라벨로, 분/시간 봉은
타임스탬프로 비교하므로 컷오프 당일 봉은 반환되고 그 뒤 날짜의 봉은 절대 반환되지 않는다. `count`는 컷오프에서
뒤로 채우며, 데이터가 모자라면 더 적게 반환하고 이후 봉으로 메우지 않는다. `include_indicators=true`의 지표는
컷오프 이전 봉만으로 계산한다. 캐시 경로(`app/services/{upbit,yahoo}_ohlcv_cache.py`)는 `end_date`를 읽기 상한으로
받아 컷오프에서 끝나는 창을 서빙하고, 캐시의 신선도 커서(`last_closed_date`/`last_closed_bucket`)는 실제 최신
마감 봉에 남긴다. `end_date`가 없으면 기존 최신 창 동작은 바뀌지 않는다.

**fillwire 차트 우선 읽기 (hk 7491)**: `FILLWIRE_CHART_API_ENABLED`가 정확히 `"true"`일 때만 `get_ohlcv`의 정규 일봉 읽기(`_canonical_daily_frame`, `period=day`·`include_indicators=true`·`end_date` 없음)가 fillwire 차트 API를 먼저 묻는다. 오류·시간 초과·빈 응답이면 기존 DB 읽기를 그대로 한다. 게이트가 꺼져 있으면 응답은 바이트 동일하다. 켜져 있을 때만 `chart_source` 블록(`source`: `fillwire_chart`|`daily_candles_db`|null, `fallback_reason`: 닫힌 사유, `missing_bars`: 양쪽 모두 없을 때 `not_collected`)이 붙고, RSI `rsi_source`는 실제로 쓴 원천 이름이다. 클라이언트는 `app/services/fillwire_chart/client.py`이며 와이어 형태는 hk 7490 계약이 확정되기 전까지 스텁이다(형태가 맞지 않으면 닫힌 `bad_response`로 DB 폴백).


### KRX 애프터마켓 세션×거래소 적격 (#925)

KRX 애프터마켓(2026-09-14 개장, 16:00-20:00 KST, 약 2,000 종목, ETF/ETN 등은 향후 도입)
이후 야간 적격은 `nxt_tradable` 단일 기준이 아니라 **세션×거래소**다. 근거:
hk:doc `strategy-lab/2026-09-29/krx-aftermarket-vs-nxt`(8157, 더구루 2026-09-27 기사 +
375500 실측).

- **적격 소스**: `krx_after_market_eligibility` — 운영자가 KRX 공시 목록을
  `scripts/import_krx_after_market_eligibility.py`(dry-run 기본, `--source` 인용 필수,
  전체 스냅샷 교체)로 적재. 유일한 writer 는
  `kr_symbol_universe_service.replace_krx_after_market_list`. 스케줄러 없음.
  런북: `docs/runbooks/krx-after-market-eligibility.md`
  ROB-1488: KR `get_operating_briefing`의 `staleness.krx_after_market_eligibility`와
  수동 `scripts.diagnose_krx_after_market_eligibility`는 count/min/max SELECT로
  결손·7일 초과·미래·판독 실패를 주의 상태로 드러낸다. 읽기 경로의 자동 갱신은 없고,
  KRX의 검증된 목록 feed 없이 일반 주식 목록·거래량으로 적격을 만들지 않는다.
  진단 CLI는 READ ONLY·8초 statement timeout, 정상 exit 0·주의 exit 1이며 스케줄 등록 없음.
- **판정**: `app/services/krx_after_market.KrxAfterTradability` — 목록 등재 AND
  KOSPI/KOSDAQ AND `security_type == "STOCK"` AND `krx_trading_suspended is False` AND
  목록 as-of 7일 이내일 때만 true. 🔴 ETF/ETN·분류 미상·목록 없음/stale·조회 실패는 전부
  **false**(null 아님, true 기본값 금지). "주식이면 가능" 같은 규칙으로 목록을 대신하지 말 것
- **`get_quote`**: KR 응답에 `krx_after_tradable` + `_source/_list_source/_asof/_stale/_reason`.
  조회 실패는 시세를 깨지 않고 false + `lookup_failed`
- **승인 창** (`approval_window._resolve_kr_session`): 08:00-08:50 은 NXT 전용
  (`nxt_tradable` 만). 애프터는 NXT 증명 종목이면 기존 통합 창 그대로, 아니면 KRX 목록 증명
  종목에 한해 `krx_after_window`(Toss 통합 afterMarket ∩ 16:00-20:00)만 허용,
  `allowed_sessions=("regular","krx_after")`. NXT 미상 + KRX 증명은 KRX 창 안에서만 허용하고
  그 밖(15:30-16:00, 프리)은 기존대로 `CALENDAR_UNKNOWN`
- **만료** (`live_order_expiry`): `nxt_tradable=False` 를 넘긴 호출자만 `krx_after` 세션
  (20:00, `krx_after_close_20_00`)과 정규장 15:30 사멸(`krx_regular_close_15_30`, #876 과
  정합 — 야간은 새 주문)을 받는다. 미지정(None)은 ROB-671 동작 불변
- **Toss 주문 도구 preflight** (#969, `nxt_preflight.evaluate_nxt_preflight` +
  `nxt_preflight_krx_after.evaluate_nxt_preflight_with_krx_after`): 승인 창과 **같은 규칙**.
  `nxt_after` 세션의 비-NXT 종목은 `kr_krx_after_session_for`(위 창) 안이고 승인 창의
  `resolve_krx_after_capability` 가 허용할 때만 통과(`reason=krx_after_tradable`,
  `session=krx_after`). 🔴 목록 없음/조회 실패/유니버스 부재는 `krx_after_capability_unknown`,
  7일 초과는 `krx_after_capability_stale` 로 **차단**(fail-closed) — `not_nxt_eligible` 와
  구분. 목록은 읽혔으나 부적격이면 기존 NXT 사유 유지 + `krx_after_detail`. 08:00-08:50·
  15:30-16:00 과 NXT 종목 판정은 불변(NXT 종목은 KRX 조회 자체를 하지 않음). Toss
  preview/place/modify 와 `suggest_order_account` 는 같은 함수를 호출한다. 모드 의미 불변:
  `required` 만 place/modify 를 막고 `warn`/`optional` 은 로그 후 진행, preview 는 표시만,
  `off` 는 생략
- **미변경**: 운영 프롬프트 문언은 이 범위 밖

### KR foreign net-flow ranking unit + provisional source (#1029)

`get_top_stocks(market="kr", ranking_type=foreign_net_buy|foreign_net_sell|foreigners)`
는 KIS `FHPTJ04400000` (`/uapi/domestic-stock/v1/quotations/foreign-institution-total`,
국내기관_외국인 매매종목가집계) 를 읽는다. KIS 스펙은 `frgn_ntby_tr_pbmn ~ etc_corp_ntby_tr_pbmn`
을 **단위 백만원, 수량*현재가** 로 문서화한다.

- 🔴 `foreign_net_amount` 는 **KRW** 다. 백만원→KRW 변환(x1,000,000)은
  `analysis_screening._map_kr_foreign_row` 에서 `foreigners_liquidity.kis_million_krw_to_krw`
  로 **정확히 한 번**만 한다. 비유한값(NaN/Inf)·파싱 불가는 None 이고 유동성 필터에서 제외된다.
- 유동성 하한 `FOREIGNERS_MIN_NET_AMOUNT_KRW`(기본 1억 KRW = 100 백만원)는 변환된 KRW 값에 적용된다.
  #1029 이전에는 백만원 원값을 KRW 로 읽어 모든 행이 1억 미만으로 탈락하고 `status=degraded` 를 반환했다.
- 🔴 시가총액 하한 `FOREIGNERS_MIN_MARKET_CAP_KRW`(기본 300억 KRW, #1105)는 **정규화된
  `market_valuation_snapshots` 의 `naver_finance` 값(원화 KRW)에만** 적용된다. 행의
  `market_cap`(KIS 페이로드·`invest_kr_fundamentals_snapshots`/TradingView 백필·
  shares×price)은 단위가 정규화되지 않아 적격 증거로 쓰지 않는다. 정규화 커버리지가 없는
  심볼은 `market_cap_unknown` 으로 **fail-closed 제외**되고 다른 소스로 대체 판정하지 않는다.
  행별 제외 사유(`net_amount_missing`/`net_amount_below_floor`/`market_cap_below_floor`/
  `market_cap_unknown`)는 `liquidity_filter.excluded_rows`/`excluded_reasons` 에 싣고
  `degraded_reason` 에 사유별 건수를 표기한다. `include_illiquid=true` 는 전체 필터를 우회한다.
- 🔴 이 소스는 **가집계(잠정)** 다: 증권사 직원 입력 누계, 외국인 입력 시각 약 09:30/11:20/13:20/14:30 KST(±10분).
  확정값으로 대체되지 않으며 ~14:30 입력이 이 소스의 최종 상태다. 그래서 KR 외국인 랭킹 응답(행 반환·
  유동성 degraded·호출자 품질 하한 degraded·장외 fake-0 억제 전부)은 `source_state="provisional"`,
  `source_state_reason="kis_foreign_institution_total_provisional_tally"`, `source_state_note`,
  `foreign_net_amount_unit="KRW"` 를 싣는다. 확정 일별 수급은 장 마감 후 확정 투자자 수급
  시리즈(`investor_flow_snapshots` 18:10 KST job, `get_intraday_investor_flow` confirmed 블록)에서 읽는다.
- 순위 정렬은 `FID_DIV_CLS_CODE="0"`(수량정렬)이다 — 금액 기준 순위(Toss 등)와 순서가 다를 수 있다.

### KR 1분봉 이벤트 수집기 — Toss → research.kr_candles_1m_toss (#1086) — 은퇴 (hk 8657)

운영자 결정 `decision/2026-12-10/at-retire-three-datasets`(근거: `docs/research/8652-data-needs-inventory.md`)로
이 수집 경로를 은퇴했다. 읽는 앱 코드가 없었고 쓰기는 2026-09-30에 멈춰 있었다. 다시 만들려면 새 결정이 필요하다.

- **제거됨**: `app/services/research_candles/{toss_minute_collector,dart_minute_trigger}.py`,
  `scripts/backfill_kr_candles_1m_toss.py`, 런북 `docs/runbooks/kr-candles-1m-toss-collector.md`,
  스테이징 적재기 `research/toss_phase2/load.py`와 각 테스트. 표 `research.kr_candles_1m_toss`와 연속 집계
  `research.kr_candles_{5m,15m,30m,1h}_toss`는 마이그레이션 `20261210_hk8657_toss_1m_drop`이 지운다.
- 🔴 **적용 전 설계 세션이 `/srv/at/dumps`에 백업하고 복원을 리허설한다(절차의 정본은 마이그레이션 `20261210_hk8657_toss_1m_drop`의 `BACKUP AND RESTORE`).** 표는 TimescaleDB 하이퍼테이블이라 `pg_dump -t`만으로는 행이 든 청크가 빠져 백업이 아니다. 쓰기 경로를 멈추고 비운 뒤 ① `pg_dump --schema-only --table=...` ② 한 `REPEATABLE READ` 트랜잭션에서 명시 컬럼 목록의 `\copy (SELECT ...) TO ... CSV`와 같은 스냅샷의 `count(*)` 기록(2026-12-10 기준 1,171,860) ③ 격리된 TimescaleDB에서 스키마 복원 → `DROP TRIGGER IF EXISTS ts_insert_blocker`(2.23 미만 덤프에 들어 있어 `create_hypertable`이 중단된다) → `create_hypertable('time_utc', 7일 청크)` → 같은 컬럼 목록으로 `\copy` 적재 → 복원 `count(*)` 일치 확인 → 연속 집계 4개를 `20260804_toss_phase2`의 `CAGG_SPECS`로 재생성 확인 ④ 산출물 위치와 리허설 증거를 hk에 기록한 뒤 적용한다. 마이그레이션은 컷오프 확인 전에 `lock_timeout` 5초로 표에 `ACCESS EXCLUSIVE` 잠금을 잡아 드롭까지 유지한다.
  마이그레이션은 `retrieved_at`이 2026-10-01 00:00 UTC 이후인 행이 하나라도 있으면(살아 있는 writer) 거부한다. downgrade는 표를 되살리지 않고 경고만 남긴다(위 절차로 복원).
- **유지됨**: `TossReadClient.minute_candles`/`collect_minute_candles`(미국 데이마켓 분봉 수집이 쓴다, hk 6322),
  `research/toss_phase2/{collect,contract,read}.py`(스테이징 파일 수집·읽기, DB 접근 없음).
- 🔴 **마켓 데이터 v1 스냅샷 `contracts/market-data/v1/tables.json`은 고정 검토 시점(hk 7543)에서 마이그레이션으로 만든
  산출물이라 이 표를 아직 담고 있다.** 스냅샷을 다시 만드는 일은 Fillwire 쪽 합의가 필요한 별도 작업이다.

### crypto-universe-v1 — 상폐 포함 PIT 유니버스·일봉 재구축 (ROB-1432)

survivor-only 였던 crypto-corpus-v1(상폐 비중 0%)을 대체하는 연구 전용 패키지
`research/crypto_universe/`. 공개 무인증 데이터만 쓰며 `app/`·DB·브로커·자격증명·
스케줄러 import 가 없다(AST 테스트). `public_http.check_url` 이 허용 목록
(data.binance.vision spot 아카이브·S3 목록, data-api.binance.vision exchangeInfo,
api.upbit.com market/all·candles/days) 밖의 URL 을 소켓 전에 거부한다.

- **CLI(수동)**: `uv run python -m research.crypto_universe.cli snapshot|build|pit --root DIR`
- **소스**: Binance 일봉 = 월별 1d zip(공개 `.CHECKSUM` SHA-256 검증, 2025+ µs 타임스탬프 정규화).
  Upbit 은 공개 아카이브가 없고 상폐 마켓에 404 를 주므로 상폐 쌍은 probe 가 캔들을
  돌려줄 때만 확보(그 경우 delisted 로 적재) — probe 결과(상태·본문 해시)를 coverage 에 기록한다.
  exchangeInfo 스냅샷 날짜가 `coverage_end` 이후가 아니면 build 를 거부한다(신규 상장을
  상폐로 오분류하는 것 방지).
- 🔴 **PIT 규칙**: live 쌍은 첫 거래일부터, 그 외는 listing episode(7일 초과 무거래 공백에서
  분할 — 재상장·심볼 재사용 구분) 안에서만 포함. `coverage_end` 이후 질의는
  `OutsideCoverageError` 로 거부(fail-closed). 상태는 exchangeInfo 스냅샷으로만 정한다
  (`TRADING`=live, `BREAK`/부재=delisted, 그 외=`not_trading_other`).
- 🔴 **스냅샷**: `snapshots/<UTC 날짜>/<source>.json.gz` 는 임시 파일 fsync 후 `os.link` 로
  게시(부분 파일·덮어쓰기 불가)하고 읽기 전용이다. `manifest.jsonl` 은 append-only, 실행은 `flock`
  으로 직렬화. 같은 UTC 날짜 재실행은 네트워크 0·쓰기 0, 파일만 있고 manifest 줄이 없으면 검증을
  통과한 디스크 바이트로 줄을 보수한다(이전 날짜 포함). 모든 소스를 먼저 받아 검증한 뒤 게시하며 UTC 자정을
  넘긴 실행은 아무것도 쓰지 않는다. build 는 staging 후 표식 기반 교체(충돌 시 다음 build 가 복구). 스케줄러 등록 금지.
- **산출물**: 원자료(캔들·스냅샷)는 git 밖 artifact root, 커밋되는 것은
  `research/crypto_universe/data/`(PIT 표·coverage·manifest)뿐. 캔들은 crypto-corpus-v1 holdout
  경계(2025-01-01)로 exploration/holdout 분리.
- **테스트**: `tests/research/crypto_universe/`. 런북 대신 `research/crypto_universe/README.md`.

### Binance public archive research reader (hk 7259)

`research.binance_archive`는 수동 공개 데이터 다운로드와 1분봉 reader다. `app/`, DB,
브로커·계좌·자격증명·스케줄러에 연결하지 않는다. `research.crypto_universe.public_http`
의 `check_url`/`make_urllib_fetch`를 공유하며 허용 호스트는 `data.binance.vision`뿐이다.
허용 경로는 Spot monthly/daily klines, Spot monthly `aggTrades`, USD-M monthly
`fundingRate` 아카이브이며 검사 후에만 소켓을 연다. 인증 헤더나 redirect는 없다.

- **CLI**: `uv run python -m research.binance_archive fetch --root DIR --symbols BTCUSDT,ETHUSDT --from YYYY-MM --to YYYY-MM --kinds klines_1m,aggTrades,fundingRate`.
  이전 달은 월별 ZIP, 현재 달 1분봉은 날짜별 ZIP을 가져온다. 월별 게시 대기 중인
  현재/가장 최근 월의 `aggTrades`·`fundingRate`는 `deferred`로 보고한다. 최신 완료 월의
  1분봉 월별 ZIP이 아직 없으면 일별 ZIP으로 대체한다.
- **검증·게시**: 각 원본 `.CHECKSUM`의 SHA-256이 정확히 일치해야 한다. ZIP은 같은 파일시스템의 임시 파일에 완전히 쓴 뒤 no-replace hard link로 게시하므로 부분 다운로드가 최종 경로에 나타나지 않는다. `<root>/binance/<kind>/<symbol>/<YYYY-MM>.zip`은 write-once이며 현재 달의 일별 1분봉은 `<YYYY-MM-DD>.zip`을 쓴다. `<root>/binance/manifest.jsonl`은 URL·SHA-256·바이트 수·가능한 경우 행 수·수집 시각을 추가만 한다. root는 git checkout 밖이어야 한다. flock으로 동시 실행을 직렬화하고 manifest가 있는 재실행은 기존 파일을 다시 받지 않는다. 중단으로 마지막 JSONL 행이 잘렸으면 다음 append가 줄 경계를 복구해 torn fragment와 새 레코드를 별도 줄로 둔다.
- **Reader**: `read_klines_1m(root, symbol, start, end)`는 요청 범위와 겹치는 월/일 shard만 manifest SHA-256 확인 후 읽고, CSV를 순회하며 `[start, end)` UTC 봉만 구성한다. timestamp는 `crypto_universe`와 같은 기준(`10^14` 미만 ms, 이상 µs)으로 해석하며 open time, OHLCV, quote volume, trade count를 낸다. 잘못된 manifest hash는 읽기를 거부한다.
- **범위 밖**: 공개하지 않은 Binance 호스트·다른 경로, 현물/선물 주문 또는 인증 API, 기존 `crypto_universe` 산출물 변경, scheduler 연결. 테스트는 `tests/research/binance_archive/`의 합성 ZIP fixture만 사용하고 네트워크에 접속하지 않는다.

### 실험 레지스트리·manifest·heartbeat (ROB-1429)

전략 실험(백테스트·부스팅 베이스라인·TFT 도전자·forward shadow)은 테스트 데이터를 읽기 전에
`research/experiments/registry.json` 에 등록한다. 형식·규칙 정본: `research/experiments/README.md`,
분할·누수 규칙: `docs/research/experiment-split-leakage-rules.md`.

- **manifest** `experiment-manifest/v1`(`research/experiments/manifests/*.json`): hashes·features(`available_at`)·
  labels(세션 지평)·calendar·splits(공통 날짜 walk-forward, purge ≥ 최장 지평, gap ≥ 5 세션, 테스트는 봉인
  기간 또는 prospective seal)·candidate_policies·costs_fills·tuning_budget·seeds·metrics·stopping_rules·
  cumulative_k. 정체성 = canonical JSON sha256. 바뀐 manifest 는 새 version 이고 옛 hash 는
  `previous_manifest_sha256` 로 남긴다.
- 🔴 **test-set look 마다 k 증가**: 테스트를 열기 전에 `test_looks` 에 추가(리포트 `report_sha256` 고정)하고 같은 커밋에서 `k = len(test_looks)`.
  `k` 감소·이전 look 수정·가설 삭제 금지(CI 가 base 브랜치 registry 와 대조). 리포트는
  `Experiment-Manifest-Sha256:` 줄로 등록된 hash 를 인용해야 하며, 미등록 hash·미계수 look 은 CI 실패
  (`scripts/ci/experiment_registry_lint.py`, `lint` 잡 + `tests/ci/test_experiment_registry_lint.py`).
- **heartbeat**: `uv run python -m research.experiments.heartbeat --path ID=PATH` — 읽기 전용(파일만, DB·네트워크·
  app import 0). epoch 별 마지막 advance 와 그 뒤 마감된 세션 수, 3 세션 초과 idle 이면 RED(종료 코드 1).
  ROB-1391(원장 `events.jsonl`)·H5(weekly-score snapshot `nav_samples[].observed_at`) 등록. 비공개 경로는
  레포에 넣지 않는다. 🔴 스케줄러·알림 연결 없음(운영자 결정).
- 등록(2026-11-01, k=0, draft): `ROB-1411`, `H-entry-price`, `H-admit`. 정리 대상 목록:
  `docs/research/at-retirement-inventory-2026-11-01.md`(권고만, hk/Linear 상태 변경 0).

### KR 상폐·종료결과 복구 + 인과 일봉 export (ROB-1430)

`research/kr_delist_repair/` — kr-corpus-v1 main scope(2015–2024) 심볼 중 오늘의 KIS 마스터
(`kr_symbol_universe` 동기화 원천)에 없는 심볼의 상폐일·사유·종료결과를 공개 KIND 상장폐지현황과
KRX `상장폐지` 공시 본문에서 **정확한 단축코드로만** 해석한다(회사명 매칭 금지). 연구 전용:
`app` import·DB·브로커·스케줄러 0, 봉인 holdout 읽기 금지(`HoldoutAccessError`).

- 🔴 **`kr_symbol_universe` 로 상폐 수명주기를 조인하지 말 것** — 동기화 시작 전 상폐 심볼은 행이
  아예 없어 inner join 이 생존편향을 되살린다. 수명주기는 export 경로의 `delist_resolution.v1.csv`(해시·행수는 `data/export_manifest.json`)를 심볼 키로 쓴다
  (`data/join_audit.md`).
- 🔴 corpus 안에서 membership 이 끝난 심볼은 상폐일 = 마지막 membership 다음 세션이어야 하며,
  어긋나면 고치지 않고 unresolved 로 남긴다.
- 🔴 **available_at**: 봉 = 세션 16:00 KST, 종료 이벤트 = 공시 접수시각(본문 사용 시) 또는 상폐일
  00:00 KST. `CausalTable.lookup`/`causal_join` 은 이른 사용 시 `AvailabilityViolation` 으로 실패한다.
- 🔴 종료 행은 심볼당 마지막 membership 세션 1행뿐, forward-fill 금지, 상폐일 이후 행 0
  (`validate_panel` 이 `ExportConflict`). 미해결 종료는 `terminal_outcome=unresolved` 로 표시, 삭제 금지.
- `payout_semantics` 는 라벨링 힌트이며 지급액을 주장하지 않는다.
- 산출 export(parquet)는 레포 밖 아티팩트 경로에 두고 해시는 `data/export_manifest.json`.
- **런북**: `research/kr_delist_repair/README.md`. 스케줄 없음(수동 `collect`/`build`).

### US 상장 PIT 유니버스 — 상폐 포함 (ROB-1431)

`research/us_corpus`(SURVIVORSHIP_BIASED=TRUE)의 생존 편향을 메우기 위한 연구용 US
상장 이력. NASDAQ Trader 심볼 디렉터리(`nasdaqlisted.txt`/`otherlisted.txt`)의
Internet Archive 캡처(2008→) + 자체 일별 스냅샷으로 상장 구간 표
(`symbol, listed_from, listed_to, status, status_source, delisted_by, listed_after, …`)를 만든다.

- **패키지**: `research/us_universe/` (stdlib, `app/` 중 `app.core.symbol` 만 import — 테스트가 강제)
- **명령(수동, 스케줄러 없음)**: `python -m research.us_universe.snapshot --root …`(일 1회 멱등,
  append-only), `python -m research.us_universe.rebuild --root … --out … [--offline]`
- **산출물**: 레포의 `research/us_universe/data_manifests/` 는 빌드 기록만 둔다
  (manifest.json·inputs.jsonl·coverage.md·build_info.json). PIT CSV 는 git 에 넣지 않고
  (`.gitignore`) 데스크톱 호스트 `~/work/herdr-artifacts/us-universe-v1/pit-v1/` 에 둔다.
  manifest 가 CSV 의 sha256·행수·생성 명령을 고정하며, `--offline` 재빌드는 build_info 를
  제외하고 바이트 동일하다
- 🔴 **날짜는 증거 구간이다**: 상장은 `(listed_after, listed_from]`, 상폐는
  `(listed_to, delisted_by]` 안 어딘가. `universe_as_of(t)` 기본 규칙은
  `listed_from <= t < delisted_by` — 처음 관측 전은 제외(룩어헤드 금지), 마지막 관측 뒤
  부재 관측 전까지는 포함(생존 편향 금지). 이 규칙을 `t <= listed_to` 로 좁히지 마라
  (상폐 직전 종목만 빠지는 생존 편향).
- 🔴 **불완전 입력은 상폐 증거가 아니다**: 헤더·`File Creation Time` 푸터·1,000행 미만·
  Test Issue 가 Y/N 이 아닌 행·같은 심볼의 상충 행이 있는 파일은 관측으로 쓰지 않는다. 이미
  캐시/스냅샷에 있는 파일이면 manifest 의 거부 입력으로 기록하고, 새로 받은 Wayback 본문이면
  캐시에 쓰지 않고 fetch gap(stderr)으로 보고해 다음 실행에서 재시도한다(manifest 는 캐시의
  순수 함수라 실행마다 달라지는 fetch 결과를 담지 않는다). 한 시리즈 최신 관측이 다른
  시리즈보다 7일 넘게 뒤처지면 rebuild 가 거부한다. 이 가드를 완화하지 마라.
- 브로커 API·자격증명·DB·스케줄러 없음. Alpaca paper inactive 자산 목록은 자격증명이 필요하고
  날짜가 없어 미사용(런북 = `research/us_universe/README.md`).

### PIT 데이터 플레인 — universe·일봉·기업행위 일별 파티션 (ROB-1443)

`research/data_plane/` — U7/U8(부스팅·TFT) 입력을 KR·US·crypto 별로 하루 한 번 쌓는 연구 전용
수집기. 계약 정본: `docs/research/data-plane-contract-v1.md`, 수집기 인벤토리·keep/fix/rebuild/retire
판정: `docs/research/data-plane-collector-inventory-2026-11-01.md`, 브로커 소스 인벤토리(ROB-1448):
`docs/research/data-plane-broker-sources-inventory-2026-11-01.md`. 공개 소스 읽기는
`public_http.check_url` 허용 목록 밖을 소켓 전에 거부하고, DB·스케줄러 import 가 없다
(`tests/research/data_plane/test_data_plane_guards.py`).

- **브로커 일봉 (ROB-1448)**: KR/US `bars_1d`(raw)·`bars_1d_adjusted`(KR/US 전용, 최근 N세션 조정 vintage)는
  `--bar-sources`(기본 `kis,toss,yahoo`) 순서로 커버리지 하한을 넘는 첫 소스가 파티션 전체를 서빙하고
  공개 Yahoo 가 폴백이다. manifest 가 `served_by`·`source_attempts`·`adjustment_basis` 를 기록하며 한 파티션에
  소스를 섞지 않는다. 🔴 앱 브로커 import 는 `broker_adapters.py` 한 곳, 함수 안 지연 import 뿐이고
  `KISClient`/`TossReadClient` 는 `ALLOWED_METHODS`(KIS 일봉 2종·Toss `candles`·close)만 답하는 읽기 전용 view 로만
  닿는다 — 주문·계좌·잔고 메서드 도달 불가(`test_data_plane_broker_guards.py`). 이 allowlist 를 넓히지 마라.
  🔴 연구 호출은 브로커별 키 한도의 고정 몫만 쓴다(`budget.py`, 기본 KIS 2/1s·Toss 1/1s, 25% 초과 거부,
  `<root>/.budget/` flock 으로 같은 root 의 수집기끼리 공유, 슬롯 1개 = HTTP 요청 1개) — 상한을 올리지 마라.
  연구 몫의 상한만 보장한다: 서빙 프로세스 limiter 는 KIS 20/1s 전부를 쓰므로 서빙 만부하 시 KIS 키 한도
  초과가 가능하며, 하드 보장은 서빙 limiter 를 몫만큼 낮추는 운영자 결정이 필요하다(이 PR 범위 밖). 앱 변경은 KIS 해외 일봉 `adjusted`(`MODP`)·국내 일봉 `max_pages` 선택 파라미터
  추가뿐(기본값·기존 동작 불변). `bars_1d_adjusted` 는 그 날에만 수집 가능(늦은 실행은 거부). Kiwoom(모의 전용·stage 2 별도 승인)·NHPLUG 는 소스로 쓰지 않는다.
- **명령(수동)**: `uv run python -m research.data_plane.cli collect --root DIR --market kr|us|crypto`
  (universe→bars_1d→bars_1d_adjusted(KR/US)→corporate_actions), `... health --root DIR --market M --dataset D [--ping-url-env NAME]`
- 🔴 **파티션 날짜 = 가용 날짜**: `date=P` 에는 `available_at` 이 시장 현지일 `P` 인 행만 들어간다.
  `P` 보다 늦은 `available_at`·이른 `available_at`·`observed_at < available_at`(형성 중 봉)·오프셋 없는
  시각·해시 불일치 행은 거부되고 아무것도 쓰지 않는다(exit 3). crypto 파티션 `P` 는 UTC `P−1` 일봉이다.
- 🔴 **write-once + append-only manifest**: 파티션은 `os.link` 로 한 번만 게시, 같은 날 재실행은 fetch 0·쓰기 0.
  커버리지가 `--min-coverage`(기본 0.95) 미만이면 그 날을 쓰지 않는다(빈 날로 남겨 health 가 잡게 함).
- 🔴 bars/actions 의 종목 집합은 `P` 이하 날짜의 최신 universe 파티션 2개에서만 고른다 — 더 늦은 universe 금지.
  universe·corporate_actions 는 그 날에만 관측 가능(과거 날짜 실행 거부). 기업행위는 first-observed
  (`available_at` = 처음 본 시각, `fact_hash` 로 중복 제거).
- **health**: 기한(`봉 가용 시각 + grace`)이 지난 세션 파티션이 빠지면 `gap`/`stale`, 해시 불일치 `corrupt`,
  커버리지 미달 `low_coverage` → exit 1. ping URL 은 출력하지 않는다.
- **acknowledge-gap (hk 7210)**: 복구할 수 없는 과거 날짜의 `gap` 을 운영자가 기록하는 명령이다
  (`... cli acknowledge-gap --root DIR --market M --dataset D --date YYYY-MM-DD --reason-code CODE --reason TEXT --actor NAME`,
  코드 `host_outage`·`scheduler_lost_slot`·`provider_outage`·`other`). 기록은 `<root>/<dataset>/<market>/acknowledged_gaps.jsonl`
  에 추가만 되며, 같은 날짜의 재기록은 아무것도 바꾸지 않는다. 기록된 `gap` 은 health 에서 실패 대신
  `acknowledged_gaps`(`kind=acknowledged_gap`, 사유 포함)로 보인다. `stale`·`corrupt`·`low_coverage`·
  미기록 `gap` 은 여전히 실패한다. 파티션이 있는 날(손상 포함)·미래 날짜·기한이 지나지 않은 날·세션이 아닌 날은
  기록을 거부하고 아무것도 쓰지 않는다(exit 2). 기록은 파티션을 만들지 않으며 파티션을 열거하는 모든 리더
  (`collect` 의 `recorded_dates`·`read_partition`·store 의 `manifest_records`)는 기록된 파티션만 보므로 그 날짜를
  채우지도 세지도 않는다. 기한은 health 기본 grace(3시간)로 계산한다.
- **Dagu**: `deploy/dagu/data-plane/*.yaml` — data-plane-kr/-us/-crypto 는 OCI Dagu coordinator 에 **등록되어 있고** pi worker 에서 실행된다(hk:doc `report/2026-11-10/ncp-schedule-inventory` §4; 등록 시점은 그 인벤토리에 날짜 없음). 설계 세션이 R6에 따라 호스트에서 DAG를 등록·수정·삭제하며, 레포의 YAML 은 사본이라 어떤 deploy 단계도 적용하지 않는다. 새 명령만 참조.
- **venue 라벨 relabel (hk 3847)**: US 유니버스의 `otherlisted` 거래소 코드 `F`=Texas Stock Exchange, `M`=NYSE Texas 는 NASDAQ Trader 정의 페이지에 없어(A/N/P/Z/V 만 기재) 실제 파일 행에서 매핑했다. 축소 가드는 이전 파티션 카운트에 `symdir.LEGACY_VENUE_ALIASES`(검토된 옛 라벨→새 라벨, 현재 `UNKNOWN:TXSE`→Texas Stock Exchange)만 접어 비교한다 — 임계값·slack 불변, 알려진 venue 의 실제 감소는 그대로 거부한다. 미매핑 코드는 `UNKNOWN:<code>` 로 남고 universe manifest 의 `unmapped_venues` 로 보고된다.
- **Dagu 제안 (배치 1, hk 3848)**: `deploy/dagu/at-batch/*.yaml` 11개 — Prefect 배치 11개의 이전 후보. 🔴 **등록 안 됨**: 등록·Prefect pause 는 `docs/runbooks/dagu-batch1-cutover.md` 를 잡별로 따를 때만, 8·10·11번은 hk 3846/3845 수정 배포 후. 정적 검사 `tests/scripts/test_dagu_at_batch_dags.py`.
- **Dagu 배치 2 (hk 4896)**: `deploy/dagu/at-batch2/*.yaml` 4개 — at-scheduler(TaskIQ) 은퇴로 체결 원장 대사(`scripts.reconcile_execution_ledger`, KIS·Upbit 독립 두 단계, 한쪽이 실패하면 run 실패, 30분마다, `EXECUTION_LEDGER_COMMIT_ENABLED` 가 참일 때만 `--commit`)와 종목 목록 3종(`scripts.sync_{kr,us,upbit}_symbol_universe`, 태스크와 같은 시각)을 옮긴 것. 운영자 승인(2026-11-17 채팅 "새로 만들 Dagu 잡의 스케줄 등록 승인", hk:doc consult/2026-11-17/at-go-1117-fable52)으로 OCI Dagu 에 **등록됨**. 레포 파일은 사본이며 어떤 배포 단계도 적용하지 않는다. 명령 안에서 셸 변수를 쓰지 않는다(Dagu 가 `${VAR}` 를 먼저 펼칠 수 있다). `docker run --init` 으로 시간 초과 시 컨테이너도 멈춘다.
  KR 일봉 동기화(`at-batch2-daily-candles-kr`)는 아직 거래 중인 KST 당일 봉을 쓰지 않는다: `DailyCandleSyncService._sync_kr` 가 KIS·Toss 양쪽 행에서 KST 봉 날짜가 실행 날짜(`today_kst()`)와 같거나 늦은 행을 버리고 실행마다 한 번 로그를 남긴다. 16:30 KST 실행은 과거 날짜를 다시 쓰고, 화–토 07:10 KST 추가 실행이 전일 정산 봉을 확정한다. US·crypto 경로는 바뀌지 않았다. 이 컷오프는 `sync_one` 을 쓰는 모든 KR 경로(예약 실행·`scripts/backfill_daily_candles.py`·`forecast_service._backfill_daily_candles`)에 적용되며, 같은 날 해소는 다음 날 확정 봉까지 미뤄진다(운영자 결정 hk 6245 댓글).
- **US 일봉 동기화 source lanes (hk 6634)**: `DailyCandleSyncService`는 US target을 KIS와 Toss lane에 교대로 배정하고, lane별 동시성 및 요청 예산을 따로 둔다(KIS `HHDFS76240000` 최대 10/s, Toss `MARKET_DATA_CHART` 최대 5/s). Toss 공식 그룹 상한은 20/s이며 이 로컬 예산은 hk 6655/6669의 cross-process Redis 예산 전까지 공유 chart caller와 함께 보수적으로 유지한다. 한 symbol은 배정된 lane, 아직 시도하지 않은 다른 lanes, Yahoo 순으로 진행하며 source lane은 symbol당 한 번만 호출한다. Yahoo 동기 호출은 event loop 밖에서 실행하고, 빈 응답은 오류가 아니라 no-data로 처리한다. 한 symbol에 저장하는 봉은 선택된 단일 source만 사용하며 Toss 저장 source는 기존 `toss_fallback`을 쓴다. 조회는 병렬로 하되 `DailyCandlesRepository`의 US upsert는 chunk 단위로 직렬화하고 commit한다. KR·crypto 흐름은 이 병렬화에 포함되지 않는다.
- 기존 `*_candles_1d`·`*_symbol_universe`·뉴스 테이블은 서빙용으로 유지하되 덮어쓰기라 학습 입력으로 쓰지 않는다.

### KR 부스팅 베이스라인·동결 대조군 (ROB-1441)

`research/kr_boosting/` — U7-KR. U2 인과 데이터셋으로 `H-admit`·`H-entry-price` 의 LightGBM 베이스라인을
돌려 U5 계약으로 대조군(변경 없는 정책·모멘텀·평균회귀·현금)과 비교하고 게이트 판정을 낸다. 연구 전용:
`app` import·DB·브로커·스케줄러 0. 판정과 수치는 `research/experiments/reports/rob-1441-kr-boosting-baseline.md`.

- 🔴 **ML 의존성은 `pyproject.toml` 에 넣지 않는다**: `research/kr_boosting/requirements-ml.txt` 별도 환경. LightGBM 은 `train.py` 안에서만 지연 import 한다(테스트가 강제).
- 🔴 **2023-2024 는 sealed test 가 아니다**: 노출 감사(`exposure_audit.py`) 결과 입증 불가라 진단 전용이고, 게이트에 쓰지 않는다. 그 읽기는 k 로 계수했다. 시험은 prospective seal 이며 미개봉이다. `read_rows` 는 2023 이후 읽기를 기본 거부하고, `run.diagnostic()` 만 함수 안에서 동결 번들을 확인하고 claim 을 남긴 뒤 1회 읽는다(행이 아니라 export 디렉터리를 받으므로 claim 전에 호출자가 봉인 행을 쥘 수 없고, 등록되지 않은 export 는 look 을 쓰기 전에 거부된다). claim 을 지우고 다시 읽으려면 look 을 먼저 계수한다. `validate` 는 claim 이나 diagnostic 결과가 있는 root 와 2022 이후 세션이 있는 panel 을 거부한다.
- 🔴 **`feature_join` 이 모델 피처의 유일한 입력 경로다**: `available_at` 이 결정 시각보다 늦은 행은 거부, 없는 행은 제외·계수. terminal 컬럼은 피처 입력이 아니다. 대조군 순위와 지정가는 세션 t 봉을 직접 읽어 이 가드를 타지 않는다(U2 봉은 세션 16:00 KST 가용, 결정은 t+1 08:30).
- 🔴 **게이트가 STOP 인 가설은 U8 TFT 를 돌리지 않는다.** 게이트 수치를 사후에 바꾸지 말고 바꿀 일이 있으면 새 manifest 버전과 새 시험을 쓴다. 2026-11-02 판정은 두 가설 모두 STOP 이다(k=1).
- 🔴 **모든 단계는 등록된 데이터셋만 받는다**: export 해시가 등록 manifest 의 `dataset_*_kr` 와 다르면 행을 읽기 전에 거부한다. `report` 는 저장 결과의 manifest·동결 번들·export 가 서로 다르면 거부한다.
- 🔴 **pickle 산출물은 `artifacts.py` 로만 읽고 쓴다**: 쓸 때 기록한 sha256(`run_manifest.json`)과 바이트가 다르거나 기록이 없으면 unpickle 전에 거부한다. 변경 탐지이지 인증이 아니므로(둘 다 고칠 수 있는 쓰기 권한자는 통과) `--root` 는 운영자 소유 디렉터리여야 한다.
- 분할은 purge + gap 을 경계마다 **더해서** 적용한다(H-admit 5+5, H-entry-price 25+25). 설정 선택은 Y-1 년으로만 한다.
- 🔴 **종료 지급액은 가정이다**: `delist_resolution.v1` 감사(ROB-1437)는 심볼·상폐일·사건 유형만 확인했고 지급액은 미검증이다. 베이스는 마지막 종가 청산이고, 리포트의 지급액 민감도 표(`payout_exposure.py`)가 그 가정에 걸린 금액을 보인다.
- U5 KR 어댑터는 D3 엔진을 감싸 자체 순위만 쓰고 거래량이 없어서, `simulator.py` 가 같은 계약 타입·체결 모델로 후보 목록과 `VolumeShare` 를 돌린다.
- **런북**: `research/kr_boosting/README.md`. 스케줄 없음(수동 `validate`/`diagnostic`/`report`).

### Upbit KRW 15분 봉 장중 신호 사전등록·과거 재생 (hk 6035)

`research/upbit_intraday/` — 신규 추세 돌파·보유 코인 반등·하방 이탈 세 계열을 마감된 15분 봉만으로 동결 규칙에 따라 재생한다. 연구 전용: `app`·DB·브로커·자격증명·스케줄러·websocket·주문 import 가 없다(정적 시험). 공개 Upbit GET 은 `/v1/market/all`·`/v1/candles/minutes/15` 두 경로만 허용 목록에 있고 URL 을 소켓 전에 검사한다. 원 봉 파일은 해시와 함께 git 밖에 두고 레포에는 `data_manifest.json`·집계만 둔다.

- 🔴 `rules.py`·`evaluate.py` 는 registry 매니페스트(`HK-6035`)가 sha256 으로 핀한다. 바꾸면 새 매니페스트 버전이며 `test` 명령이 `frozen code changed` 로 거부한다. 시험 구간은 한 번만 열린다(`test_look.done`); 다시 열려면 registry look 을 먼저 추가한다.
- 🔴 봉 없는 슬롯(무거래)은 NaN 이며 채우지 않는다. 진입 봉이 없는 신호는 결과에서 빼고 건수를 센다. 생존 편향(상장폐지 마켓 없음)·경고 이력 부재는 보고서가 방향과 함께 밝힌다.
- 2026-11-22 결과: 세 계열 `NOT_SUPPORTED`(`docs/research/6035-upbit-intraday-signals.md`). 후속 hk 6036(라이브 shadow 기록기)은 신호 효과 가정 없이 발화·미발화·체결 가능 가격의 전향 기록 범위다. 이 연구는 어떤 주문·알림·정책도 바꾸지 않는다.

### Upbit 녹화 호가 주문 방식 재생 — 테이커 vs 지정가 대기 (hk 6024)

`research/upbit_book_replay/` — pi 의 fillwire Upbit 공개 녹화 파일(`/var/lib/fillwire-rec/recordings/upbit/<UTC 날짜>/<마켓>.jsonl[.gz]`, DB 아님)을 읽어 5분 격자 결정마다 `taker_now`·`join_touch`·`inside_tick`·`wait_then_cross`(60초 대기 후 전환)를 크기(100k/1M/5M KRW)·방향별 독립 반사실로 재생하고, 실행 비용(미체결분은 지평의 반대편 최우선으로 완료)·체결률·가격 개선·체결 후 마크아웃을 낸다. 연구 전용: 파일 읽기만 하고 `app`·DB·브로커·네트워크·스케줄러 import 가 없다(정적 시험). 출력은 레포와 녹화 루트 밖이어야 한다(CLI 가 거부).

- 🔴 **호가 터치는 체결이 아니다.** 체결은 셋뿐이다: 도착 프레임(결정 + 1초 이후 첫 프레임)의 표시 수량 테이커 소진, 지정가를 엄격히 넘은 반대편 시작 기록 체결(`through`), 같은 가격의 반대편 시작 체결이 도착 때 앞에 있던 표시 수량을 먼저 소진한 뒤의 초과분(`queue`, 앞선 취소 무시). 단절 중·만료 이후는 체결 없음, 모르는 값은 빈 값이다.
- 🔴 대조 모드(`execsim_parity=True`: 큐 규칙 끔, 관통은 어느 편이든)의 `taker_now` 는 fillwire `cmd/execsim -venue upbit`(8359ec8) `through` 와 같은 체결을 낸다(합성 골든 `tests/fixtures/upbit_book_replay/`). execsim 은 BTC/ETH/SOL/XRP·테이커 계획만 받으므로 대기 전략과 `KRW-USDT` 는 이 재생이 맡는다.
- 사전등록 `HK-6024`(sealed, k=0): 탐색 2026-11-17~23(기술 통계, 열람 아님), 간격 11-24~29, 전향 시험 2026-11-30~12-13 을 2026-12-15 01:00Z 이후 한 번만 연다. `PREREG.md`·`cli.py`·`records.py`·`replay.py`·`metrics.py`·`ticks.py` 는 매니페스트가 sha256 으로 핀하고, `test` 는 핀 불일치·조기 실행·registry 에 이 매니페스트 해시의 열람이 정확히 하나(k = 1)가 아님·재실행(`test_look.done`)·`--confirm-test-look` 없음을 거부한다. 실행 명령은 `research/upbit_book_replay/README.md`.

### Upbit KRW shadow 순수 규칙 라이브러리 (hk 5888, 5852 설계 §9 T1)

`app/services/upbit_krw_strategy/` — `docs/design/5852-upbit-krw-shadow-strategy.md` 의 유니버스 U1–U5, 두 신호 계열(추세·눌림목), 크기, 청산·익절 사다리, 일일 적격과 `candidate_set_sha256` 을 순수 함수로만 구현한다. 🔴 DB·브로커·네트워크·설정·스케줄러 import 가 없다(`tests/services/upbit_krw_strategy/test_static_boundary.py` 가 import 목록과 import 뒤 `sys.modules` 를 모두 검사). 허용되는 앱 밖 import 는 `app.core.upbit_tick`, `research.crypto_universe.universe`(`Dockerfile.api` 가 이미 싣는 두 파일) 둘뿐이다. 주문·게이트웨이 의도·테이블·일일 잡(T4)은 이 패키지 범위 밖이다.

- **Decimal**: 돈·가격·비율은 전부 `Decimal`(float 는 `TypeError`)이다. 호가 단위는 `app/core/upbit_tick.py` 만 쓰고 표를 다시 정의하지 않는다.
- **U2 제외**: `crypto_exclusion_reason(base, (), cutoff=…)` 의 정적 목록(레버리지·스테이블·래핑 중복)에 `USDT` 를 더한다(F10). 30일 peg 규칙은 USD 종가용이라 KRW 종가에 적용하지 않는다(`closes` 를 넘기지 않는다). `PAXG` 는 연구 함수와 같이 유지된다.
- **날짜**: `asof` = 09:10 KST 발행 슬롯의 UTC 날짜, 가장 최근 완결 일봉 `C_0` 의 시가 날짜 = `asof − 1일`. `C_k` 는 달력 일 기준이고 `C_0..C_60` 중 하루라도 없으면 `NO_SIGNAL`(앞 값 채우기 없음).
- **RSI14**: pandas 를 import 하지 않는 Decimal 구현이며 ROB-1382 `_calculate_rsi_series` 와 같은 재귀(첫 차분이 0 으로 바뀐 뒤 `ewm(alpha=1/14, min_periods=14, adjust=False)`, `avg_loss == 0` 이면 `None`)다. 같은 산식임은 `test_signals.py` 의 pandas 동치 테스트(1e-9)가 고정한다. 신호는 `C_60..C_0` 61개 창 위에서 계산한다(설계가 창 길이를 정하지 않아 R60 에 필요한 창을 그대로 썼다).
- **모르는 값은 0 이 아니다**: NULL `quote_volume`·30일 창의 빠진 날은 `liquidity_unknown`, 호가가 없으면 청산 판정은 `hard_stop_unverified`, 결측 R60 은 `trend_unverified` 로 보고하고 청산·진입하지 않는다.
- **`candidate_set_sha256`** (hk 5931): 마켓별 `{eligible, reason_code, turnover30_median_krw, turnover30_sum_krw, liquidity_rank, tie_break_key, last_close_krw}` 와 `asof`·`rules_version`·`u0_sha256` 의 정규 JSON sha256. 슬롯 선택이 읽는 30일 거래대금 합·순위(적격 마켓만, 아니면 null)·동률 키(마켓 코드)가 모두 봉인된다 — 합만 달라져도 해시가 바뀐다. `u0_sha256` 은 멤버십 해시이고 컷 순서는 `u0_ordered_sha256` 이 따로 고정한다. 설계 문서의 "중앙값·종가만" 문구와 코드가 다르면 dots 리뷰(5908 B3)를 따랐고 문서는 hk 5930 이 고친다.
- **경고·보유 상태 (hk 5931)**: `market_warning` 은 닫힌 어휘다 — `NONE` 만 적격, `CAUTION` 은 `market_warning_caution`, 빈 값·null·그 밖의 값은 `market_warning_unknown` 으로 fail-closed. `select_entries` 는 보유 마켓을 신호·적격 행이 없어도 결과에서 빼지 않는다(`held=True`, 적격하지 않으면 `held_not_eligible`, `eligibility_reason` 에 현재 U 판정). 보유 마켓의 매수 의도는 여전히 없다. 이 열은 hk 6026 이후 `market_event.warning` 의 유의 투영이며(주의는 `market_event.caution`), `upbit_krw_strategy` 의 판정 의미는 바뀌지 않았다.
- **`candidate_set_sha256` 골든**: 정규 JSON(키 정렬, 구분자 `,`/`:`, ASCII) 의 sha256, 십진수는 지수 없는 정확한 문자열. 골든은 `tests/services/upbit_krw_strategy/golden_candidate_set.json`(리터럴 JSON 의 해시를 코드와 독립적으로 대조).
- **Upbit 시장 경보 상태 — `market_event` (hk 6026)**: Upbit 는 2024-11-20 부로 `GET /v1/market/all` 의 `market_warning` 필드를 없애고 `market_event: {warning: bool, caution: {<TYPE>: bool, ...}}` 로 대체했다(근거: docs.upbit.com/kr/changelog/mytrade_market_warning_deprecated_11_20, 필드 정의 docs.upbit.com/kr/reference/list-trading-pairs 2026-07-29 판, 주의 의미 고정 docs.upbit.com/kr/changelog/market_event 2026-01-29: 주의/경고/위험 어느 단계든 경보가 있으면 true). `warning` 은 유의, `caution` 은 주의이며 타입 이름은 Upbit 가 보낸 그대로 보존한다(우리가 목록을 닫지 않는다).
- **경보 저장과 닫힌 상태**: `upbit_symbol_universe.market_event` JSONB + `market_event_observed_at` TIMESTAMPTZ(마이그레이션 `20261122_hk6026_market_event`, 추가형·백필 없음, 운영자가 적용). `market_warning` 열은 이제 `market_event.warning` 의 유의 투영일 뿐이다(warning→`CAUTION`, false→`NONE`, 없음/판독불가→`UNKNOWN`); 주의는 그 열에 들어가지 않는다. Upbit 가 말하지 않은 시장에 `NONE` 을 쓰지 않는다. `app/services/upbit_market_event.py` 가 시장마다 정확히 하나의 상태를 낸다 — `none` / `warning` / `caution:<TYPE,...>` / `unknown`(market_event 없음·판독 불가) / `stale`(관측이 `MARKET_EVENT_STALE_AFTER`=36시간보다 오래됨; 동기화는 매일 06:15 KST). 신선도는 `market_event_observed_at` 으로만 판정하며 행 `updated_at` 을 쓰지 않는다. `warning` 은 `caution` 보다 우선하고 타입은 표시용으로 남긴다.
- **경보 리더 계약**: 구매측 리더(암호화폐 스크리너·추천·보유 표시)는 `warning`·`unknown`·`stale` 시장을 신규 매수·추가 매수에서 제외하고 `filtered_by_warning`/`filtered_by_unknown_warning`/`filtered_by_stale_warning` 와 `warnings` 로 이유를 보고한다. `caution:<types>` 는 제외하지 않고 후보의 `market_event_state`·`caution_types` 로 표시한다. 비활성(상장폐지·거래정지) 마켓은 기존대로 제외한다. 경보 조회가 실패하면 대화형 스크리닝은 필터를 건너뛰고 `warnings` 에 남기며, 암호화폐 스크리너 스냅샷 빌드는 `market_warning=false` 를 지어내지 않고 실패한다(스냅샷 행의 유의 플래그는 이제 실제 상태에서 온다 — 이전에는 finalize 가 지워 항상 false 였다). 읽기 모델 `app/services/upbit_public_read_model/market_warnings.py` 는 DB 만 읽고(읽기 시점 HTTP 없음) 엔트리마다 `state`·`caution_types`·`observed_at` 과 레거시 `warning` 을, 블록 `meta.fetchedAt` 은 가장 최근 관측 시각을 낸다 — 오래된 관측은 `stale` 이며 fresh 로 읽히지 않는다(2026-02-21 데이터가 fresh 로 보이던 dots 관측의 원인). `get_crypto_catalysts` 의 `market_warnings` 블록은 유의와 주의를 함께 싣는다.
- **암호화폐 거래소 공지 수집 (hk 6787)**: 수동 CLI `python -m scripts.collect_crypto_notices [--pages N] [--dry-run|--commit]` 는 Upbit `api-manager.upbit.com/api/v1/announcements` 와 Bithumb `feed-api.bithumb.com/v1/notices`(종목 목록은 `api.bithumb.com/v1/market/all`; 2026-11-29부터 `api.bithumb.com/v1/notices`가 feed 호스트로 302를 주므로 리디렉트를 따르지 않고 feed 호스트를 직접 호출, hk 7193) 를 읽어 `MarketEventsRepository` 로만 `market_events` 에 저장한다. Upbit 는 `category=all`(안내·거래·입출금·마켓추가 등 전 카테고리; `category=notice` 는 안내만 주므로 쓰지 않는다. hk 7423) 과 `Referer: https://upbit.com/` 를 보내며 매 실행 1페이지부터 조회한다. `fixed_notices` 는 페이지 경계와 별도로 ID 중복 제거 후 처리하고, 일반 페이지의 모든 행은 저장 여부와 무관하게 처리한다(저장된 ID 뒤에 놓인 새 공지도 수집). 페이지에 새 ID 가 하나도 없으면(저장된 공지만 있으면) 그 시점에서 더 오래된 페이지 조회를 멈춘다. 공지 유형은 실제 제목으로 검증된 구절만 매핑한다(예: "거래 유의 종목 지정"→`warning_designation`, "출금 일시 중단"→`deposit_withdrawal_suspend`, "마켓 디지털 자산 추가"→`listing`). 원본 `category` 는 `raw_payload_json` 에 남긴다. `--pages` 는 1..20 이고 기본 5다. 제공자별로 독립 commit/rollback 하며 한쪽 실패가 다른 쪽 수집을 막지 않는다. 상한 때문에 전체 창에 닿지 못한 경우 실패로 바꾸지 않고 결과에 `truncated=true`, 사용한 `page_cap`, `older_history_uncollected=true` 를 보고한다. Bithumb 은 `count=20` 으로 조회하고, 20개 창에서 저장 ID 를 만나지 못하면 같은 방식으로 가능한 누락 범위를 보고한다. 기본은 dry-run이며 저장은 `--commit`만 한다.
  - 출처는 `upbit_notice`·`bithumb_notice`, 카테고리는 `crypto_exchange_notice`, 시장은 `crypto`다. `source_event_id` 는 Upbit `id` 와 Bithumb `pc_url` 의 공지 번호다. Upbit `first_listed_at` 과 Bithumb `published_at`(Asia/Seoul 해석)을 제공자 생성 시각으로 저장하고, `listed_at` 이 다를 때만 Upbit 제공자 수정 시각을 저장한다. Bithumb `modified_at` 은 제공자 수정 시각이다. `first_received_at` 은 최초 insert 에서만 저장된다. 원본 카테고리는 payload 의 `categories` 배열에 보존된다.
  - 심볼은 제목의 유일한 명시 괄호 ticker 가 Upbit universe(Upbit 공지) 또는 Bithumb 공개 market list 에 정확히 존재할 때만 기록한다. 이름 매칭이나 여러 ticker 중 선택은 하지 않는다. 공지 kind 는 제목·카테고리의 닫힌 phrase 규칙만 적용하며 미인식은 `other`다: `listing`, `delisting`, `warning_designation`, `warning_release`, `deposit_withdrawal_suspend`, `deposit_withdrawal_resume`, `other`.
  - 제공자 응답을 받은 시각을 관측 시각으로 쓴다. 원문 hash 가 바뀌면 같은 제공자 이벤트의 트랜잭션 잠금 아래 기존 `market_event_revisions` 경로에 append 후 현재 행을 갱신하고, 더 오래된 관측은 최신 행을 덮지 않는다. hash 가 같으면 아무것도 쓰지 않는다. Bithumb 은 최대 20개 반환 행을 모두 살펴 저장 ID 뒤의 공지 수정도 확인한다. 고정 HTTPS host allowlist, redirect 거부, JSON media type 및 typed fetch 오류를 사용하고 각 제공자 오류가 있으면 CLI 는 두 수집 결과를 출력한 뒤 1로 종료한다. 미등록 Dagu 사본은 `deploy/dagu/at-crypto-notices/` 에 5분 간격으로 둔다. 이 작업은 스케줄을 등록하지 않는다.
  - **Fillwire 권한(hk 9607)**: `at_marketdata_writer` 는 `market_event_revisions` 에 SELECT·INSERT 및 `market_event_revisions_id_seq` 에 USAGE 를 가진다. 개정 기록은 append-only 트리거로 보호되며 UPDATE·DELETE 권한은 없다. `market_events` 에서는 공지 upsert 가 갱신하는 `title`, `event_date`, `symbol`, `release_time_utc`, `release_time_local`, `source_timezone`, `time_hint`, `status`, `source_url`, `raw_payload_json`, `fetched_at`, `provider_created_at`, `provider_created_raw`, `provider_updated_at`, `provider_updated_raw`, `updated_at` 열에만 UPDATE 를 가진다. 추가 BEFORE UPDATE 트리거가 writer 그룹의 행 변경을 `upbit_notice`·`bithumb_notice` 원천으로 제한하고 행의 `source` 변경을 거부한다. 따라서 DART 등 다른 원천의 현재 행은 이 권한으로 바뀌지 않는다. `first_received_at` 은 최초 삽입 전용이다. 공지 normalizer 는 publication 필드나 `category`/`market` 을 보내지 않는다. 권한은 `at_marketdata_writer` 와 `fillwire_marketdata_login` 이 모두 있을 때만 부여되고, 없으면 `Market-data grants skipped` 경고 후 건너뛴다. 복구 절차는 [Fillwire writer 계약](../contracts/market-data-writer.md)에 있다. 마이그레이션은 `20261221_hk9607_notice_grants` 다.

### 종목 선별 연구 하네스 (ROB-1474)

`research/stock_selection/` — KR·US·Upbit KRW의 일별 횡단면 순위 연구. 공개 무인증
시세 GET과 해시 검증된 로컬 CSV만 사용하며 DB·계좌·주문·스케줄러 연결은 없다.
CLI `fetch`/`build`/`evaluate`/`forward`/`score`는 수동이다. ML 의존성은 별도
`requirements-ml.txt`, LightGBM은 학습 함수 안 지연 import만 허용한다.

- 피처는 마감 시각까지, 라벨은 공통 거래소 세션 t+h. 결측/기업행위 교차 결과는
  unknown이며 미래 결과의 유무로 오늘 유니버스를 고르지 않는다. purge 10세션 +
  embargo 10세션을 더하고 모델·기준선에 동일 평가 날짜/채점기를 쓴다.
- forward는 날짜 prefix만 읽고 파일을 덮어쓰지 않는다. score는 저장 당시 입력
  prefix 해시와 대조하여 과거 시세 수정이 있으면 거부한다.
- `prediction_at`·`data_cutoff`·`label_kind=statistical_close_to_close`와
  `execution_label=null`을 기록한다. close(t)는 통계 기준점이며 예측 후 최초 거래가능
  가격에서 시작하는 실행 라벨과 섞지 않는다. pending·상폐·결측 결과는 0으로 채우지 않는다.
- 공개 과거 스냅샷은 당시 관측 vintage가 아니다. 결과는 **survivor-only/bounded
  diagnostic**으로만 보고한다. KR/US close×volume은 실제 거래대금이 아닌 추정치다.
  시장 전체 readiness/실행 성과로 승격하지 않는다. 데이터·모델·행별 결과는
  gitignored cache, 실험 사전등록과 k는 `research/experiments/`에 둔다.
- 런북: `research/stock_selection/README.md`, 보고서:
  `research/experiments/reports/rob-1474-stock-selection.md`.

### KR get_quote 장전 응답 (hk 6300)

`get_quote`의 KR 응답은 KRX 정규장 개장(09:00 KST) 전(`data_state: premarket_unavailable`)에 전일 이월 봉을 쓴다. 이때 `open`/`high`/`low`는 `krx_ohlcv_basis: "carried_previous_close"`로 표시하고 `volume`/`value`는 `null`로 둔다(0 체결 수로 읽지 않는다). NXT 호가를 가격으로 쓰는 것은 `nxt_tradable: true`인 종목뿐이며, 그 경우 `nxt_trade_state: "no_trade_observed"`를 남긴다. 그 밖의 종목은 `price_usable: false`다. 날짜만 있는 `price_as_of`(KST 자정, 일봉 날짜)는 장전 경로에서 fresh가 아니며 `price_as_of_kind: "date_only"`와 `price_unavailable_reason: "date_only_price_asof"`를 준다. 정규장 KR 응답의 형태는 바뀌지 않았다. 이 필드를 읽는 앱 내부 소비자는 `order_preflight`(`price_freshness`가 `fresh`가 아니면 거부, 키움 모의 경로 `kiwoom_mock_place`·`orders_kiwoom_variants`가 공급)와 `auto_approve_price_fallback`(`is_stale_price`·`data_state`)이다.

### KR get_quote 가격 종류 (hk 6498)

KR `get_quote`의 대표가(`price`)는 `price_kind`로 어떤 근거인지 밝힌다: `last_trade`(세션 안 마지막 체결), `mid`(양쪽 호가가 모두 있는 중간가), `expected`(예상체결가, 동시호가 구간에서만), `unavailable`(판단 불가, 사유 `price_kind_reason`). 예상체결가는 **연속매매 중에는 대표가가 되지 않는다**(장전 NXT `nxt_pre`, NXT 애프터 `nxt_post`, KRX 애프터 포함). 한쪽 호가만 있으면 가격이 아니다. 세션을 알 수 없으면 `unavailable`이며 추측하지 않는다.

- 예상체결가는 항상 `expected_price`(와 `expected_price_venue`) 필드에 따로 남는다. 같은 값이 `price`로 복사되는 것은 `price_kind=expected`(동시호가)뿐이다.
- `venues`는 읽은 시장마다 `best_bid`·`best_ask`·`observed_at`(호가 시각)·`expected_price`와, 체결이 있으면 `last_trade_price`·`last_trade_at`을 싣는다. 현재 `get_quote`는 NXT 호가만 읽으므로 `venues`에는 `nxt`만 나온다.
- 체결은 KIS 분봉(`inquire_minute_chart`, NX, 1분)의 거래량이 있는 가장 최근 봉에서 읽는다. 봉 종가가 체결가, 봉 시작 시각이 체결 시각(분 단위)이다. `inquire-price`(FHKST01010100)는 체결 시각을 주지 않으므로 쓰지 않는다. 체결 시각은 세션 시작(`nxt_pre` 08:00, `nxt_post` 15:40 KST) 이후이면서 현재 시각 이전이고, 현재 시각보다 5분(`TRADE_MAX_AGE`, 호가 신선도 기준과 같음) 이내여야 세션 안 체결로 친다. 그 밖이면 `mid`로 내려간다. 읽기 실패도 체결 없음이다.
- `price_kind`가 `expected`이면 `is_stale_price: true`, `price_freshness: "unavailable"`, `price_usable: false`, `price_unavailable_reason: "expected_price_not_order_basis"`다. 주문 근거로 쓰지 않는다. `order_preflight`(키움 모의 `fetch_kr_quote_for_preflight`)와 `auto_approve_price_fallback`(`classify_kis_quote`)은 이 값을 거부한다.
- 정규장 KRX 기본 경로(`data_state: fresh`, NXT 오버레이 없음)는 `price_kind: "last_trade"`, `price_session: "regular"`를 더한다. 그 밖의 기본 경로(장전·장마감)는 `price_kind: "unavailable"`과 사유 `premarket_unavailable` 또는 `krx_market_closed`를 더한다. 다른 키의 값과 형태는 그대로다.
- KRX 동시호가 구간(08:30–09:00, 15:20–15:30 KST, 거래일)에는 `get_quote`가 KRX 호가를 한 번 더 읽어 `price_session: auction`으로 판정한다. 이때 예상체결가가 있으면 `price_kind: expected`이고 주문 근거가 아니다. 호가 읽기가 실패하면 기존 기본 경로를 그대로 둔다.
- 순수 선택 규칙은 `app/services/kr_quote_price.py`, 테스트는 `tests/services/test_kr_quote_price.py`·`tests/mcp_server/test_kr_quote_price_kind.py`다. 시장 개장 사실(동시호가 시각, NXT 경계)은 이 PR 에서 거래소 공지로 확인하지 않았다. 장후 NX 분봉의 시장 코드와 봉 시각 의미는 `[unverified]`이며 운영자 스모크로 확인한다. US 시세, Go 수집기, 주문 도구 자체는 이 계약의 범위 밖이다. 주문 가격 계산(`order_validation._premarket_nxt_price_for_kr`)은 아직 `expected_price`를 쓰며 별도 결정이 필요하다.

### KR get_quote 장후 시세 기준 (hk 6756)

KRX 애프터마켓 중 `krx_prev_close`는 현재 quote의 `price`나 혼합 일봉 OHLCV에서 가져오지 않는다. KIS J 분봉의 당일 15:30 종가매매 봉에서 `close`를 읽고 `krx_prev_close_source="kis_krx_1530_closing_bar"`와 `krx_prev_close_as_of`(봉 시각)를 함께 낸다. 해당 증거를 얻지 못하면 두 provenance 필드와 `krx_prev_close`는 null이고, 현재 애프터 가격으로 대체하지 않는다. `change_pct`는 이 KRX 종가를 분모로 계산한다.

장후 quote는 `session_ohlcv`에 `regular`, `krx_after`, `nxt_post` 별 `open`/`high`/`low`/`close`/`volume`/`source`/`as_of`를 제공한다. 세션은 `session_segment_of`의 KRX J/NXT NX 분봉 분류를 따른다. KRX 15:30 종가매매 봉은 research 저장용 라벨에서는 `UNKNOWN`이지만, quote의 정규장 종가 및 정규 세션 집계에는 포함한다. 이 값은 상위의 기존 OHLCV 키를 제거하거나 정규장 응답을 바꾸지 않는다.

NXT 애프터 중 `venues`는 NXT와 KRX 각각의 best bid/ask, 관측 시각, 예상체결가, 제공된 경우 세션 내 마지막 체결을 담는다. KRX venue의 마지막 체결은 KST 당일 16:00 이상, 현재 시각 이하인 경우에만 낸다. KRX 호가 조회 실패는 quote 전체 실패가 아니다. quote 시간 분류는 KRX 애프터 16:00–20:00, NXT 연속 애프터 15:40–20:00이다. research `session_segment_of`의 NTX 분봉도 15:40부터 `NXT_POST`로 표지한다(hk 7625, KIS NX frame은 NXT 전용). 정규장 quote 결과와 필드는 바이트 동일하게 유지한다. 세션 OHLCV는 독립 `get_quote` 호출에서만 가져오고, 각 venue의 분봉 조회는 해당 세션 창과 페이지 상한으로 제한되며 총 읽기 시간도 제한한다.

ROB-888 주석도 같은 근거를 설명한다: 장후 KRX 종가는 overlay 전 `price`를 보존해 얻지 않고 15:30 J 분봉에서 얻는다.

### KR get_quote 기본 경로 시각 (hk 8192)

KR `get_quote`의 KRX 기본 경로(장전·NXT 오버레이·KRX 동시호가 경로를 제외한 나머지)에서 기준 가격 `price`는 KIS 일봉 행의 종가다. 일봉 행은 날짜만 주므로 그 날짜의 KST 자정은 체결 시각이 아니다. 이 시각을 `price_as_of`로 두고 `fresh`라고 보고하지 않는다.

- 체결 시각은 KIS 분봉(`inquire_minute_chart`, `J`)에서 **거래량이 있는 가장 최근 봉**의 시작 시각(분 단위)으로 얻는다. 같은 세션 날짜이고 현재 수신 시각 이하일 때만 쓴다. 다른 날짜나 미래 시각은 쓰지 않는다. 읽기 실패도 체결 시각 없음이다.
- 체결 시각이 있으면 `price_as_of`와 `last_trade_at`에 그 시각을 쓰고 `price_as_of_kind: time`, 신선도는 기존 날짜 규칙으로 판정한다.
- 체결 시각이 없으면 `price_as_of`는 일봉 날짜의 자정으로 남고 `price_as_of_kind: date_only`, `price_freshness: stale`, `price_usable: false`, `price_unavailable_reason: date_only_price_asof`다. 이미 다른 이유로 stale이면 그 이유를 유지한다. `data_state`와 `price` 값은 바꾸지 않는다.
- 세 시각은 분리해서 보고한다. `last_trade_at`(거래소 체결 분, 없으면 null), `received_at`(우리 수신 시각, KST ISO), `session_date`(일봉 행의 KST 날짜).
- 장전(`premarket_unavailable`), NXT·KRX 장후 오버레이, KRX 동시호가 경로는 이 규칙을 적용하지 않는다(기존 동작 그대로).


### get_orderbook 암호화폐 시각·시장 추론 (hk 6371)

`get_orderbook(symbol, market=None, venue=None)`의 `market`을 생략하면, KRW-·BTC-·USDT-로 시작하는 심볼은 암호화폐로 해석한다(`app/core/symbol.py::is_upbit_market_symbol`). 그 밖의 심볼은 기존처럼 KR 주식이다. 명시한 `market`은 항상 우선한다. 따라서 `market`을 생략한 `KRW-BTC`가 KR 주식 검증으로 가지 않는다. BTC-·USDT- 심볼은 암호화폐로 해석된 뒤 기존 KRW-only 검증으로 거부된다(`crypto orderbook only supports KRW-* symbols`).

암호화폐 응답(`source="upbit"`)은 다음 시각 필드를 추가로 담는다. KR·US 응답에는 추가되지 않는다.

- `event_at`: Upbit 응답의 `timestamp`(ms)를 UTC ISO 8601로 바꾼 값이다. Upbit 공식 문서(https://docs.upbit.com/kr/reference/list-orderbooks)는 이 필드를 "조회 요청 시각"으로 정의하므로 호가가 바뀐 시각이 아니다. 그래서 `event_at_basis="upbit_query_time"`을 함께 낸다. 값이 없거나 0 이하이거나 파싱할 수 없으면 `event_at=null`, `event_at_basis=null`, `event_at_reason="exchange_timestamp_unavailable"`이다. 우리 시계로 채우지 않는다.
- `depth_basis_at`: 매수·매도 잔량(depth)이 기준으로 한 시각이다. Upbit은 호가를 한 응답 안에 묶어 주므로 `event_at`과 같은 거래소 시각이다. 거래소 시각이 없으면 `null`이고 `depth_basis_reason="exchange_timestamp_unavailable"`이다.
- `first_received_at`: 우리가 제공자 응답을 받은 시각(UTC ISO)이다. 거래소 시각과 별도 필드이며 `event_at`이나 `as_of`를 대신하지 않는다. 수신 시계가 없으면 `null`이고 `first_received_reason="receive_time_unavailable"`이다.

기존 `as_of`(KST)와 `price_as_of_source`, `price_freshness`는 그대로다. 신선도 판정은 `as_of`만 쓴다.

테스트: `tests/test_crypto_orderbook_timestamps.py`(공식 문서 예시 응답 `tests/fixtures/upbit_orderbook/list_orderbooks_KRW-BTC_doc_example.json`을 쓰는 시각 테스트, 시각 누락·잘못된 값, 시장 생략 KRW-BTC, KR 출력에 암호화폐 시각 키가 없음).

### 일봉 저장 쓰기와 값 개정 (hk 7095)

일봉 동기화(`DailyCandleSyncService`)와 읽기 경로의 write-back 은 모두 `DailyCandlesRepository` 를 거친다. 새 봉은 `first_received_at` 과 함께 삽입하고, 기존 봉은 값이 달라지고 소스 우선순위가 허용할 때만 갱신하며 이전 값·새 값을 `public.{kr,us,crypto}_candles_1d_revisions` 에 함께 남긴다. 동일 값 재작성은 아무것도 쓰지 않는다(`ingested_at` 불변). 단 저장된 쓰기가 봉의 정착 시각(KR 20:00 KST, US 그 날짜의 XNYS 정규장 마감, crypto 다음 UTC 자정)보다 이르고, 동기화가 그 시각 이후에 시작한 요청으로 같은 값을 받으면 `confirmation` 개정 1행과 함께 `ingested_at` 을 한 번 올린다. 동기화는 각 제공자 요청 직전 시각을 `fetch_started_at` 으로 싣는다(읽기 경로 write-back 은 싣지 않는다). 계약 정본은 데이터 모델 계약 「일봉 최초 수신과 값 개정」, 읽기는 MCP·분석 계약 `retro_symbol_events` 절이다. 과거 행 소급·분봉·다른 리더·스케줄 변경은 없다.

🔴 **KR 봉 쓰기 (hk 7647)**: `kr_candles_1d` 의 KR 봉은 KST 세션 날짜가 그 실행의 KST 오늘보다 엄격히 앞설 때만 저장한다 — 당일 봉은 장중·애프터마켓 가격이지 정착 종가가 아니고, 위 20:00 KST 정착 시계가 그 값을 정착으로 읽는다(hk 7647 감사: 105,560 2026-12-01 행 151,000 vs KRX 정규장 종가 150,100; 11-30 에 351 후보 중 269 가 20:25 값과 다음 날 정착 값이 달랐다). 정본은 순수 헬퍼 `app/services/daily_candles/kr_daily_bars.py` 이고 네 writer 가 모두 그것을 쓴다: 일봉 동기화(위 단락의 `DailyCandleSyncService`), 읽기 경로 write-back `read_service.write_back_kr`·`market_data_indicators._cache_first_kr`, `kr_candles_1d` 에 직접 쓰는 운영 수집기(Kiwoom Stage 2·NHPLUG live periods). 읽기 경로는 **저장만** 거르고 호출자에게는 라이브 프레임(당일 봉 포함)을 그대로 돌려준다. 🔴 읽기 게이트도 같은 규칙을 따른다: `cache_is_fresh_equity`(`read_service.py`; 소비자 `cache_first_kr`·`market_data_indicators._cache_first_kr`·`get_holdings` 배치 프리페치 `portfolio_holdings.py`)는 `SETTLED_ONLY_EXCHANGES`(XKRX)에서 최신 **정착** 세션(오늘 이전 마지막 XKRX 세션)을 신선 기준으로 쓴다. 저장소가 전일 봉까지인 것은 결손이 아니라 계약이므로, 장 마감(15:30 KST) 뒤에도 `get_ohlcv(day)` 와 지표 경로는 캐시를 서빙하고 라이브 KIS fetch 로 떨어지지 않는다. 🔴 단 **가격**으로 쓰는 호출은 완화를 받지 않는다: `get_holdings` 의 종목별 현재가 보강(`portfolio_holdings.fetch_equity_price`)과 그 요청 범위 배치 프리페치(`_prefetch_kr_candle_frames`)는 `cache_first_kr(..., require_latest_closed=True)`/`install_kr_batch_cache(..., require_latest_closed=True)` 로 최신 마감 세션 규칙을 유지해, 장 마감 뒤에는 전일 종가를 현재가로 덮어쓰지 않고 **보유 종목마다 라이브 KIS 시세로 내려간다**(as-of 없는 값으로 평가액·손익을 재계산하지 않는다). 그래서 장 마감 뒤 `get_holdings` 는 보유 수만큼 라이브 시세 호출이 늘어난다 — 의도된 가격 의미이며 캐시 완화 대상이 아니다. US(`XNYS`)는 당일 종가가 정착이므로 규칙이 그대로다. 같은 날 봉이 저장소에 도달하지 않으므로 개정 행도 생기지 않는다. 정착된 봉은 다음 KST 날짜의 실행(07:10 동기화 포함)이 쓴다. 테스트 `tests/unit/services/daily_candles/test_kr_daily_bars.py`·`tests/test_get_ohlcv_day_db_first.py`·`tests/unit/mcp_server/tooling/test_market_data_indicators_cache_first.py`.

### US 장전 전향 기록 — 가격·가격+이벤트·대조군 신호 (hk 7360)

`app/services/us_premarket_forward/`(규칙·읽기·쓰기·서비스), 수동 CLI
`scripts/us_premarket_forward.py`(`record`·`label`, 기본 드라이런, `--commit`만 쓴다),
미등록 Dagu 사본 `deploy/dagu/at-us-premarket-forward/`(판단 시각 20분 뒤 실행 세 개와 매일 21:00 ET에 최근 5일을 다시 보는 라벨 한 개).
🔴 주문·승인·원장·브로커·MCP·라우터·태스크 경로를 import하지 않는다(정적 테스트). 스케줄러 등록 없음.
규칙 정본은 `rules.py`이며 `RULE_SHA256`이 모든 신호 행에 남는다. 상수를 바꾸면 해시가 바뀐다.

- **판단 시각**(뉴욕 벽시계, 평일 XNYS 거래일만): `pre` 08:00 ET(`US_PRE`), `regular` 09:35 ET(`US_REGULAR`),
  `post` 16:05 ET(`US_POST`). 거래일이 아니면 `skipped`, 판단 시각이 아직 오지 않았으면 `refused`(쓰기 0). 판단 시각 뒤 20분
  (`SETTLE_LAG`)이 지나기 전에는 `inputs_not_settled`로 거부한다. 신호는 첫 삽입에서 고정되므로 입력이 정착하기 전에
  읽은 값을 얼리지 않는다.
- **후보**: 당일 US 급등락 관측(`invest_momentum_event_snapshots`, `trading_date` = ET 거래일)의 종목 중
  `snapshot_at`과 `first_received_at`이 판단 시각 이하인 행. 여기에 판단 시각 이전 마지막 스크리너 스냅샷의
  거래대금 상위 30종목(`computed_at` 이하)을 더한다. Benzinga Pro·Benzinga 시장 상승·하락 행
  (`benzinga_pro`·`benzinga_market_movers`)은 후보도 점수도 진입 입력도 아니다(사후 가격 반응).
- **가격 점수 A**: 판단 시각 이하에 받은 가장 최근 후보 행의 `change_rate`(%). 그 행이 없으면 스크리너의
  `change_rate`(전 거래일 기준)를 `screener_prior_day`로 쓴다. 둘 다 없으면 `no_price_score`로 진입 없음.
- **이벤트 B**: 사건이 *그 판단 시각에 쓸 수 있을 때만* 사용한다. 조건(모두): 제공자 발표 시각이 직전 정규장
  종가(판단 시각이 오늘 정규장 마감 이후면 오늘 마감) 초과 판단 시각 이하, 우리 최초 수신(`first_received_at`) 판단 시각 이하, 판단 시각 이후에 관측된
  정정(`market_event_revisions.observed_at > 판단`)이 없음. 원천은 두 개다. Benzinga 실적(`source='benzinga'`,
  `category='earnings'`, 발표 시각은 원문 시계를 뉴욕 시각으로 읽는 hk 7300 매핑; `dmh`·시각 없음은 제외),
  SEC 8-K Item 2.02(`source='sec'`, 접수 시각 `published_at`이 초 정밀도일 때만, 형식 8-K·8-K/A).
  🔴 Benzinga 뉴스(hk 6511)는 이번 기록에 넣지 않았다(뉴스 원천의 종목 관련성·수신 규칙을 확인하지 않음).
- **진입 B**: `A`와 같은 가격 임계값(5%) AND 사용 가능한 이벤트 하나 이상.
- **진입 C**: 가격만 쓰는 별도 임계값 `ARM_C_THRESHOLD_PCT`. 🔴 값이 정해질 때까지 `None`이며 C 행은 기록되지
  않는다(`arm_c: not_recorded:arm_c_unconfigured`). 값은 hk 7300 이력에서 B의 진입 빈도에 맞춰 사전 등록한 뒤 넣는다.
- **진입 가격**: 판단 시각 이하에 *완결*되고 판단 시각 10분 이내이며 첫 수신이 판단 시각 이하인 같은 구간(`US_PRE`
  등)의 마지막 1분봉 종가(같은 시작 시각의 거래소가 둘이면 거래소 이름 순으로 앞선 것). 없으면 `no_recent_bar`, 가격 0으로 채우지 않는다.
- **결과 라벨**: 진입 거래소·구간과 같은 봉만 쓴다. 호라이즌 `5m`·`30m`·`120m`는 판단 + h에 끝나는 봉의 종가,
  `session_close`는 구간 마지막 봉의 종가다. 구간 끝을 넘는 호라이즌은 값이 아니라 `window_crosses_session_end`다.
  라벨은 호라이즌 끝 + 15분 이후에만 쓴다(그 전에는 대기). 봉 결측(`exit_bar_missing`·`no_recent_bar` 등 coverage
  사유)의 `unmeasured` 라벨은 호라이즌 끝 + 5일(`LABEL_FINAL_AFTER`) 뒤에만 쓴다. 그 전에는 다음 실행이 다시 시도한다
  (수집기 장애 복구 여지). 구간 초과 같은 구조적 사유는 즉시 쓴다. 이 창은 수집 정착의 증명이 아니라 시간 창이다.
  `label --days-back 5`가 최근 5일을 다시 본다. 구간 끝은 `US_PRE` 정규장 개장, `US_REGULAR` XNYS 마감
  (조기 폐장 반영), `US_POST` 20:00 ET다.
- **식별자**: `signal_id = uuid5(전략 버전, 판단 시각, 종목, 대조군)`. 같은 판단을 다시 실행해도 같은 값이며, 나중에
  hk 7314가 같은 신호를 모의 계좌에 나눠 줄 수 있다.
- **저장**: `research.us_premarket_forward_signals`(판단·대조군 행, 키 `signal_id`와 `(전략 버전, 판단 시각, 종목,
  대조군)`), `research.us_premarket_forward_labels`(`(signal_id, horizon)`). 두 표 모두 추가 전용이다. UPDATE·DELETE·
  TRUNCATE는 모든 역할에서 트리거가 거부하고, `at_app`에는 조건부 `SELECT, INSERT`만 준다. 유일한 쓰기 경로는
  `writer.py`(`ON CONFLICT DO NOTHING`, 호출자가 커밋한다). downgrade는 행이 있으면 거부한다.
- **한계**: 1분봉은 수집기가 받은 시각만큼 늦다(`retrieved_at`). 10분 이내 완결 봉이 없으면 진입은 없다. 후보 풀은
  운영 관측에 있는 종목뿐이다. 사건의 정정은 정정 시각이 판단 이후면 쓰지 않는다. 이 기록은 전향 증거이며 정책·
  주문·게이트를 바꾸지 않는다.

### KR 프로그램 매매 수급 — Naver trendProgram 차익·비차익·전체 (hk 8035)

`scripts/collect_kr_program_trading.py`는 Naver 공개 JSON `trendProgram`을 시장(`KOSPI`·`KOSDAQ`)·거래 경로(`KRX`·`NXT`)·기간(`DATE`·`TIME`)별로 읽어 `public.kr_program_trading_observations`에 추가 전용으로 저장하는 수동 수집기다. 기본은 드라이런이고 `--commit`만 쓴다. 주문·계좌·원장·승인·MCP·스케줄 경로와 로그인 세션을 쓰지 않는다. 정적 테스트 `tests/services/test_kr_program_trading_static_guard.py`가 이를 고정한다.

- **출처와 요청**: 호스트는 `stock.naver.com` 하나이고 경로는 `/api/domestic/market/trendProgram`이다(2026-12-02 익명 탐침에서 같은 경로의 `m.stock.naver.com`은 HTTP 404, `stock.naver.com`은 200 `application/json`). 쿼리는 `tradeType`(`KRX`|`NXT`), `krxMarketType`(`KOSPI`|`KOSDAQ`), `bizdate`(YYYYMMDD), `startIdx`(30의 배수), `pageSize=30`, `periodType`(`DATE`|`TIME`)이다. 리다이렉트를 따르지 않고 응답 `Content-Type`이 `application/json`이어야 하며, 요청 사이 최소 1초를 둔다. 404·비 JSON·전송 오류는 실패이며 빈 데이터로 바꾸지 않는다. 이 엔드포인트는 공식 API가 아니므로 형식이 바뀌면 파서가 실패한다.
- **값과 단위**: 차익(`diff*`), 비차익(`biDi*`), 전체(`totalDiff*`) 각각에 매수 금액·매도 금액·순매수 금액(`PureBuyAmt`)이 있다. 금액은 KRW이며 원문 문자열을 `Decimal`로 그대로 저장한다(float 금지). 모든 행은 `매수 − 매도 = 순매수`가 정확히 성립해야 하고, 성립하지 않거나 필드가 없거나 숫자가 아니면 그 행만 거부하고 사유를 센다(0으로 채우지 않는다). 2026-12-01 KOSPI DATE 30행은 전부 성립한다(픽스처 `tests/fixtures/kr_program_trading/`).
- **DATE와 TIME**: `DATE`는 거래일별 행이다. 같은 거래일의 값이 공개 후에도 바뀐다. 증거 저장소는 투자자별 일별 수급이 다음 날 09:42 재조회에서 5~6개 코드가 수정되었다고 기록했고, 2026-12-02 탐침에서 KOSPI 프로그램 DATE 2026-12-01의 전체 순매수는 증거 캡처의 143,197,970,488에서 188,391,549,014로 바뀌었다. 그래서 DATE 행은 재조회마다 다시 쓰고 바뀐 값만 새 개정으로 추가한다. `TIME`은 장중 시각별 행이며 `time`(HHMMSS)이 있고 `basis=provisional`이다. 🔴 **`TIME`은 `bizdate` 인자를 무시하고 현재 세션의 행을 돌려준다**(2026-12-02 탐침: `bizdate=20261201` 요청이 `20261202` 행 30개를 돌려줌). 그래서 과거 거래일의 `TIME` 조회는 어떤 행도 저장하지 않고 `not_found`로 끝난다.
- **페이지**: `totalElements`가 크므로 페이지를 `startIdx`로 넘긴다. 현재 페이지의 가장 오래된 `bizdate`가 목표보다 오래되면 멈춘다(DATE 결과는 최신순). 목록 끝(`last`=true 또는 빈 페이지)에서도 멈춘다. `--max-pages`(기본 20)에 닿고도 끝나지 않으면 `truncated`이며 그 대상은 아무것도 쓰지 않는다. 같은 키가 두 페이지에 나오면 페이지 조작으로 보고 실패한다.
- **저장과 개정**: `kr_program_trading_observations`는 키 `(market, venue, bizdate, period_type, time_bucket, revision_seq)`로 추가 전용이다. `time_bucket`은 DATE에서 빈 문자열, TIME에서 HHMMSS다. 쓰기 전 같은 키의 최신 개정과 내용 해시(`payload_sha256`)를 비교하여 같으면 아무것도 쓰지 않고, 다르면 `revision_seq`를 하나 올려 새 행을 쓴다(A→B→A는 세 개정). 키별 트랜잭션 advisory lock으로 같은 키의 동시 쓰기를 직렬화한다. `first_received_at`은 우리가 그 페이지를 받은 시각이며 재조회가 바꾸지 않는다. `basis`는 DB CHECK가 `TIME→provisional`, `DATE→daily`로 강제한다. DB CHECK는 세 쌍의 순매수 항등식도 강제한다.
- **쓰기 규칙**: 완전히 읽은 대상(`ok`·`not_found`)만 쓰며, 하나라도 `truncated`·`error`·`failed_rows`이면 그 실행 종료 코드는 1이다. 모든 대상을 읽은 뒤 한 트랜잭션으로 쓴다. 쓰기 권한은 `at_app`의 조건부 SELECT·INSERT뿐이며 UPDATE·DELETE·TRUNCATE는 트리거가 모든 역할에 거부한다. downgrade는 행이 있으면 거부한다(마이그레이션 `20261202_hk8035_kr_program_trading`).
- **시각·정체성**: 수신 시각은 우리 시계이고 제공자 발표 시각은 원문에 없다(공급자 시각 열을 만들지 않았다). `source`는 `naver`다. 2026-12-02 익명 탐침에서 KOSPI·KOSDAQ의 KRX와 KOSPI의 NXT 응답(DATE·TIME)이 모두 같은 모양으로 파싱되었고 거부된 행은 없었다. 과거 거래일의 TIME 이력과 NXT·KOSDAQ 페이지 수는 확인하지 않았다.
- **의미**: `diff`는 차익, `biDiff`는 비차익, `totalDiff`는 둘의 합이다. 이 수집기는 해석이나 판단 입력을 만들지 않는다. 점수·정책·주문 입력으로 연결하려면 별도 계약 변경이 필요하다. MCP 도구는 없다.
- **스케줄**: `deploy/dagu/at-kr-program-trading/`는 평일 08–20시 15분 간격의 미등록 Dagu 복사본이다. 등록은 설계 세션의 결정이다.

## 유지 규약

새 기능·안전 경계·계약을 추가하거나 변경할 때에는 관련 분야 계약을 같은 PR에서 갱신하고, 필요하면 루트 `AGENTS.md`의 최소 하드룰과 「계약 찾아보기」 표도 함께 갱신한다.

### ROB-1474 paper-runner daily input producer

`python -m scripts.mock_data_refresh --market us|crypto --root DIR` is a manual,
GET-only file producer, separate from the research public-only fetch harness.
Alpaca active equities / Binance TRADING USDT spot are ranked using completed
20-session median estimated dollar volume / 30-day actual quote volume. Current
membership is observed prospectively; backfilled features never create historical
membership. Immutable generations and a single atomic market symlink publish
`read_bars` CSV/metadata plus candidate history and dated membership hashes.
No orders, DB writes, scheduler registration or deployment. Crypto's explicit
`--cache-dir` runner input retains the legacy `--panel-root` path. Details:
`docs/runbooks/rob1474-mock-data-refresh.md`.

ROB-1474 input maintenance: `scripts.mock_data_prune` previews manual retention
(default seven generations including the protected current target). `--apply`
requires all root readers stopped; refresh shares its market flock. No automatic
cleanup or scheduler. New membership dates omit full source lists; each generation
stores `source_symbols.json` with its manifest hash. US producer consumers require
universe cutoff equal to the prior signal session and record observation time.
Crypto cache consumers require cutoff equal to the requested completed candle.

ROB-1474 successful incremental fetches replace the overlap only for symbols
present in the returned bars, including individual candle withdrawals. A requested
symbol absent from the response retains cached history but is reported as
`refresh_data_unavailable` and excluded from current membership. HTTP/transport
exceptions abort publication; older history and immutable generations remain.

A symbol with any row that `validate_bars` rejects is excluded whole with reason
`malformed_bars` before whole-frame validation; its rows reach neither `bars.csv`
nor `candidates.csv`. Missing or blank numeric fields parse to NaN so they take
this path. A malformed benchmark bar aborts publication. `validate_bars` itself is
unchanged.

### US 지정가 깊이 연구 shadow 설계 (hk 3737)

`docs/design/3737-us-limit-depth-shadow.md`는 후속 연구의 제안이며 구현·실험 활성화가 아니다. ROB-1474의 기록된 US 매수 진입 episode를 읽기 전용으로 비교하고, 1분봉 GET 파일의 불변 세대와 출처를 고정한다. 매수 반사실은 `low < limit`일 때만 체결 가정, 동등 접촉은 별도 계수하며 결과는 journal·브로커 체결과 별도 라벨이다. 사전등록·미결 설계 확정 후에만 후속 구현한다. 주문·원장 쓰기·소급·스케줄러 및 기존 시장가 실험 변경은 없다.

### 스냅샷 일일 갱신 — dry-run 채움률과 스크리너 5거래일 보관 (hk 5752)

스크리너·컨센서스·재무제표 빌더의 dry-run 결과는 `FILL_RATE_JSON {...}` 한 줄을 출력한다(`app/services/snapshot_fill_rate.py`, 핵심 필드별 `non_null`·`share`, 행 0이면 `share=null`). 이 줄은 등록 판단용 읽기 값이며 쓰기 경로와 게이트를 바꾸지 않는다. 재무제표 빌더의 설정되지 않은 DAG 분기는 `--estimate-only`이고 DART 를 호출하지 않는다.

`--keep-trading-days N`(스크리너 CLI, 기본 생략)은 빌드 성공 뒤 같은 시장의 **최신 N개 서로 다른 snapshot_date** 밖 행을 지운다(`app/services/invest_screener_snapshots/retention.py`의 순수 컷오프, `app/jobs/invest_screener_snapshots.py::prune_snapshot_history`). dry-run 은 삭제 대상 개수만 세고, 커밋은 배치 삭제이며 컷오프를 삭제 전에 고정한다. 날짜가 N개 미만이면 아무것도 지우지 않는다. 읽기 경로(`latest_partition`)는 최신 날짜만 쓰므로 보관 뒤에도 같다. 보관은 `invest_screener_snapshots` 한 테이블에만 쓰며 다른 snapshot 테이블과 스케줄러 등록은 없다. DAG 등록과 채움률 기준은 `docs/runbooks/snapshot-refresh-dagu.md`를 따른다.
### 비가격 이력 정리 (hk 5751)

운영자 결정 `decision/2026-11-20/at-direction-daily-plan-nonprice-go` 항목 5에 따른 정리 계약이다.
CLI는 `scripts/prune_nonprice_history.py` 하나이며 정본 설명은 `docs/runbooks/nonprice-history-prune.md`다.

- **삭제 허용 목록은 닫혀 있다**: 뉴스 피드 22개(`NEWS_RETIRED_FEEDS`, hk 8672에서 `research_on_demand_naver`·`research_on_demand_finnhub`를 더했다), 시장 이벤트 트리플 3개(`MARKET_EVENT_RETIRED_TRIPLES`),
  Toss `market_cap` 최신이 아닌 행. 남기는 목록(`naver_item_news`·`finnhub_company_news`·`finnhub_general_news`·
  `dart`·`finnhub`·`naver_finance`·`tvscreener`과 Toss 최신 행)과
  뉴스 피드 삭제 목록이 남기는 뉴스 피드와 겹치면 모듈 로드가 실패한다. `http_naver_mstock_mainnews`는 삭제 목록에 없고 보존 모드(아래)만 다룬다.
- **보존 링크가 있는 기사는 지우지 않는다**: 삭제 피드 기사라도 보존 피드(`naver_item_news` 등)의 `symbol_news_relevance` 연결이 있으면 보호되며 미리보기 `protected_by_retained_feed_link`로 보고된다. `symbol_news_store`가 URL 충돌 때 첫 기사 행을 유지하고 연결에 현재 피드를 기록하기 때문이다.
- **배치 상한**: `MAX_BATCH_SIZE`는 10,000이다(asyncpg 바인드 파라미터 상한 32,767 아래). 배치 행 수 불일치는 트랜잭션 안에서 검사해 그 배치를 롤백한다.
- **보류 해제 (hk 8672, 운영자 결정 `dr-8670-1` = 옵션 A)**: `http_naver_stock_aggregate`는 더 이상 보류 피드가 아니다
  (`HELD_NEWS_FEEDS`와 `--allow-held-feed`를 제거했다). hk 5751이 spike attribution의 KR 정확 시각 근거(`KR_EXACT`)로 보류했던
  피드이며, 수집은 2026-09-30에 끝났다. 이 결정으로 그 피드의 과거 기사와 귀속 근거가 사라진다. 그 근거 위에서 쓰던 과거 급등 귀속은
  KR 정확 시각 근거를 잃는다(`http_naver_mstock_mainnews`는 90일 보존 창 안에서만 남는다).
- **뉴스 보존 모드 `--retention` (hk 8672)**: 같은 CLI의 명시적 모드다(기본 미리보기, `--commit`만 쓴다, 배치는 `id` 순).
  `news_articles`는 유효 수신 시각(`first_received_at`, NULL이면 `created_at`을 UTC로 읽는다)이 30일보다 오래된 행을 지운다.
  `http_naver_mstock_mainnews`만 90일이다. `symbol_news_relevance`가 `confirmed`·`excluded`인 기사는 지우지 않는다.
  삭제하는 기사의 `pending` 연결과 관련 종목·분석 행은 같은 배치에서 지운다. `news_ingestion_runs`는 `created_at`이 30일보다
  오래된 행을 지우되 시장별 최신 행(`max(id)`)은 항상 남긴다. 상수는 모듈 상수이며 환경 변수로 바꾸지 않는다. `--only`와 함께 쓰면 입력 오류다.
  자동 실행은 없다.
- **보존 모드가 잃는 읽기 (hk 8672, 확인 결과)**: 아래 읽기는 보존 기간 밖의 기사가 없을 때 빈 결과를 낸다. 실패하지 않는다.
  R3 점수 변경 감지·R4 가격·이벤트 팔 비교·R5 일일 계획 번들·R7 `get_news`(보존 기간 밖 연결과 삭제된 피드 기사 — 정규 읽기 `load_symbol_news`는 피드로 거르지 않는다)·
  R9 보드 뉴스 피드(보존 기간 밖 페이지가 사라진다)·R11 spike attribution(KR 정확 시각은 `mainnews`만, 보존 창 밖 귀속 근거 없음;
  `materials.py`의 뉴스 근거 질의는 빈 결과를 귀속 근거 없음으로 처리한다). 점수 `pending_news`(R1, 7일 창)·R8·R10·R12(`fetch_symbol_news` 경로)는 보존 창 안에서 그대로다.
  `news_ingestion_runs`는 시장별 최신 행을 남기므로 R13 커버리지 화면은 그대로다.
- **의존 행은 같은 배치 트랜잭션에서 먼저 지운다**: `symbol_news_relevance`, `news_article_related_symbols`,
  `news_analysis_results`(스키마상 CASCADE이지만 명시 삭제해 건수를 남긴다). 시장 이벤트는 `market_event_values`와
  `market_event_ingestion_partitions`를 같은 트리플로 지운다. 밸류에이션은 의존 행이 없다.
- **배치와 재실행**: 배치마다 자기 트랜잭션, 커서는 `id` 오름차순, 선택 수와 삭제 수가 다르면 그 배치는 롤백하고 실패한다.
  두 번째 실행은 아무것도 지우지 않는다.
- **읽기 경로 판정**: `get_news`의 정규 읽기는 `feed_source` 필터 없이 `symbol_news_relevance`를 최신순으로 읽는다.
  삭제 피드의 연결 행은 해당 종목의 `get_news`에서 사라진다. hk 8672(`dr-8670-1`)의 승인된 효과다.
  `get_latest_news_preview`는 시간 창 없이 최신 기사를 고르므로 삭제 피드만 남은 실행 소스에서는 빈 미리보기가 된다.
- **Toss 시가총액은 최신만**: `MarketValuationSnapshotsRepository.prune_superseded`가 커밋 때 같은 트랜잭션에서 써 넣은
  심볼의 더 오래된 `toss_openapi` 행을 지운다. 다른 소스의 행은 건드리지 않으며, `latest_for_symbols`·`coverage_counts`
  같은 최신 기준 읽기는 그대로 동작한다. 판정식은 CLI와 writer가 같은 `superseded_by_newer_row`다.
- **시장 이벤트 판정**: `forexfactory`·`wisefn`은 `expected_sources`의 수동 전용 트리플이라 freshness에 영향이 없다.
  `tradingview` 경제 이벤트는 2026-06-10 이후 수집이 멈췄다. 삭제 뒤 `economic/global` 캘린더 행은 비게 된다.

### 크립토 레짐 게이트 입력 — 김치 프리미엄·funding 정산 이력 (hk 5889, 5852 T3)

`crypto_insight_snapshots`에 두 provider를 기존 서비스 경유로만 쓴다. 새 writer 없음, 마이그레이션 없음.

- **`upbit_binance` / `kimchi_premium` (BTC, unit `%`)**: Upbit `KRW-BTC` 체결가, Binance `BTCUSDT` 현물 가격, open.er-api USD/KRW 세 다리가 모두 유한 양수로 읽혀야 행을 만든다. 하나라도 빠지면 행 없이 `warnings`만 남는다(unknown은 0이 아니다). USD/KRW 폴백(`USD_KRW_FALLBACK_RATE`)은 쓰지 않는다. `snapshot_at`은 세 다리를 읽은 실행 시각이다.
- **`binance_settlement` / `funding_settlement_rate` (BTCUSDT, unit `ratio`)**: Binance USD-M `fundingRate?limit=3`의 정산 3회를 정산 시각(`snapshot_at`)마다 한 행으로 쓴다. 정확히 3회·중복 없음·모든 필드 판독 가능일 때만 쓰고 하나라도 어긋나면 전부 생략한다(2회 평균을 3회처럼 쓰지 않는다). 기존 `funding_rate`(premiumIndex 현재값) 행과 metric 이름이 달라 서로 덮어쓰지 않는다.
- **기본 잡은 불변**: `DEFAULT_PROVIDERS`·`DEFAULT_FLOW_PROVIDERS`에 넣지 않았다. 이 두 provider는 `deploy/dagu/at-gate-inputs/at-t3-crypto-gate-inputs.yaml`(PROPOSAL, 미등록)에서 `CRYPTO_INSIGHT_PROVIDERS_JSON`으로만 켜진다. 커밋은 기존 `CRYPTO_INSIGHT_COMMIT_ENABLED`가 정한다.
- **테스트**: `tests/test_crypto_insight_external_adapters.py`(파싱·누락=unknown), `tests/scripts/test_dagu_gate_inputs_dag.py`(DAG 정적 검사, 기본 제공자 집합 고정).

**시각 분리와 cutoff 규칙 (hk 5932, dots 리뷰 B2)**: 두 provider 의 모든 행은 `raw_payload["timing"]`에 세 시각을 따로 싣는다 — `event_at`(값이 가리키는 경제 시각: funding=정산 시각, kimchi=입력 중 가장 늦은 시각), `source_at`(출처가 말한 생성 시각, 출처가 주지 않으면 null이며 우리 시계로 채우지 않는다), `first_available_at`(우리가 처음 받은 실제 시계; 주입 가능한 `now`가 아니므로 backfill 실행이 더 이른 시각을 주장할 수 없다). 🔴 값은 cutoff 에서 `event_at`과 `first_available_at`이 **둘 다** cutoff 이하일 때만 쓸 수 있다(`app/services/crypto_insight_snapshots/availability.py`, `list_usable_at`). timing 이 없거나 읽을 수 없는 행은 쓸 수 없다. timing 행은 저장소에서 first-write-wins(삽입 전용)이며 같은 식별키의 이후 기록은 값·시각을 바꾸지 못하고 값이 다르면 경고 로그만 남는다. 스키마·마이그레이션 변경은 없다(JSONB 안의 키; 컬럼 승격은 별도 결정).
- kimchi: 입력별 `inputs.<leg>.source_at`/`source_time_basis`를 남긴다(Binance 현물 가격은 시각을 주지 않아 요청 시각을 상한으로 쓰고 `source_at=null`). Upbit 마지막 체결이 120초보다 오래됐거나, FX 발행이 36시간(FX 휴장 금 22:00~일 22:00 UTC 구간에서는 84시간)보다 오래됐거나, 출처 시각이 수신보다 5초 넘게 미래이거나, 출처 시각을 읽을 수 없으면 행 없이 경고만 남는다. `timing`에 `max_skew_seconds`·`spot_skew_seconds`·`fx_age_seconds`·`fx_weekend_carry`와 가정 문구 `usdt_usd_assumption`(USDT=1 USD, USDT/USD 환산 없음)을 기록한다. FX 출처는 open.er-api(`time_last_update_unix`)다. `snapshot_at`은 주입된 `now`가 아니라 `event_at`이다.
- funding: 행마다 `settlement_period_seconds`를 기록하고, 정확히 3회가 단일 정산 주기(1·2·4·8시간, ±60초)로 연속일 때만 쓴다 — 주기가 창 안에서 바뀌면 행 없이 경고(`select_funding_window`는 저장된 행에서 같은 판정으로 `missing`/`period_changed` 사유를 돌려준다). 정산율 0 은 실제 값(`value_state="zero"`, 라벨 neutral)이고 필드 누락·빈 값·비수치는 행이 없다.
- **테스트**: `tests/test_crypto_gate_input_timing.py`(cutoff 이후 도착·누락 뒤 backfill·정산 주기 변경·stale 출처·0 대 누락·삽입 전용). 게이트 판정 로직·DAG 등록·주문은 이 변경의 범위 밖이다.

### Upbit 급락 지지 사다리 네 방식 비교 — 사전등록 연구 (hk 8590)

`research/upbit_support_ladder/` — KRW-BTC·ETH·SOL·XRP·LINK 의 하락 이벤트에서 (a) 사전 지정가 사다리, (b) 15분 회복 뒤 분할, (c) 현금, (d) 소량 지정가 + 회복 뒤 나머지를 같은 최대 예산·같은 청산·같은 비용으로 비교한다. 연구 전용이다: 공개 Upbit `GET /v1/candles/minutes/1` 만 허용 목록 URL 검사 후 읽고(키·계좌·주문·websocket·DB·스케줄러 없음, 정적 시험이 `app`·브로커 import 부재를 고정), 원자료는 해시와 함께 레포 밖에 두며 레포에는 `data_manifest.json`·집계·보고서만 둔다. 규칙·상수·판정식은 `PREREG.md` 와 `config.py` 에 있다. v1은 시험 구간의 군집 수를 사용해 깊이를 선택한 탐색 결과다. 레지스트리는 원래 열람 `k=1`과 보고서를 보존하며, 현행 manifest v2는 새 시험 구간과 데이터 해시가 정해지지 않은 실행 불가 초안이다.

- 🔴 신호는 마감된 15분 슬롯만 읽고, 체결은 결정 시각 이후 시작하는 1분 봉에서만 판정한다. 지정가는 `low < 지정가`(trade-through)일 때만 체결이며 터치(`low == 지정가`)는 체결이 아니다. 같은 1분 봉에서 신호·체결·청산을 되돌리지 않는다. 호가 큐·호가 단위 체결은 이 연구가 다루지 않는다(hk 8591).
- 🔴 이벤트 당일 KST 2026-12-05 는 성과 표본에 없다(성과 데이터는 그 직전에서 끝나고 로더가 더 늦은 파일을 거부한다). 그날은 `caseday.py` 의 서술 재현에만 쓰며 규칙을 바꾸지 않는다. 동시에 움직이는 코인의 이벤트는 24시간 앵커 군집으로 하나로 센다(추론 단위는 군집).
- 결과는 `docs/research/8590-upbit-support-ladder.md` 와 레지스트리 사본 `research/experiments/reports/hk-8590-upbit-support-ladder.md` 에 있다. 이 연구는 레벨 플랜·점수·주문·정책을 바꾸지 않는다. Pine 미러 `research/tradingview/pine/upbit_support_ladder.pine` 은 TradingView 컴파일러 없이 작성했다(UNVERIFIED).
- 테스트: `tests/research/upbit_support_ladder/`(체결 순서·터치≠체결·군집·12-05 제외·등록 일치·보고서 서식).

### 운영 주식 1분봉 저장소 (hk 8715)

- KR·US 운영 수집·조회는 각각 `public.kr_candles_1m`과 `public.us_candles_1m`을 사용한다. 봉 시작 컬럼은 `time`(UTC)이다. 충돌 키는 KR `(time, symbol, venue)`, US `(time, symbol, exchange)`다. US 저장 열은 기존 집계의 `exchange`를 유지하며 API의 venue 값과 대응한다. 상장 거래소와 `TOSS_INTEGRATED`·`KIS_DAY`는 서로 다른 값이다. 수집기 `SqlMinuteWriter.insert` 는 호출마다 같은 트랜잭션에서 SELECT 한 번으로 이미 저장된 봉을 읽고, 그 행을 `ON CONFLICT` 갱신이 건드리지 않을 경우(저장 배치가 NULL이 아니고, backfill·promote 행을 정상 배치가 넘기는 경우가 아닐 때) INSERT 없이 `already_present` 로 센다(hk 12441).
- 저장 출처는 `source`, 거래일은 KR `session_date_kst` 및 US `session_date`, 세션은 `session_segment`, 수신 증거는 `retrieved_at`·`batch_id`에 기록한다. `value` NULL은 봉별 거래대금을 입증할 수 없음을 뜻한다. 2026-11-17 UTC 이전 봉의 OHLCV는 보존한다. 이후 무증거 봉은 최초 수신이 입증됐을 때 차트 값도 정정할 수 있다. 기존 차트 복구와 동기화 경로는 수신 증거가 없는 보충 행을 `backfill-legacy-minute-` 배치로 분류하고 충돌 시 건너뛴다.
- hk 8715 전환 마이그레이션은 당시 90일 이관 창에 해당하는 연구 분봉을 키별로 맞춘다. 기존 봉과 증거 행이 충돌하면 `receipt_ohlcv`에 입증된 값과 수신 근거를 짝지어 저장한다. `public.{kr,us}_candles_1m_evidence`가 이 값을 제공한다. 기존 무증거 키에는 최초 증거를 한 번 연결할 수 있다. DB 트리거는 봉 마감 이후 누락 키에 들어오는 구버전 캐시 삽입을 무증거 행으로 허용하고, 미마감 무배치 삽입과 일반 충돌 갱신을 건너뛴다. 앱 롤백 전에는 잠금 아래 실제 수신을 대조한다. OHLCV가 같고 양쪽에서 확인된 거래대금이 일치하면 더 이른 실제 수신 원본을 두 표에 보존한다. 거래대금 미확인은 원본 그대로 유지한다. 합성 연구 행은 운영 표의 실제 수신으로 교체한다. 두 실제 수신의 OHLCV 또는 양쪽에서 확인된 거래대금이 다르면 트랜잭션을 중단한다. 같은 트랜잭션에 설치한 임시 브리지는 Fillwire가 기존 연구 표에 삽입하는 행을 전달한다.
- hk 8723은 임시 브리지의 트리거와 함수를 제거하고 연구 원본 및 기존 연속 집계의 이름에 `_retired_8723`을 붙여 데이터를 보존한다. `at_marketdata_writer`의 연구 원본 INSERT 권한을 회수한다. 두 public 가드는 직접 쓰기의 최초 수신 증거를 보호하며, 연구 표를 참조하던 구 롤백 예외는 제거한다. 다운그레이드하면 기존 이름·권한·브리지·예외가 복원된다. hk 8715 앱 롤백 SQL은 운영 스크립트에서 은퇴했다.
- 설계 세션은 [분봉 은퇴 적용 순서](../contracts/market-data-writer.md#operational-equity-minute-cutover-hk-8715)에 따라 hk 8865를 먼저 적용한다. Fillwire hk 8719 배포를 확인하고, 배포된 KR·US 분봉 작성자 각각이 해당 public 분봉 표에 직접 쓰는 데 성공한 실행 증거를 확인한다. 브리지도 public 신규 행을 만들 수 있으므로 행 유입만으로는 직접 쓰기를 입증할 수 없다. Factortrail hk 8720 배포를 확인하고 배포된 보드가 `factortrail_board_login`으로 KR·US 양쪽 public 분봉을 조회하는지 검증한다. 이 확인을 마친 뒤 KR 또는 US 분봉 수집 중 hk 8723을 적용한다. 마이그레이션은 존재하는 연구 원본을 잠근 뒤 최근 30분 내 수신 행이 있으면 적용을 거부한다. 작성자는 과거 수신 시각을 넣을 수 있으므로 배포 및 public 읽기·쓰기 확인을 먼저 수행한다. 잠금 대기 중 커밋된 행은 이름을 바꾼 표에 보존되고, 적용 커밋 후에는 `at_marketdata_writer`의 INSERT 권한 회수로 추가 쓰기가 거부된다.
- 마이그레이션 hk 8857은 `at_marketdata_writer`에 KR `session_date_kst`·US `session_date`와 `session_segment`·`source`·`retrieved_at`·`batch_id`·`receipt_ohlcv` 열의 UPDATE만 열 단위로 부여한다(테이블 전체 UPDATE 없음, OHLCV·`value` 열 없음). hk 8719 직접 쓰기가 기존 캐시·레거시 키에 최초 수신 증거를 붙이는 `ON CONFLICT DO UPDATE`가 이 열들을 쓴다. hk 8723 이후에도 public 가드 트리거가 적용된다. `receipt_ohlcv` 상향은 가드를 거쳐 2026-11-17 UTC 이후 미증명 행(`batch_id` NULL 또는 `backfill`·`promote-`)의 OHLCV·`value`를 덮을 수 있다. 그룹이 없으면 `Market-data grants skipped` 경고 후 아무것도 부여하지 않는다.
- hk 8937은 public KR·US·crypto 1분봉 청크를 7일 이후 압축한다. 압축은 KR `(symbol, venue)`, US `(symbol, exchange)`, crypto `instrument_id`별로 묶고 각 묶음을 `time DESC`로 정렬한다. hk 9273(운영자 결정 dr-8714-1, 2026-12-17)은 1분봉 365일 보관 정책을 제거했다 — 1분봉 청크는 7일 이후 압축되고 삭제되지 않는다. public KR·US 5m·15m·30m·1h 집계의 보관 기간은 365일 그대로이며 집계 정의와 refresh 정책은 유지한다. 일봉은 계속 보존한다. 운영 이관 시 [writer 계약의 집계 확인 절차](../contracts/market-data-writer.md#operational-equity-minute-cutover-hk-8715)를 실행한다. 보관 기간 밖의 임의 일자 조회는 분봉 커버리지 결손으로 표시한다. 과거 운영 봉의 연구 표 월별 복사 CLI는 은퇴했다.

### 세션 분봉 타임라인 — 분봉 수집·커버리지 진단 (hk 6145)

설계 `hk:doc design/2026-11-24/at-session-timeline` §4, 결정 `decision/2026-11-24/at-session-timeline`. KR·US 닫힌 1분봉을 세션 표지와 **최초 수신 시각**과 함께 쌓는 1단계다. 스케줄러 등록 없음(하드룰 6): DAG 파일은 사본이고 등록은 머지·마이그레이션 적용 뒤 설계 세션이 한다.

- **표**: hk 6145가 도입한 세션·최초 수신 필드는 hk 8715 운영 저장소에서 사용한다. KR 세션에는 `KRX_AFTER`를 포함한다. US 거래일은 ET 20:00에 다음 일자로 넘어가며, 세션은 `US_PRE|US_REGULAR|US_POST|US_DAY|UNKNOWN`, 출처는 닫힌 목록이 아니라 형식(`^[A-Z][A-Z0-9_]{1,23}$`)으로 검사한다(hk 8874 — 다른 브로커의 같은 거래소 봉을 거부하지 않는다). 과거 hk 6145 연구 분봉 및 집계는 연구용이며, 마이그레이션 이력에 남는다.
- **세션 표지**: `app/services/research_candles/session_segment.py::session_segment_of(market, venue, bar_start_utc)` — 시장 무관 순수 함수(hk 6148 이 재사용). KR 경계는 `live_order_expiry` 의 `KR_*_KST`/`KRX_AFTER_*_KST`, US 는 `market_session.us_market_session`(XNYS 정규장·조기 폐장, 04:00–20:00 ET), 거래일 판정은 `session_calendar.is_trading_session`(fail-closed). 시작 포함·끝 배타: KRX 09:00–15:30 `KRX_REGULAR`, 16:00–20:00 `KRX_AFTER`; NTX 08:00–08:50 `NXT_PRE`, 09:00–15:20 `NXT_OVERLAP`, 15:40–20:00 `NXT_POST`(hk 7625: KIS NX frame은 NXT 전용. 15:20–15:40은 NXT 연속매매가 없어 `UNKNOWN`); 그 밖·휴장일은 `UNKNOWN`(저장하되 추측하지 않는다). 예상 분 분모는 이 표지에서 나오므로 `UNKNOWN` 분은 결손으로 세지 않는다. 기존 저장 행은 재라벨하지 않는다. US 20:00–04:00 ET 는 달력 없이는 `UNKNOWN` 이다. 토스 US 달력(hk 6322)이 있을 때만 dayMarket 창 안의 봉이 `US_DAY` 가 된다(KIS 행 포함). 달력이 없으면 추측하지 않는다.
- **수집기**: `app/services/research_candles/session_minutes_collector.py` + 수동 CLI `scripts/collect_session_minutes.py --market kr|us [--symbols …] [--dry-run]`. KIS 분봉은 **시작 라벨·현지 시각**(KR=KST, US=ET)이고 형성 중인 분을 포함한다. 🔴 `bar_start + 1분 + 10초 <= 요청 직전 시각` 인 닫힌 봉만 쓴다. 충돌 시 기존 행의 첫 수신이 입증되지 않았을 때만 증거를 보완한다. 동일 배치 재실행은 0행이고 `retrieved_at`(최초 수신)은 바뀌지 않는다. KR 은 KIS `J`(venue KRX)와 `NX`(venue NTX, `kr_symbol_universe.nxt_eligible` 종목만), US 는 해외 분봉(거래소는 `us_symbol_universe`). KIS 객체는 읽기 4종(`inquire_minute_chart`, `inquire_overseas_minute_chart`, `fetch_my_stocks`, `fetch_my_us_stocks`)만 쓰고 주문·원장·승인 모듈을 import 하지 않는다(정적 테스트). 출력 JSON: `inserted`/`already_present`/`skipped_forming`/`errors`(+`targets_by_origin`, `targets_truncated`); 오류가 있으면 종료 코드 1. 소급 채움 없음. KR `value`: KIS 분봉의 `acml_tr_pbmn` 은 그날의 **누적** 거래대금이라, 봉 단위 값은 **증명될 때만** 저장한다 — 같은 KST 일의 직전 행(같은 프레임)과의 차이이거나, 정확히 venue 의 그날 첫 분(KRX 09:00·NTX 08:00)의 누적값 자체. 그 밖에는 `value` 를 NULL 로 두고 봉은 유지한다(마이그레이션이 `public.kr_candles_1m.value` 의 NOT NULL 을 해제; 모르는 값은 0도 추정도 아니다). 프레임 길이로 장 시작 도달을 추론하지 않는다. 누적값이 줄어든 행과 그 다음 행, 유효하지 않아 버려진 행(또는 값을 읽을 수 없는 행) 바로 뒤 행도 NULL 이다. 수집 JSON 의 `null_value` 와 진단의 세션별 `value_null`/`value_null_ratio` 로 센다. 🔴 KR 운영 연속 집계(`public.kr_candles_{5m,15m,30m,1h}`)의 `SUM(value)` 는 NULL 을 무시하므로 1분봉 `value` 가 NULL 인 분이 있으면 그 버킷 값은 **부분합**이다(cagg 정의 변경은 이 PR 범위 밖). US `value` 는 봉 단위 그대로다. 수집기·진단 모듈의 import 폐쇄는 `execution_ledger` 패키지에 닿지 않는다(정적 테스트).
- **KRX 단일가 정정 (hk 6757)**: 거래일 KIS `J` 정규 수집을 KST 09:05–09:30에 실행하면 08:59–09:00 시작 라벨, 15:35–16:00에 실행하면 15:19–15:30 시작 라벨을 재확인한다(조회 창 끝 배타). 기존 조회의 페이지에서 받은 양수 체결량 봉만 사용한다. 조회 시작 전에 수신한 기존 행에만 `research.kr_auction_minute_revisions`에 OHLCV·봉 거래대금·`revised_at`을 기록한다. 키는 원본과 같은 `(time_utc, symbol, venue)`이며 첫 정정 이후 충돌은 건너뛴다. 원본 및 `retrieved_at`은 보존한다. 백필·승격 행은 정정 대상에서 제외한다. 마이그레이션은 추가형이며 `at_app`에 조건부 SELECT·INSERT를 부여하고 정정 행이 있으면 downgrade를 거부한다. 진단의 거래대금 결손률과 retro/v1 `get_bars`(Factortrail)는 정정을 우선하며, 정정이 있는 봉은 최초 수신과 정정 수신을 함께 표시한다. 정정된 KRX 15:30 봉의 종가를 당일 `krx_official_close`로 제공한다. KST 당일 일봉 cutoff는 유지한다. 15:30–16:00은 KIS 장 구분 필드가 없고 해당 시간대가 연속매매 세션에 속하지 않으므로 기존 `UNKNOWN` 표지를 유지한다.
- **대상 선정 (hk 6299, hk 8111, 단계별 예산 — 우선순위 순)**: ① **고정** = KIS·수동 보유 전부 + 고정 목록 (`SESSION_MINUTES_FIXED_SYMBOLS_KR/US`, 기본 KR `069500,229200` · US `SPY,QQQ,SMH`, 예산 `SESSION_MINUTES_BUDGET_FIXED` 50). 고정 단계는 **절대 자르지 않는다**(예산보다 많아도 전부 받고 아래 단계가 줄어든다). ② **on-demand** = 요청 저장소의 현재 시장 대기 요청, `SESSION_MINUTES_BUDGET_ON_DEMAND`(기본 5) 자체 예산이며 남은 예산을 넘기지 않는다. ③ **레벨 플랜** = 레벨 플랜 read service의 각 관련 시장 최신 배치에서 `state=active`인 매수·감축(`buy`·`reduce`) 계획 종목 합집합. KR 분봉은 `kr`·`kr_nxt`, US 분봉은 `us`·`us_day` 시장을 읽는다. `watch` 행과 최신 배치가 아닌 이전 배치 행은 포함하지 않는다. `SESSION_MINUTES_BUDGET_LEVEL_PLANS`(기본 20)의 독립 예산을 쓰며 미사용분을 넘기지 않는다. 같은 단계의 순서는 알파벳이 아니라 감축(`reduce`) 행 먼저, 그다음 매수 행을 `scoring_rank` 오름차순(미순위 마지막)으로 정한다(hk 8438, `level_plan_priority`). 선택된 KR 종목의 NXT 수집은 기존 `kr_symbol_universe.nxt_eligible` 확인을 그대로 따른다. ④ **후보 점수** = 최신 시장별 `review.candidate_scoring_runs` 회차에서 순위가 있는 매수 보드 상위 `SESSION_MINUTES_SCORING_TOP_N`(기본 30), 매도 보드 전부, 자금 마련(cash_raising) 보드 전부와 `public.operator_watchlist_current` 현재 종목의 합집합. 자체 예산은 `SESSION_MINUTES_BUDGET_SCORING`(기본 60)이며 `candidate_scoring` 출처와 잘림을 다른 단계처럼 보고한다. 이 예산은 고정 단계의 미사용분을 받지 않고, 미사용분도 다음 단계로 넘기지 않아 뒤 단계의 기존 예산·결과를 보존한다. 최신 회차의 `stored_at`이 현재보다 1일 넘게 오래됐거나 회차가 없으면 점수 보드는 비우고 해당 tier의 `reason`을 `scoring_run_stale` 또는 `no_scoring_run`으로 보고한다. 워치리스트는 회차 신선도와 관계없이 읽는다. 분봉 `us` 시장은 워치리스트의 `us_day` 시장을 읽는다. ⑤ **장중 승격** = 당일 `invest_momentum_event_snapshots` 최초 포착(hk 6154 KR, hk 6510 US — 시장별 `market`·거래일은 KR=KST 날짜, US=ET 거래일)을 최초 포착 시각 → 순위 순으로, 예산 `SESSION_MINUTES_BUDGET_INTRADAY` 40. 당일 분봉이 이미 있는 종목은 예산에서 보호되어 같은 날 내려가지 않는다. ⑥ **장전 스크리너** = `preset_definitions` 중 `availability == "active"` 프리셋마다 상위 `SESSION_MINUTES_SCREENER_TOP_N`(기본 20)의 합집합(최고 순위 순), `screen_stocks_snapshot_impl(limit=N)` — DB 전용·HTTP 0회 — 예산 `SESSION_MINUTES_BUDGET_SCREENER` 60. ⑦ **pick log** = 당일 `review.screener_pick_log` `admitted`(KR=KST 당일, US=최근 24시간)의 나머지. 쓰지 않은 예산은 다음 단계로 넘어가고, 전체는 `SESSION_MINUTES_MAX_SYMBOLS_KR/US`(기본 150)로 상한을 건다. 각 단계에서 이미 높은 단계에 뽑힌 종목은 중복되지 않는다. 어느 단계도 뽑지 않은 종목만 `targets_cuts`(symbol·tier·reason `budget_cut`)로 보고하고, 단계별 `targets_tiers`(budget·allowance·candidates·selected·cut)를 함께 낸다. 점수 회차 부재·노후는 오류가 아닌 빈 tier reason이다. 0행 요청 종목의 사유는 진단이 `fetch_error`·`no_trades_reported`·`cut_by_budget`·`not_selected` 네 닫힌 코드 중 하나로 붙인다(수집 JSON 을 `--collect-report` 로 주면 선택적으로 붙는다. 우선순위는 오류 > 예산 잘림 > 대상 > 미선택이며, `dry_run` 보고는 근거가 아니다). 🔴 스냅샷 호출은 impl 직접 호출이라 pick log 를 쓰지 않는다(하드룰 13: 관측자 배선은 등록 계층 `analysis_registration` 뿐, 테스트로 단언). `--symbols` 는 이 합집합을 대체한다.
- **고정 목록 출처 가시성 (hk 6700)**: `scripts.collect_session_minutes` 실행 보고서는 선택된 market의 정규화 고정 목록을 `fixed_list_symbols`로, Pydantic Settings source가 해당 필드를 제공했으면 `fixed_list_source="env"`, 아니면 `"default"`로 기록한다. 이 구분은 실제 값 비교가 아니라 source field presence를 따른다(기본값과 같은 값을 명시적으로 override한 경우도 `env`).
- **진단**: `scripts/diagnose_session_coverage.py --market kr|us --date D [--symbols …]` — 읽기 전용 트랜잭션(`SET TRANSACTION READ ONLY`), 8초 `statement_timeout`, SELECT 뿐. 종목 × venue × session_segment 별 `rows`/`expected_minutes`(그 시각에 이미 닫힌 분)/`missing_minutes`/`retrieved_at − (time_utc + 1분)` p50·p95. `batch_id` 가 `%backfill%` 또는 `promote-%` 인 행(최초 수신이 아님)은 제외한다. 계산은 `session_coverage.py`(순수).
- **범위 밖**: 선물, `market_timeline` 이벤트, retro/v1, 급등 귀속, DART·뉴스 시각, KRX 애프터 적격 목록 갱신, 주문·승인·정책 경로, DAG 등록, 과거 백필.
- **DAG 사본**: `deploy/dagu/at-session-minutes/`(KR 월–금 08:00–20:10 KST 5분, US 월–금 04:00–20:10 ET 5분 — KST 로 환산하면 서머타임에 따라 17:00/18:00–09:10/10:10). **테스트**: `tests/services/research_candles/test_session_{segment,minutes_collector,minutes_targets,coverage,minutes_db}.py`, `tests/test_hk6145_session_minutes_migration_db.py`(DB 는 CI), `tests/scripts/test_dagu_session_minutes_dags.py`. 런북 `docs/runbooks/session-minutes.md`.

### 미국 데이마켓 Toss 1분봉 — `TOSS_INTEGRATED` venue·달력 기반 `US_DAY` (hk 6322)

런북은 `docs/runbooks/session-minutes.md` §3b 다. 🔴 토스 데이마켓은 통합 피드라 실행 venue 를 모르므로 `NASD`/`NYSE`/`AMEX` 로 쓰지 않고 venue `TOSS_INTEGRATED` 로 쓴다(연구 표 venue CHECK를 추가한 마이그레이션 `20261125_hk6322_us_toss_venue` NOT VALID, 후속 `20261125_hk6322_us_venue_val` VALIDATE; `value` NOT NULL 해제). 토스 행의 `source` 는 `TOSS`, `value` 는 NULL 이다(봉별 거래대금 없음).

- **봉 시작**: 토스 `timestamp` 는 봉의 끝이므로 저장 시작은 `timestamp − 1분`이고 같은 닫힌 봉 규칙(`is_closed`)을 쓴다. 형성 중인 봉은 `skipped_forming` 으로 건너뛴다. 클라이언트 `TossReadClient.collect_minute_candles(adjusted=False)` 를 쓴다(수정주가 아님).
- **달력**: `get_toss_market_calendar("us", today_kst)` 를 실행당 한 번 받는다. `session_segment_of(..., us_calendar=…)` 는 달력 창(절대 시각)으로만 라벨을 붙인다. dayMarket 창 안 → `US_DAY`(모든 venue; KIS 행도 달력이 있으면 같다), 토스 행은 그 밖에 pre/regular/after 창이면 그 라벨, 어느 창에도 없으면 `UNKNOWN`(저장하되 추측하지 않는다). 달력이 없으면 `TOSS_INTEGRATED` 는 `UNKNOWN` 이고 KIS 라벨은 바이트 동일하다(`us_calendar=None` 기본값). 휴장일(모든 세션 null)은 창이 없으므로 `UNKNOWN`.
- **대상·예산**: 기존 US 단계(고정 SPY/QQQ/SMH·보유·스크리너)와 같다. 토스 읽기는 달력 창이 `[현재 − 3시간, 현재]` 와 겹칠 때만 하고, 그 밖이면 `toss: no_window` 로 보고한다. KIS 미국 읽기는 달력 dayMarket 창이 열린 뒤 15분(`KIS_DAY_MARKET_GRACE`)이 지나면 건너뛴다(`kis_skipped_day_market`). 그 전에는 KIS 가 마지막 봉을 읽는다.
- **재실행**: 운영 저장소에서 같은 토스 봉의 재삽입은 0행이고 `retrieved_at`(최초 수신)은 바뀌지 않는다(CI DB 테스트 `tests/services/research_candles/test_us_toss_day_market_db.py`). 마이그레이션 `downgrade` 는 `TOSS_INTEGRATED` 행이나 NULL `value` 행이 있으면 거부한다.
- **확인**: `scripts/diagnose_session_coverage.py --market us --date D --first-last` 가 세션 세그먼트·출처·venue 별 첫 봉과 마지막 봉(봉 시작, UTC·KST)을 한 줄로 보인다(읽기 전용).
- **범위 밖**: `get_quote` 와 Factortrail, KR 세션, 선물. DAG 는 사본만 갱신하며 등록하지 않는다. 토스 행의 `expected_minutes` 계산은 없다(KIS 표지만 기대 분을 센다).
- **테스트**: `tests/services/research_candles/test_us_toss_day_market.py`(순수: 라벨·변환·달력·수집기 게이트·마이그레이션 형태, 로컬), `..._db.py`(마이그레이션 왕복·재실행 0행·하향 거부, CI).

### KIS 주간거래 분봉 — venue `KIS_DAY`·달력 기반 `US_DAY` (hk 7037)

KIS 주간거래(day-market) 분봉(TR `HHDFS76950200`, EXCD `BAY`/`BAQ`/`BAA`)의 운영 저장 키는 `public.us_candles_1m.exchange = 'KIS_DAY'`다. Fillwire(hk 6347)는 hk 8719 전환 전까지 연구 표에 쓰고 브리지가 운영 표로 전달한다. 주간거래의 실행 거래소는 상장 거래소가 아니므로 NASD/NYSE/AMEX로 매핑하지 않는다.

- **producer 매핑(fillwire, 이 레포 밖)**: EXCD `BAY`/`BAQ`/`BAA` → venue `KIS_DAY`. 원시 EXCD 코드는 venue 값이 아니다. HTTP ingest는 `BAY`/`BAQ`/`BAA`를 `unknown_venue` 닫힌 사유로 항목 거부한다. fillwire 측 `-us-day-market` 송출은 hk 7033(회로 복구가 대상 7/8을 건너뛰는 문제) 해결 전까지 꺼 둔다.
- **session_segment**: `session_segment_of("us", "KIS_DAY", start, us_calendar=…)`. Toss US 달력의 dayMarket 창 안이면 `US_DAY`, 그 밖이면 `UNKNOWN`이다. KIS 창(`US_PRE`/`US_REGULAR`/`US_POST`)은 이 venue에 적용하지 않는다. 달력이 없으면 추측하지 않는다.
- **ingest 게이트 (hk 7044)**: `decide_bar`는 달력 없이 `KIS_DAY` 봉을 `calendar_unavailable`로 거부한다. 행은 insert-only라 나중에 라벨을 바꿀 수 없기 때문이다. 라우터는 Toss 브로커 패키지를 import하지 않는다(정적 가드의 denied prefix). 대신 `app/services/research_candles/us_day_calendar.py`의 `read_us_calendar(day)`만 읽는다. 이 모듈은 `app.services.brokers`를 import하지 않으며, 구체 달력 reader는 `app.main.create_app`이 시작 시 `register_us_calendar_reader`로 한 번 등록한다(라우터 import 폐쇄 밖). 라우터는 배치의 `KIS_DAY` 봉이 있을 때만, 봉의 KST 날짜마다 한 번씩 달력을 읽는다. 그 외 venue는 달력을 읽지 않으며 KIS 창 라벨이 그대로다. 달력이 없거나, reader가 등록되지 않았거나, 읽기가 실패하면 그 봉은 `calendar_unavailable`로 거부한다(추측하지 않는다). 정적 가드는 `us_day_calendar`가 `app.services.brokers`를 import하지 않음을 고정하고, 라우터에 `brokers.toss` 직접 import를 넣는 뮤턴트를 빨갛게 만든다. 테스트: `tests/routers/test_research_minutes_ingest_kis_day.py`(DB 없음), `tests/routers/test_research_minutes_ingest_static_guard.py`.
- **스키마 변경**: 마이그레이션 `20261127_hk7037_us_kis_day`(venue CHECK에 `KIS_DAY`를 NOT VALID로 추가, 열 변경 없음) + 후속 `20261127_hk7037_us_kis_day_val`(VALIDATE CONSTRAINT). downgrade는 `KIS_DAY` 행이 하나라도 있으면 거부한다(첫 수신 이력 보존). `at_app` GRANT 변경 없음.
- **소비자**: retro `session_observation`은 `KIS_DAY` 행을 Toss 행과 같이 listing 거래소의 기대 슬롯(`US_PRE`/`US_REGULAR`/`US_POST`)으로 만들지 않는다(`KIS_DAY_US_VENUE`). 저장된 `KIS_DAY` 행은 자기 venue 아래 자기 세션으로만 나온다.
- **테스트**: `tests/services/research_candles/test_kis_day_venue.py`(라벨·달력 없음 거부·BAY/BAQ/BAA 거부·마이그레이션 형태, 로컬), `..._db.py`(CHECK 수락·거부, 같은 키로 `AMEX`와 공존, downgrade 거부, CI), `tests/services/retro_v1/test_session_observation.py::test_kis_day_bars_add_no_phantom_listing_venue_slots`.

### research 분봉 HTTP ingest·대상 읽기 (hk 6343, 설계 hk 6321 T2)

hk 6343 HTTP 경로의 수집기는 닫힌 1분봉을 토큰 인증 표면으로 보내고 서버가 기존 writer 로 쓴다. hk 7488의 Fillwire 직접 쓰기는 전용 역할과 [시세 writer 계약](../contracts/market-data-writer.md)을 따르며, HTTP 경로의 서버 검증은 그대로 적용된다. Fillwire `upbit-minute`의 활성화된 모든 모드는 `UPBIT_MINUTE_HOLDINGS_DSN`으로 `review.account_value_snapshots`의 최신 Upbit 계좌 스냅샷을 읽는다. hk 8394는 기존 NOLOGIN `at_marketdata_writer`에 `review` 스키마 USAGE와 `review.account_value_snapshots` 전체의 SELECT를 부여한다. 이를 상속하는 로그인은 `account`·`kr`·`us`·`crypto` 시장의 모든 계좌 행과 holdings·cash·reasons·FX 값을 읽을 수 있고 이 표에는 행 수준 보안이 없다. 운영자 결정 `hk:doc decision/2026-12-04/at-desktop-jobs`은 단일 운영자 시스템의 데스크톱 작업이 Pi와 같은 DB 권한을 쓰는 것을 허용하므로 이 노출은 승인된 범위다. 최신 스냅샷의 장중 지연 한계와 grant 범위는 [시세 writer 계약](../contracts/market-data-writer.md)에 있다. 표면은 `/trading/api/research-minutes/` 아래에 있으며 `app/routers/research_minutes_ingest.py`·`app/schemas/research_minutes_ingest.py`·`app/services/research_candles/minute_ingest.py` 에 있고, 게이트·토큰 검사는 `AuthMiddleware` 의 전용 분기다(게이트 `RESEARCH_MINUTES_INGEST_ENABLED` 는 정확히 `"true"` 일 때만 열리고, 꺼져 있으면 어떤 경로든 DB 접근 전에 404, 토큰 `RESEARCH_MINUTES_INGEST_TOKEN` 이 비면 403, 틀리면 401 이며 세션 쿠키는 대체가 아니다). `POST .../ingest` 는 한 시장의 배치(최대 1,000봉)를 받아 봉마다 자기 SAVEPOINT 로 `SqlMinuteWriter.insert_one` 을 실행한다 — `ON CONFLICT (time_utc, symbol, venue) DO NOTHING` 이므로 재전송은 0행이고 `retrieved_at`(최초 수신)은 먼저 도착한 쪽이 고정한다. 응답 `results[]` 는 요청 `bars[]` 와 위치로 대응하며 `inserted`/`already_present`/`rejected`(사유는 닫힌 어휘 또는 쓰기 실패의 예외 클래스 이름)만 담는다. 서버가 소유한 필드는 클라이언트에서 받지 않는다: `session_segment` 는 `session_segment_of`, `session_date`/`session_date_kst` 는 `time_utc` 에서 유도하고, `received_at` 은 시간대가 있어야 하고 서버 시계 +5초를 넘는 미래이거나 봉 시작보다 이르면 그 항목을 거부한다(재시도·백필이 더 이른 수신을 주장할 수 없다). 🔴 닫힌 봉만 저장한다 — 수집기와 같은 `is_closed(bar_start, min(received_at, now))`(시작 + 1분 + 10초)를 통과하지 못하면 `bar_not_closed` 로 항목 거부하고, `time_utc` 는 정렬된 분이어야 하며 2000-01-01 UTC 이전(Go zero time)·오버플로 시각(예: `9999-12-31T23:59:59-01:00`)은 항목 단위 `bar_time_invalid`/`received_at_invalid` 다(형성 중 봉이나 영구 partial 행을 남기지 않는다). `source` 는 KR·US에서 형식(`minute_ingest.SOURCE_FORMAT`, 두 표의 CHECK 와 같은 `^[A-Z][A-Z0-9_]{1,23}$`, hk 8874 마이그레이션)으로 검사한다. 닫힌 브로커 목록이 아니며, 앞뒤 공백을 자르고 대문자로 바꾼 뒤 형식을 본다(`" nh "` 는 `NH`). 선물은 `FUTURES_SOURCES`(`KIS|UNKNOWN`)를 그대로 쓴다. `GET .../targets?market=kr|us` 는 읽기 전용으로 `build_targets`(hk 6299 단계·예산)와 `targets_report` 를 그대로 돌려주므로 계층 규칙의 정본은 Python 하나다. hk 8216: `GET .../targets` 는 시장별 프로세스 내 캐시(`app/services/research_candles/targets_cache.py`)가 마지막으로 계산한 payload 를 답한다. 재계산은 최대 60초에 한 번이고 동시 호출은 한 계산을 공유한다(single-flight). 이전 payload 가 있으면 재계산 중에도 그것을 즉시 주고(stale-while-revalidate), payload 가 아직 없으면 첫 계산을 기다리며 계산 실패는 기존처럼 호출자에게 전달된다. 응답에는 `computed_at`(UTC ISO 8601)과 `age_seconds`(초)가 추가되며 기존 키는 그대로다. 재계산이 실패하면 마지막 정상 payload 를 계속 주고 `stale_reason`(예외 클래스 이름, 이 키는 실패가 있을 때만 붙는다)을 더한다. 재계산 시도는 성공·실패와 무관하게 60초 간격이다. 계산은 호출마다 자기 DB 세션과 Redis 클라이언트를 연다(백그라운드 재계산은 요청 수명을 넘기 때문). 수집기의 `build_targets` 호출 경로는 바뀌지 않았다. hk 8438 tape view: `GET .../targets?market=kr|us&view=tape&limit=N` 은 같은 엔드포인트의 순위 목록이다(기본 뷰는 바이트 동일). 순위는 활성 레벨 플랜(감축 행 먼저, 그다음 매수 행 `scoring_rank` 순), 보유 종목(KIS·수동), 고정 목록, 후보 점수 상위 순이며 같은 종목은 처음 나온 출처 하나로 센다(`tape_priority`, 순수, 예산·잘림 없음). 응답은 `tape`(`symbol`·`origin`·`nxt_eligible`: KR 만 `kr_symbol_universe.nxt_eligible` 을 읽고 US 는 `null`), `symbols`(잘린 종목 문자열), `targeted_symbols`(같은 잘린 종목을 같은 순위로 담음), KR 의 `nxt_eligible`(잘린 종목 중 원본 tape 행에서 NXT 자격이 참인 종목), `market`, `limit`(1–150, 기본 40, 기본 뷰는 무시), `returned`, `truncated`, `tape_total` 을 준다. `targeted_symbols`·`nxt_eligible`·`market` 는 Fillwire targets reader 호환을 위한 tape 뷰 필드이며 기본 뷰는 바이트 동일하게 유지한다. 출처 읽기 실패는 `errors` 에 출처와 예외 클래스만 남기고 나머지 출처는 계속 센다. 전체 순위는 시장별 60초 캐시(`_TAPE_CACHE`, 기본 뷰 캐시와 별개)에서 한 번 계산되고 `limit` 은 그 결과를 자르기만 한다. 레벨 플랜 분봉 예산 `SESSION_MINUTES_BUDGET_LEVEL_PLANS` 는 기본 20 그대로다(기본 뷰 골든이 예산을 고정한다). 순서만 바뀌었으므로 예산 안에서 감축 행이 매수 행에 밀려 잘리지 않는다. 이 뷰는 스크리너·움직임·pick log 를 읽지 않는다. 정적 테스트 `tests/routers/test_research_minutes_ingest_static_guard.py` 가 라우터(함수 내부 import 포함)와 모듈 수준 import 폐쇄에서 상대 import·부모 패키지를 해석해 주문·원장·승인·슬리브·판단근거 모듈의 도달을 검사하고, writer SQL 이 두 research 표만 건드림을 고정한다. 리뷰 예외 하나를 명시한다: targets 의 KIS 보유 읽기는 `app.services.brokers.kis` 패키지를 거치는데 그 `__init__` 이 주문 클라이언트를 import 하므로(hk 6145 `session_segment` 가 이미 같은 패키지의 `live_order_expiry` 에 의존한다) 그 루트를 경유한 도달만 허용 목록으로 인정하고, 라우터는 KIS 클라이언트를 `_HoldingsOnlyReader`(`fetch_my_stocks`/`fetch_my_us_stocks` 두 메서드만)로 감싼다. KIS 루트 밖에서 도달하는 주문 모듈은 테스트 실패다. 스케줄러·과거 백필·Go 클라이언트·주문 경로는 범위 밖이고, 테스트는 `tests/routers/test_research_minutes_ingest{,_auth,_db,_static_guard}.py`·`tests/services/research_candles/test_minute_ingest.py`(DB 는 CI)다.

**선물 market (hk 6424)**: `market="futures"` 항목은 같은 게이트·토큰·항목별 결과 모양으로 `research.kr_futures_candles_1m`에만 쓰며, 쓰기는 `ON CONFLICT (time_utc, symbol) DO NOTHING`이고 재전송은 0행이다(`retrieved_at`은 첫 수신). `symbol`은 `<PRODUCT>.<YYMM>` 정본이며 `product`·`contract_month`(YYMM)·`roll_state`·`session_segment`·`session_date`는 서버가 같은 Python 규칙(`parse_futures_contract_symbol`, `roll_state`, `session_segment_of("futures", …)`, `futures_session_date`)으로 다시 계산한다. 보내온 값은 선택 필드이며 서버 값과 다르면 항목별 `*_mismatch`로 거부하고, 서버는 그 값을 채택하지 않는다. `roll_state`의 앞/다음 판정에는 종목마스터의 상장 결제월이 필요하다: 공개 마스터(`fetch_master_rows`, 자격증명·선물 시세 게이트 없음)를 프로세스 안에서 1시간 캐시하며, 읽지 못하면 선물 항목은 `master_unavailable`로 거부한다(상태를 추측해 저장하지 않으며 재전송 가능). `venue`는 `KRX`만 받고 `value`는 없어야 한다(`field_not_applicable`). 주식 시장(kr/us) 항목에 선물 전용 필드가 실리면 같은 사유로 거부한다.

### 요청형 세션 분봉 보충 (hk 8113)

- `POST /trading/api/research-minutes/requests` 의 JSON과 같은 경로 `GET`의 query는 `market`, `symbol`, `venue`, `session` 네 필드만 받는다. 게이트와 토큰은 위 ingest 계약과 같다. KR은 현재 KST 날짜, US는 현재 ET 날짜의 요청으로 고정한다. 세션이 시작되기 전에는 대기한다. 지원 조합은 KRX의 `KRX_REGULAR|KRX_AFTER`, NTX의 `NXT_PRE|NXT_OVERLAP|NXT_POST`, NASD/NYSE/AMEX의 `US_PRE|US_REGULAR|US_POST`다. 활성 종목 마스터, NTX 적격 여부, US 거래소 일치도 확인한다. 문법상 유효하지만 지원하지 않는 조합은 `unsupported`다. `US_DAY` 보충과 날짜 지정은 범위 밖이다.
- API와 수집기가 기존 Redis를 공유한다. 정규화한 네 필드로 만든 키에 원자적으로 등록하고 1시간 TTL을 둔다. 각 등록은 UUID `request_id`를 가지며, queued/collecting 중 같은 키의 중복 등록은 같은 id를 돌려주고 TTL을 연장하지 않는다. 새 요청으로 재등록할 때는 새 id를 발급한다. GET은 `request_id`와 `queued|collecting|filled|unsupported|expired`를 반환하며 Redis에 키가 없으면 `expired`와 null id다. `filled`에는 `first_bar_time`과 `last_bar_time`을 반환한다. Redis를 사용할 수 없으면 요청 API는 503을 반환한다. 수집기의 중단된 claim은 10분 후에 다시 처리할 수 있다.
- 자동 대상에 `on_demand`를 고정 다음, 후보 점수 앞에 둔다. `SESSION_MINUTES_BUDGET_ON_DEMAND`는 기본 시장당 5종목이며 0은 수집 중지다. 예산 이월 없이 기존 시장별 상한을 적용하고 `targets_tiers`, `targets_cuts`, `on_demand_cuts`에 컷을 보고한다. 선택한 키와 요청 전용 종목은 `on_demand_requests`, `on_demand_only`로 제공한다. 요청 전용 종목은 키의 거래소·세션으로만 읽고 쓴다. 기존 `GET .../targets`의 종목 전용 `targeted_symbols` 배열에서는 이를 제외한다. 다른 단계에서도 독립적으로 선정된 종목의 일반 수집은 계속된다. 고정 종목에 대한 요청은 잔여 요청 예산에서 추가 페이지를 할당한다.
- 기존 Python 수집기가 KIS 속도 제한 아래 KR 시간 커서 또는 US `keyb`로 요청 세션 시작까지 거슬러 간다. KR은 추가 26페이지, US는 추가 8페이지 상한을 적용한다. 시작에 도달한 증거와 대상 세션 봉의 커밋을 확인한 뒤 `filled`로 바꾼다. provider 예외나 경계 증거 부족은 claim을 `queued`로 돌려 다음 collector 실행에서 재시도하며 TTL은 연장하지 않는다. KRX와 NTX의 봉을 합치지 않으며 요청형 쓰기는 닫힌 봉만 기존 research 표에 최초 수신 시각과 함께 삽입한다. `batch_id`는 `ondemand-<request_id>-<utc>`이며 first-receipt로 취급한다. 기존 봉, 저장된 점수 회차, 스케줄에는 쓰지 않는다.

### 종목 상세 분봉 read-through (hk 8126)

- MCP `get_ohlcv`와 웹 `/stock-detail/{market}/{symbol}/candles`의 KR/US `1m|5m|15m|30m`은 같은 research 분봉 reader를 사용한다. KR의 선택 인자 `venue` 기본값은 `KRX`이며 `NTX`로 NXT를 읽는다. US 거래소는 활성 종목 마스터에서 해석한다. 조회 시각(또는 MCP의 시장 현지 `end_date` cutoff) 기준 해당 거래소의 마지막 시작 세션에서 요청 개수만큼 역산한다. 다른 거래소·세션으로 범위를 채우지 않는다.
- 닫힌 원본 1분봉을 `(symbol, venue, session_segment, time_utc 범위)`로 읽는다. 전 범위가 저장되어 있으면 provider 호출은 0회다. 누락 범위가 최대 200분이고 활성 종목·거래소 조합이면 KIS 수집기와 같은 거래소·분봉 API로 최대 한 페이지를 읽는다. 실제 페이지는 더 짧을 수 있다(KR 약 30봉, US 최대 120봉). 수집기와 같은 닫힘 판정과 파서를 사용하고 `SqlMinuteWriter`로 수신 시각과 함께 삽입한다. 충돌 키 `(time_utc, symbol, venue)`는 기존 행과 최초 수신 시각을 보존한다. 집계는 같은 세션의 저장분에만 적용한다.
- 현재 세션의 당일 누락을 읽으면 요청을 read-through 전에 원자 등록한다. 첫 페이지가 요청한 최신 범위를 모두 채워도 세션 시작까지의 보충 요청을 유지한다. `batch_id`는 `ondemand-<request_id>-<utc>`이며 응답의 `request_id`와 저장 행을 연결한다. 같은 키가 이미 queued/collecting이면 같은 id와 저장 행을 돌려주고 read-through 공급자 호출을 반복하지 않는다. 두 응답의 선택 필드 `minute_read`는 `state`, `key`(기존 요청 API의 네 필드), `request_id`, `missing_minutes`를 담는다. `queued → accepted`, `collecting → running`이며, 요청 상태 `filled`는 `complete`다. 지원되지 않거나 수집기가 끝내도 요청 범위에 빈 분이 남으면 `failed`다. 빈 분의 무거래 여부를 추정하지 않는다. 응답의 기존 봉 배열에는 그 시점의 저장분을 돌려준다. 완료 기록의 마지막 봉보다 새 누락이 있으면 TTL을 갱신하지 않고 같은 키에 새 request id를 발급한다. 수집 게이트나 요청 예산이 꺼지면 부분 저장분과 `failed`를 반환한다.
- hk 8113 비동기 보충은 KIS 거래소의 당일 세션에 한정한다. 지난 날짜는 짧은 누락에만 날짜 지정 페이지를 요청하고 `backfill-` 배치로 분류한다. KIS P2가 활성화된 동안에는 동기 조회를 건너뛴다. 응답 `source=research`와 `minute_read.providers`는 저장분과 실제 공급자를 나타낸다. 이전 NTX 수집의 15:40–15:59 KIS `UNKNOWN` 행은 읽을 때만 `NXT_POST` 범위에 포함한다. 집계에 포함된 원본 봉의 거래대금이 하나라도 NULL이면 집계 거래대금도 NULL이다. Toss 통합 `US_DAY`와 KR 통합 Toss 이력은 보충 범위 밖이다. 시간봉, 일봉 이상, 암호화폐는 기존 reader를 사용한다.

- hk 8245의 `GET /trading/api/research-minutes/latest`는 기존 research-minutes machine-token 게이트를 사용한다. 세션 쿠키로 인증할 수 없다. `market=kr|us`, `symbol`, `venue`, `session`은 필수이고 `minutes`는 1–200(기본 30)이다. NXT의 정규화된 venue 키는 `NTX`다. KIS 분봉 수집 경로가 지원하는 거래소·세션만 조회한다. 미지원 조합은 `unsupported`, 당일 요청 세션이 열려 있지 않으면 `session_closed`를 반환한다. KRX 정규장 시간은 수능일 조정을 포함한 거래소 캘린더를 따르며 분봉 라벨에도 같은 창을 사용한다. 당일 read-through 요청이 있으면 `minute_read.request_id`와 `request_state`를 반환하며, 각 저장 봉의 batch id로 같은 요청을 조회할 수 있다. 현재 최신 구간이 완전해 `minute_read.state=complete`여도 세션 보충 요청은 queued일 수 있다. 공급자 오류는 저장 봉과 `provider_error`를 함께 반환하고, 요청은 queued 상태로 다음 collector 실행에 남는다.
- `GET /trading/api/research-minutes/latest-context`는 같은 research-minutes machine-token 게이트를 사용하며 쿠키 인증은 허용하지 않는다. `market=kr|us`와 `symbol`을 받고 뉴스(`get_news`의 기존 fetch 포함), 공시(`get_disclosures`), 종목별 `market_events`의 실적·배당·기업 이벤트(조회 시각 ±30일), 수급을 한 응답에 담는다. 기존 응답 키와 필드는 유지한다. 각 파트에는 `source`와 `basis_time`이 있다. 파트 상태는 `ok`(항목 있음), `confirmed_none`(관련 원천 조회가 완료되어 항목 없음), `not_confirmed`(조회하지 않았거나 실패; 예외 클래스만 노출), `stale`(최신 조회가 실패했으나 저장된 항목을 제공; `basis_time`은 그 항목의 저장/제공자 기준 시각), `unsupported` 중 하나다. 한국 수급은 investor group마다 최신 확정 일별 값을 tentative 값과 독립적으로 선택하고, 각 venue/market series에서 관측일 이하 최신 장중 스냅샷을 반환한다. Toss 투자자 랭킹은 요청 종목 증거가 아니므로 flow 항목에 `scope="market"`으로 표시하며, 종목별 수급은 `scope="symbol"`이다. 수급 항목은 `source`, `basis_time`, `unit`, `provisional`을 명시한다. `provider_calls`는 provider 전송 경계에서 센 실제 요청 시도(재시도 포함)의 합계이며, DB 읽기·클라이언트 생성·전송 전 실패는 포함하지 않는다. 기존 뉴스·공시·이벤트·수급 경로를 유지한다.
- hk 8725의 한국 종목 `fundamentals`와 `short_credit`는 저장소부터 읽는다. FnGuide는 요청일 KST의 `observed_date`가 없는 페이지만 요청 종목 한 개로 수집하고, 기존 writer를 거쳐 저장소에서 다시 읽는다. `Consensus` 항목에는 목표주가·EPS 리비전이 있고, `Invest`·`Finance`에는 저장된 모든 사실(범주·계정·`period_end`·`period_scope`)과 페이지별 관측일·수집 시각이 있다. 변경 없는 사실은 writer가 새 판을 만들지 않으므로 이전 저장일을 그대로 반환하고 다음 요청에서 다시 확인할 수 있다. 장중 첫 관측도 당일 자연키로 저장하며 `fetched_at`은 실제 수신 시각이다. 저녁 배치는 같은 종목·페이지·관측일의 기존 행을 `ON CONFLICT DO NOTHING`으로 유지하고 `existing_daily_skipped_pages`와 `existing_daily_skipped_symbols`를 보고한다. 읽는 곳은 위 hk 8730 표다.
- Toss는 KRX 정규장 종료 기준 최근 완료 거래일과 저장된 최신 제공자 `trade_date`를 비교한다. 오래됐거나 저장 행이 없으면 요청 종목 하나의 공매도·대차·신용 첫 페이지를 기존 수집기와 writer로 가져온다. 각 계열(공매도·대차·융자·대주)은 자체 `trade_date`·제공자 갱신 시각과 정확한 십진 문자열을 유지한다. 결측값은 그대로 두고, 제공자가 여전히 오래된 데이터만 반환하면 `SettledDataUnavailable`로 표시한다.
- 두 신규 파트는 병렬로 실행하며 각각 저장 조회·수집·커밋·재조회를 포함해 8초 예산을 쓴다. 기존 파트 처리 시간에 추가되는 예산은 최대 8초이며 비동기 취소 정리 시간은 별도다. 전송 시도는 재시도를 포함해 `provider_calls`에 합산한다(Toss 인증 교환 제외). 실패 시 저장 항목을 `stale`로 반환하고, 항목이 없으면 `not_confirmed`로 반환한다. 예외는 클래스명만 반환한다. 미국은 두 파트가 `unsupported`이며 추가 호출이 없다. 기존 writer와 테이블을 사용하며 별도 예약은 없다.
- `key`는 거래소·세션을 포함하며, `read_at`은 응답을 만든 시각이다. `quote`는 KR get_quote의 거래소별 최근 체결 경로 또는 US KIS 해외 현재가 경로를 사용한다. US 현재가에 시장 시각이 없으면 같은 거래소의 분봉에서 해당 세션의 마지막 체결 가격을 읽고 `kis_overseas_minute_last_trade`로 표시한다. 요청한 거래소·세션의 시장 시각이 확인된 가격만 돌려주며 시세의 `first_received_at`은 이 조회에서 공급자 응답을 받은 시각이다. `minute_read.bars`는 같은 세션의 닫힌 1분봉이며, 각 봉에는 시장 시각·저장된 최초 수신 시각·공급자를 남긴다.
- 각 부분의 `status`는 `ok|session_closed|confirmed_no_data|partial|unsupported|provider_error` 중 하나다. 공급자 실패는 예외 클래스만 표시한다. 범위에 빈 분이 남으면 `minute_read.state=partial`과 누락 개수, 반개구간 `[remaining_start, remaining_end)`, hk 8113의 `request_id`와 원래 `request_state`를 반환한다. `/requests` 상태 API도 같은 id를 반환한다. 빈 분봉 페이지로 전체 범위의 무거래를 확정하지 않는다. `provider_calls`는 시세와 분봉의 공급자 요청 시도 합계다. 각 부분에도 자체 호출 수를 제공하며 분봉은 저장분이 완전하면 0회, read-through 보충 페이지를 요청하면 1회다. KIS P2가 활성화된 동안에는 시세와 분봉 모두 KIS 호출을 건너뛰며, 저장된 분봉과 `partial` 시세 상태를 반환한다.

### TradingView alert record-only ingest (hk 7406)

`POST /trading/api/tradingview/alerts` (`app/routers/tradingview_alerts.py`) stores one TradingView alert in insert-only `research.tradingview_alerts`. The token is in the closed JSON body because TradingView webhooks cannot set a custom header; `AuthMiddleware` checks the exact-string `TRADINGVIEW_ALERT_INGEST_ENABLED == "true"` gate first (default off → 404 before DB), then missing token → 403 and constant-time body-token mismatch → 401. The body is capped at 4,096 bytes before FastAPI dependencies run. Payload keys are exactly `token`, `signal_id`, `strategy`, `strategy_version`, `symbol`, `timeframe`, `bar_close`, `side`, `price`, and `alert_fired_at`; unknown keys are refused and the token is never persisted. `bar_close` accepts an aware timestamp or the Pine hidden-plot epoch-milliseconds representation; `alert_fired_at` is aware `{{timenow}}`; `received_at` is database/server generated. `signal_id` is unique and conflicts do nothing; duplicate deliveries append a receipt to insert-only `research.tradingview_alert_duplicates` and return `already_present` with per-request `duplicate_count=1`.

The read-only `scripts/compare_tradingview_signals.py --from ... --to ...` compares the `TREND-TSMOM`/`v1`, `BINANCE:BTCUSDT.P`, 4h alert contract to AT `BTCUSDT` signals recomputed from the sealed strategy evaluator and existing complete-only 1m → UTC 4h aggregator. It bounds the requested window to 31 days and reports matched/missing/extra/direction mismatch counts, duplicate delivery receipts joined to the selected alert contract and bar-close window, repeated stored signal keys, price delta, and bar-close→alert and alert→receive latency. If a required complete-only AT bar is unavailable, its close is inconclusive and its alerts are excluded from signal-key comparison rather than called extra. It does not query fills. Any TradingView strategy tester fills are virtual and explicitly reported apart from broker fills. Operator setup and the one record-only alert Pine example are in `docs/runbooks/tradingview-alert-ingest.md`. The ingest endpoint itself stays record-only — no scheduler, order, or forwarding path is connected to it. A separately gated manual consumer, the hk 7442 TradingView alert → mock order bridge (see the broker·ledger contract), may read recorded alerts and produce at most one mock order per registered alert; its env gate, registry, dedupe on this table's `signal_id`, and mock-venue-only boundary are contracted there, not here. Tests: `tests/routers/test_tradingview_alerts.py`, `tests/services/test_hk7406_tradingview_comparison.py`, and `tests/test_hk7406_tradingview_migration.py`.

### TradingView Pine mirrors and export comparison (hk 7914)

`research/tradingview/` holds one Pine v6 strategy per mirrored AT rule, chart-only practice indicators, and a read-only comparison between a Strategy Tester trade export and an AT replay of the same rule. 🔴 It has no runtime path: no database, broker, order, scheduler or clock access, and no MCP tool. `strategy.*` results in TradingView are virtual backtester fills and are never broker fills or ledger evidence.

- **Pine mirrors**: `pine/level_plan_v1.pine` (`level-plan-v1`, `app/services/level_plans/rules.py` + `vocabulary.py`), `pine/trend_tsmom_v1.pine` (`TREND-TSMOM-v1`, `app/services/brokers/binance/trend/{strategy,constants,sizing}.py`), `pine/rsi_band_reentry.pine` (Upbit pullback family, hk 7255 RSI band re-entry, `app/services/upbit_krw_strategy/{signals,exits,constants}.py`). Each header names its AT source paths and the mirrored constants with their AT values, and states that fills are virtual. Inputs default to those constants. Pine rounds to `syminfo.mintick`, not the venue tick table, so a level can differ by under one tick.
- **Chart-only practice indicators**: `pine/practice_overlay.pine` is a Pine v6 indicator, not a strategy and not an AT rule mirror, so it has no AT source constants to reproduce. It places no orders; its price lines, zones, markers and table are practice annotations only, never fill evidence. Higher-timeframe requests use the previous closed higher-timeframe bar via the `[1]` shift with `lookahead_on`, and chart-timeframe drawings update only after confirmation.
- **Playbook**: `research/tradingview/README.md` — paste, set symbol/timeframe, zero commission/slippage, set the window, export "List of trades"; the suggested symbols are KR `005930`/`000660`/`105560`, US `SPY`/`QQQ`/`NVDA`, crypto `BTC`/`ETH` on the matching exchange.
- **Comparison**: `uv run python -m research.tradingview.compare_exports --rule level_plan|trend_tsmom|rsi_band --symbol S --bars BARS.csv --export TRADES.csv [--market M] [--export-tz ZONE] [--tolerance T]`. The export header contract is closed (unknown column → exit 2 with a message); dates without an offset need `--export-tz`. Bars come from the caller as `time,open,high,low,close[,volume]` (bar-end, timezone-aware) — the tool never reads a database. Exit code 0 whenever a comparison ran (diffs or not); the last stdout line is one JSON summary whose `mismatches = missing_in_export + extra_in_export + price_mismatches`, with per-pair entry/exit price, time and P&L deltas.
- **Replays use the AT rule modules, not copies**: `level_plan` calls `level_plans.rules.build_plan` per bar (test-spied), `trend_tsmom` calls `momentum_sign`/`realized_vol_annual`/`target_notional`, `rsi_band` calls `evaluate_pullback`/`evaluate_exit`/`hard_stop_price`/`triggers_reentry_ban`. Only the execution model (fill ordering, stop-first on a same-bar stop+target, no re-entry on a stopped/timed-out bar) is local and documented.
- **Tests**: `tests/research/tradingview/` (synthetic export+bars → 0 mismatches, shifted exit delta, unknown header, rule-module spy, Pine header contract, practice-overlay static contract, import boundary).

### 장중 급등·급락 관측 로그 (hk 6154)

잠들어 있던 ROB-222 순위 스냅샷(`invest_momentum_event_snapshots`)을 **삽입 전용 관측 로그**로 되살린다. 🔴 주문·승인·정책 경로와 무관하고, 스케줄러 등록은 없다(하드룰 6: DAG 는 `deploy/dagu/at-intraday-movers/` 사본, 등록은 설계 세션). 기본 KR 정규장 면과 기록 규칙은 이 절을 따른다. NXT/장후 면은 hk 6758 절을 따른다. 테마 이벤트(`upsert_theme`)는 범위 밖이다. 미국(3단계)은 hk 6510 이 아래 절로 더했다. 런북 `docs/runbooks/intraday-movers.md`.

- **삽입 전용**: `InvestMomentumEventSnapshotsRepository.insert_momentum` 은 `ON CONFLICT DO NOTHING` 이다(전 이름 `upsert_momentum` 은 덮어썼다). 같은 `(surface, snapshot_at, trade_type, market_type, order_type, symbol)` 재삽입은 값·행 수를 바꾸지 않는다. 기존 읽기(`query_service`/`coverage_service`/`list_*`) 출력 형태는 그대로다(행이 덮이지 않을 뿐). 🔴 하락(`down`) 행은 `list_candidate_signals`(조기 포착 후보 점수)에서 제외한다(`NON_CANDIDATE_ORDER_TYPES`) — 최신 스냅샷 선택·이전 순위·점수 모두. 하락 종목이 후보로 오르거나 하락만 있는 최신 스냅샷이 이전 후보를 가리지 않게 한다.
- 🔴 **원문 payload 를 저장하지 않는다 (hk 8655)**: `insert_momentum` 이 모든 면(KR·US·Benzinga Pro)의 단일 통로이며 `raw_payload` 를 `slim_raw_payload` 로 줄여 쓴다. 제공자 응답 원문은 어떤 독자도 읽지 않았고 표 크기의 약 절반(압축 575 MiB)이었다. 남기는 키는 `trade_value_basis` 하나(저장된 `trade_value` 가 제공자 값인지 `price × volume` 인지, 아래 hk 6510)이고 그 밖은 `NULL` 이다(빈 객체 아님). 독자 열(`market`·`trading_date`·`order_type`·`symbol`·`rank`·`change_rate`·`trade_value`·`surface`·`source`·`first_received_at`·`asset_type`·`field_reasons`·`snapshot_at`)은 바뀌지 않는다(Factortrail 보드가 이 표를 직접 읽는다, hk 8203). 기존 행은 마이그레이션 `20261210_hk8655_momentum_raw` 이 id 구간 20,000개 단위의 자기 트랜잭션 UPDATE 로 같은 규칙으로 줄인다(`updated_at` 불변, 재실행은 0행, 되돌림 없음, 공간 회수는 운영자의 VACUUM FULL/pg_repack).
- **오래된 US 행 정리 (hk 8655)**: 수동 CLI `scripts/prune_us_momentum_snapshots.py --database-url-env NAME [--keep-days 7] [--commit]`(기본 미리보기, 7일 미만 거부, 거래일 하나가 한 트랜잭션, 출력은 건수뿐)와 미등록 Dagu 사본 `deploy/dagu/at-us-momentum-retention/`. US `trading_date` 가 오늘(ET) − 7일보다 이른 행에서 `(symbol, session, side)` 그룹마다 독자가 읽는 행만 남기고 지운다: `first_captures`/`session_observation`/`retro_timeline` 순서(`snapshot_at, rank, trade_type, market_type`)의 첫 행, `us_mover_causes` 순서(`first_received_at, rank`)의 첫 행과 최저 순위 행, 소스마다 첫 행(`sources`). 동률은 모두 남긴다. "그룹당 첫 포착 한 행"만 남기면 `best_rank` 와 `sources` 가 달라져서 위 합집합을 쓴다(2026-12-02 US: 139,118행 중 30,813행 유지). KR 행과 최근 7일(후보 점수가 읽는 창)은 건드리지 않는다. 재실행은 더 지우지 않는다. 🔴 보존되지 않는 것: 그 날 중간 시각을 `as_of` 로 고정한 `us_mover_causes` 재생과 `us_premarket_forward` 의 실행별 시계열(7일보다 오래된 날). 스케줄 등록·첫 실행은 설계 세션이 한다.
- **면**: `stock:KRX:ALL:{up,down,priceTop}` = 상승·하락·거래대금. 하락 순위는 네이버 `orderType=down` 이다(2026-11-24 공개 GET 확인: HTTP 200, 같은 응답 모양, 음수 `prevChangeRate`; `low`/`lowTop`/`downTop`/`fall` 은 HTTP 400). 픽스처 `tests/fixtures/naver_stock/`.
- **상태 표 `invest_momentum_event_runs`** (마이그레이션 `20261124_hk6154_momentum_runs`, 추가형, `at_app` SELECT·INSERT 조건부 GRANT): (`run_id`, `surface`) 당 한 행, `status ∈ ok|empty|error` + 닫힌 `reason`(`empty`=`no_rows`; `error`= `http_4xx|http_5xx|auth|rate_limited|timeout|transport|bad_response|unparseable|unexpected|source_unavailable`), `row_count`. DB CHECK 가 조합을 강제한다. 🔴 `error`/`empty` 는 순위 행을 쓰지 않고, 예외 문자열은 저장하지 않는다. 한 면의 순위 행과 상태 행은 한 트랜잭션이며 상태 행을 먼저 넣고 이미 있으면(같은 `snapshot_at` 재실행) 그 면은 아무것도 쓰지 않는다. `run_id` 는 `snapshot_at` 에서 결정적으로 유도한다.
- **세션 가드**: KRX 정규장 `[09:00, 15:30)` KST AND XKRX 거래일(`is_trading_session`, fail-closed)일 때만 가져오고 쓴다. 아니면 `outside_session` 으로 끝난다. 쓰기는 CLI `--dry-run` 이 아니고 `INVEST_MOMENTUM_EVENTS_COMMIT_ENABLED`(기본 false, 이 PR 은 켜지 않는다)가 true 일 때만 일어난다.
- **최초 포착**: `intraday.first_captures(session, trading_date, market="kr")` 는 읽기 시점 계산(새 표 없음)이다. 종목별 그날 가장 이른 `snapshot_at` 의 면·순위·등락률·거래대금, 동률은 순위→order_type→trade_type→market_type 순. 후속(hk 6171 retro 타임라인)이 읽는 평범한 읽기 함수다.
- **MCP 조회 (hk 6616)**: `get_momentum_candidates(market="kr")` 의 기존 점수·출력은 바이트 동일하다. US 동작과 필터·상태 계약은 아래 hk 6510 절을 따른다.
- **6145 연동**: 수집 대상 출처 `intraday_movers`(KR 최초 포착 종목 — US 는 hk 6510 절 참조)가 `TARGET_ORIGIN_ORDER` 끝(pick log 다음)에 있어 상한에서 가장 먼저 잘린다. 조회 실패는 다른 출처처럼 `error_details` 에 보고되고 실행은 계속된다. 🔴 KIS `inquire_minute_chart` 는 `n=200` 이어도 호출당 약 30봉만 주므로, 오늘 분봉 행이 없는 새 종목은 `end_time`(`FID_INPUT_HOUR_1`, `HHMMSS`) 커서로 한 페이지를 더 읽어 합친다(`backfill_symbols`/`backfill_pages`). `end_time` 은 `inquire_minute_chart` 의 추가 선택 인자(기본 동작 불변)다. 추가 페이지 실패는 첫 페이지를 지우지 않는다.
- **금지**: 이 경로가 `review.screener_pick_log` 에 쓰는 것(하드룰 13), 주문·원장·승인·브로커 변경 모듈 import(정적 테스트), 스케줄러 등록, 상태 없는 빈 순위를 성공으로 기록하는 것.
- **테스트**: `tests/services/invest_momentum_events/test_intraday.py`(순수), `test_intraday_db.py`(CI DB), `tests/services/research_candles/test_session_minutes_{targets,earlier_page}.py`, `tests/scripts/test_dagu_intraday_movers_dag.py`.

### KR 급등락 관측 장외 세션 (hk 6758)

기존 hk 6154 KR 정규장 관측 로그를 NXT 장전과 NXT/KRX 장후로 확장한다. 같은 `invest_momentum_event_snapshots` 삽입 전용 표, `invest_momentum_event_runs` 상태 표, `run_id`·surface별 최초 기록 규칙을 쓴다. 주문·승인·정책 경로는 없고, `INVEST_MOMENTUM_EVENTS_COMMIT_ENABLED` 게이트는 기존과 동일하며 기본값을 바꾸지 않는다.

- **창(Asia/Seoul, 시작 포함·끝 배타, XKRX 거래일만)**: NXT 장전 `[08:00, 08:50)`, 기존 KRX 정규장 `[09:00, 15:30)`, NXT 장후 `[16:00, 20:00)`, KRX 애프터마켓 `[16:00, 20:00)`. 이 창 밖은 `outside_session`이며 fetch·DB 쓰기 모두 0이다. 08:50–09:00 및 15:30–16:00은 수집하지 않는다. 휴장·캘린더 판독 실패도 fail-closed다.
- **면 이름**: 신규 면은 `stock:<source>:<venue>:<session>:ALL:<side>`다. 예: `stock:naver_stock:NXT:nxt_pre:ALL:up`, `stock:kis_domestic_ranking:NXT:nxt_post:ALL:down`, `stock:naver_stock:KRX:krx_after:ALL:up`. venue와 관측 session은 면 문자열에 남으며, `first_captures`는 신규 면의 저장된 문자열을 반환한다. 기존 정규장 `stock:KRX:ALL:<side>` 면과 그 읽기 출력은 바뀌지 않는다.
- **소스 선택**: 기존 Naver `fetch_domestic_stock_default`의 venue 선택 인자(`trade_type=NXT|KRX`)를 장외면에도 사용한다. NXT 요청이 문서화된 미지원 응답(HTTP 400/404)일 때만 KIS read-only domestic ranking의 `market="NX"`로 대체한다(hk 7092 — 401/403은 `auth`, 429는 `rate_limited`, 그 밖의 4xx는 `http_4xx`로 Naver 면 오류로 남고 폴백하지 않는다). KIS 등락 면은 `fluctuation_rank` up/down, 거래량 면은 `volume_rank`를 사용하고 source를 `kis_domestic_ranking`으로 보존한다. 그 밖의 Naver 오류를 빈 응답이나 다른 소스로 숨기지 않는다. 값은 Decimal 문자열 기반이고 잘못된 응답은 `error` 면이다. KIS 행의 종목코드는 `stck_shrn_iscd`/`mksc_shrn_iscd`의 6자 영숫자 단축코드(숫자·대문자 A–Z)를 받고 소문자는 대문자로 정규화한다(hk 7092 — 숫자 전용 판정으로 영문 포함 코드를 버리지 않는다). KIS `hts_avls`는 1억 KRW 단위이므로 저장 전 정확한 Decimal로 100,000,000을 곱해 KRW `market_cap`으로 맞춘다(단위 표지 `hts_avls_unit_krw`는 `raw_payload`에 더 이상 남기지 않는다, hk 8655).
- **정규장 골든**: `[09:00,15:30)`의 기존 Naver 요청 인자, surface 문자열, 저장 필드, 면별 순서 및 status/commit 동작은 그대로 유지한다.
- **마이그레이션**: `20261126_hk6758_kr_mover_source`는 관측 표 source CHECK에 `kis_domestic_ranking`을 `NOT VALID`로 추가하고 `_val` 후속 리비전이 검증한다. 다운그레이드는 해당 source 행 또는 source가 포함된 면 상태가 있으면 거부한다.
- **DAG 사본**: `deploy/dagu/at-intraday-movers/at-intraday-movers.yaml`은 평일 NXT pre 08:00–08:45, 기존 정규장 09:00–15:25, 두 장후 면 16:00–19:55 KST의 5분 간격을 표현한다. 파일은 사본이고 등록하지 않는다.
- **테스트**: `tests/services/invest_momentum_events/test_intraday.py`는 녹화형 Naver/KIS 응답, fake clock, 장외면/대체 소스 및 정규장 golden을 DB 없이 확인한다. DAG 복사본은 `tests/scripts/test_dagu_intraday_movers_dag.py`로 검사한다.

### 미국 장중 급등·급락 관측 로그 (hk 6510, hk 6663, hk 6572)

DELL·URBN 이 프리마켓(04:xx ET) 급락 목록에 있었지만 그 세션의 분봉 수집 대상이 아니어서 나중에 재생할 수 없었다(dots, hk 6039 comment 33778). 미국판은 hk 6154 와 **같은 표·같은 삽입 전용 규율**을 쓴다. hk 6663 은 KIS 해외 랭킹 4종, Toss rankings, Benzinga market movers 를 추가한다. 🔴 주문·승인·정책 경로와 무관하고, 스케줄러 등록은 없다(하드룰 6: DAG 사본 `deploy/dagu/at-intraday-movers/at-us-intraday-movers.yaml`, 등록은 설계 세션). 런북 `docs/runbooks/intraday-movers.md`.

- **소스(각 소스·면마다 응답 상태를 남긴다)**: ① `alpaca_screener` — paper-data 자격증명(`ALPACA_DATA_API_KEY_ID`/`ALPACA_DATA_API_SECRET_KEY`)으로 기존 세 면을 읽는다. ② `kis_overseas_ranking` — 기존 `HHDFS76290000` 상승·하락. ③ `kis_overseas_price_fluct` — `HHDFS76260000` 가격급등락(상승·하락). ④ `kis_overseas_volume_surge` — `HHDFS76270000` 거래량급증(active). ⑤ `kis_overseas_new_highlow` — `HHDFS76300000` 신고·신저가(상승·하락). ⑥ `kis_overseas_volume_power` — `HHDFS76280000` 매수체결강도(active). ③–⑥은 KIS 기존 읽기 클라이언트·토큰·rate limiter를 쓰고 NAS/NYS/AMS를 모두 조회한다. **한 소스·면의 세 거래소 중 하나라도 실패하면 그 면 전체가 `error`**이며 부분 순위를 쓰지 않는다. KIS 근거: [가격급등락](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/price_fluct/price_fluct.py) · [거래량급증](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/volume_surge/volume_surge.py) · [신고/신저가](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/new_highlow/new_highlow.py) · [매수체결강도](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/volume_power/volume_power.py). ⑦ `toss_rankings` — 기존 `TossReadClient.rankings` 의 `GET /api/v1/rankings`, marketCountry=US. TOP_GAINERS/LOSERS 는 duration=1d, active 는 시장 거래대금 순위를 기준으로 거래량 순위를 결합한다. RANKING 그룹의 기존 5/s limiter를 공유한다. [공식 OpenAPI 1.2.28](https://openapi.tossinvest.com/openapi-docs/latest/openapi.json). ⑧ `benzinga_market_movers` — trial source. `GET https://api.benzinga.com/api/v1/market/movers`; env `BENZINGA_API_KEY`, `Accept: application/json`, query `token`만 인증에 사용하고 키는 로그에 남기지 않는다. 응답 `result.gainers`/`result.losers` 를 up/down 으로 기록한다. [공식 Market Movers API](https://docs.benzinga.com/api-reference/market-data/get-market-movers). Alpaca·Benzinga 호출은 고정 호스트·redirect 거부·JSON 응답만 받는다. 🔴 사이트 스크레이핑 없음.
- **면·세션·행**: 면은 `us:<source>:<session>:<side>`, `session ∈ us_pre|us_regular|us_post`(04:00 ET–개장 / 개장–마감 / 마감–20:00 ET, `session_segment_of("us", …)` = 6145 와 같은 창), `side ∈ up|down|active`. 행은 `market='us'`, `trade_type='US'`, `market_type` = KIS 거래소 코드(`NAS`/`NYS`/`AMS`) 또는 Alpaca `US`, `order_type`=side, `trading_date` = **ET 거래일**. 닫힌 `source` 집합은 `alpaca_screener`, `kis_overseas_ranking`, `benzinga_pro`, `kis_overseas_price_fluct`, `kis_overseas_volume_surge`, `kis_overseas_new_highlow`, `kis_overseas_volume_power`, `toss_rankings`, `benzinga_market_movers`다. 기존 표에 세 열을 더한다(추가형): `asset_type`(닫힌 `common_stock|etf|leveraged_etf|right_or_warrant|unknown`), `first_received_at`(그 행을 처음 받은 시각, 삽입 전용), `field_reasons`(제공자가 주지 않는 필드의 닫힌 사유). KR 행은 세 열이 NULL 이고 바이트 동일하다(마이그레이션 `20261125_hk6510_us_movers` + `_val`, market/source CHECK 확장은 NOT VALID 추가 후 VALIDATE, `at_app` grant 변경 없음, downgrade 는 us 행이 있으면 거부). hk 6663 은 source CHECK 만 추가 확장(`20261126_hk6663_us_mover_sources` + `_val`, NOT VALID 후 VALIDATE)하며 새 source 행이나 상태 면이 존재하면 downgrade 를 거부한다.
- **필드**: `price`·`change_rate`(전일 정규장 종가 대비)·`volume`·`trade_value`(달러 거래대금). 제공자가 달러 거래대금을 주지 않으면 **같은 행의 보고된 `price × volume`**(정확한 Decimal)을 쓰고 `raw_payload.trade_value_basis="price_times_volume"` 로 표시한다(이 키가 `raw_payload` 에 남는 유일한 내용이다, hk 8655; 둘 중 하나라도 없으면 NULL + `field_reasons`). `asset_type` 은 `us_symbol_universe`(`security_type`/`leverage_factor`/`is_common_stock`/`name_en`)에서만 유도한다 — 행이 없으면 `unknown`+`not_in_symbol_universe`, 마스터 읽기가 실패하면 `unknown`+`unavailable`, 변환 불가는 `unknown`+`unavailable`. 🔴 `security_type` 이 없을 때 `is_common_stock=False` 만으로 ETF 로 단정하지 않는다: 그 플래그는 우선주·예탁증서·채권·신탁에도 False 이므로 이름이 warrant/right 일 때만 `right_or_warrant`, 그 밖은 `unknown` 이다(fund 증거는 `security_type` 뿐). hk 6572: 인식되지 않는 `security_type` 라벨이거나 라벨이 없어도 `leverage_factor != 1` 또는 레버리지 이름 토큰이 있으면 `leveraged_etf` 다 — 제공자 라벨이 레버리지 상품을 `unknown` 으로 숨기지 않는다(`is_common_stock=True` 의 긍정 분류는 그대로 우선). 어떤 NULL 도 0 으로 채우지 않는다.
- **상태 표**: hk 6154 와 같은 `invest_momentum_event_runs` 에 (`run_id`, `surface`) 한 행. `run_id` 는 `snapshot_at` 의 uuid5(6510 전용 namespace). 닫힌 reason 어휘에 `source_unavailable` 을 더한다(리더·자격증명이 없어 시도조차 못 한 소스 — 빈 순위로 보이면 안 된다). hk 6663 소스마다 `us:<source>:<session>:<side>` 면을 따로 기록하며 한 면의 행과 상태 행은 한 트랜잭션이고 상태 행을 먼저 넣으므로 같은 `snapshot_at` 재실행은 아무것도 쓰지 않는다.
- **세션 가드**: 04:00–20:00 ET AND XNYS 거래일에서만 가져오고 쓴다(아니면 `outside_session`, fetch 0). 쓰기는 CLI `--dry-run` 이 아니고 `INVEST_MOMENTUM_EVENTS_COMMIT_ENABLED`(KR 과 같은 게이트, 기본 false)가 true 일 때만.
- **CLI**: `scripts/us_intraday_movers.py`(`--dry-run`). 자격증명이 없는 소스는 그 면들이 `source_unavailable` 이고 종료 코드 1 이다. 상태가 `error` 인 면이 하나라도 있으면 1, `empty` 는 실패가 아니다.
- **KIS 거래량 하한 (hk 6572)**: 다섯 KIS 면 전부(updown-rate `HHDFS76290000` + 랭킹 4종 `HHDFS76260000/76270000/76300000/76280000`)가 문서화된 `VOL_RANG` 요청 파라미터를 보낸다 — 공식 샘플 주석 기준 코드 `0`=전체, `1`=1백주+, `2`=1천주+, `3`=1만주+, `4`=10만주+, `5`=100만주+, `6`=1000만주+ ([updown_rate](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/updown_rate/updown_rate.py), [price_fluct](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/price_fluct/price_fluct.py), [volume_surge](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/volume_surge/volume_surge.py), [new_highlow](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/new_highlow/new_highlow.py), [volume_power](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/volume_power/volume_power.py), 2026-11-25 확인). `KIS_VOL_RANG="4"`(10만주 이상)를 쓴다 — 이전 `"1"`(100주)은 면당 ~90개의 비유동 행을 채웠다. `MINX` 는 N분전 비교 창(거래량 조건이 아니다)이라 그대로 `"0"`, `NDAY="0"` 도 그대로다. 제공자가 서버 측에서 거르지만, 보고된 `volume` 이 하한 미만인 행이 오면 클라이언트 측 방어 필터(`_apply_kis_volume_floor`)가 저장하지 않는다 — `volume` 이 NULL(판독 불가)이면 하한 미달을 증명할 수 없으므로 행은 남고 `field_reasons` 사유가 붙는다. 어느 면이든 자격 행이 없으면 `empty`/`no_rows` 이며 `error` 가 아니다. 다른 소스(Alpaca·Toss·Benzinga)와 KR 수집은 바뀌지 않는다.
- **6145 연동**: `build_targets(market="us")` 도 `intraday_movers` 단계를 쓴다 — US 최초 포착(`first_captures(market="us")`, ET 거래일)의 순서는 hk 6554 절의 점수 순서를 쓴다(최초 포착 시각 → 순위 순이 아니다), 예산 `SESSION_MINUTES_BUDGET_INTRADAY`, 고정 단계는 자르지 않는다. 당일 US 분봉(`public.us_candles_1m.session_date`)이 이미 있는 종목은 예산에서 보호된다. 새로 승격된 종목의 첫 수집은 KIS 해외 분봉 `keyb` 커서로 **세션 시작(04:00 ET)까지** 최대 `US_BACKFILL_MAX_PAGES`(8) 페이지를 더 읽어 합친다(실패한 이전 페이지는 최신 페이지를 지우지 않고 `error_details` 에 남긴다). 🔴 backfill 완료 판정은 **행 존재가 아니라 오늘 그 종목의 가장 이른 봉 시각**이다(`load_earliest_rows_today` vs 04:00 ET): 이전 페이지가 실패해 최신 페이지만 저장된 종목은 다음 실행이 다시 페이지를 읽고, 가장 이른 봉이 04:00 ET 에 닿아야 후보에서 빠진다. `first_captures` 는 US 행에서 저장된 면 문자열을 그대로 돌려준다(세션은 열이 아니다) — KR 출력은 바뀌지 않는다. `build_targets(market="us")` 는 이제 `first_captures` 를 쓰지 않는다(아래 hk 6554 절).
- **US 장중 승격 순서·필터 (hk 6554)**: `build_targets(market="us")` 의 `intraday_movers` 후보는 `intraday.us_mover_rows_today`(오늘 모든 실행의 US 행, 읽기 전용)를 `research_candles/us_mover_score.score_us_movers`(순수 함수)가 점수화한 순서다. 정렬 키는 (1) 자산 `unknown` 을 맨 뒤로(제외하지 않는다 — 한 번의 마스터 실패가 그 실행의 미국 승격 전부를 조용히 빼지 않게), (2) 거래대금 ≥ `SESSION_MINUTES_US_MOVER_MIN_DOLLAR_VOLUME`(기본 100000 USD, **임시 값** — 11-25 실측으로 다시 확인) 버킷이 먼저, NULL 거래대금은 낮은 버킷이고 값은 null 이다(0 이 아니다), (3) 오늘 모든 실행의 최고(최소) 순위, (4) 거래대금 내림차순(NULL 은 같은 버킷에서 뒤), (5) 심볼. 🔴 자산 `right_or_warrant`(양성 근거)만 후보에서 제외하며 사유는 `not_common_or_etf` 다. 하한은 제외가 아니라 버킷이라, 얇은 종목은 단계 예산에 따라 `budget_cut` 으로 잘리고 점수 입력이 보고된다. 오늘 분봉이 이미 있는 종목의 보호는 그대로다. 실행 JSON 의 `targets_decisions`(US 만 — KR 출력에는 키가 없다)는 종목별 **최종** 결과(`decision` `selected`/`cut`, `tier`, `reason`, 점수 입력 `best_rank`·`dollar_volume`·`asset_type`·`liquidity`·`first_captured_at`·`protected`·`position`)를 담는다. 사유 어휘는 `budget_cut`·`not_common_or_etf` 뿐이다. 다른 단계가 뽑은 제외 종목은 `selected` 로 기록된다. `scripts/diagnose_session_coverage.py --market us --date D --collect-report RUN.json` 이 그 거래일의 실행별 결정을 `decisions` 로 출력한다. `targets_decisions` 가 없는 과거 실행은 건너뛴다(추정하지 않는다). 근거: 2026-11-25 pi dry-run — 21:20 KST 최초 포착 얇은 종목이 40 칸을 채워 21:25 KST 순위 14·거래대금 큰 URBN 이 `budget_cut` 으로 잘렸다.
- **MCP 후보 조회 (hk 6616 / hk 6663)**: `get_momentum_candidates(market="us")` 는 별도 시장 요청 없이 저장된 snapshot/run 만 읽는다. 새 소스는 기존 관측과 동일 점수·정렬로 후보에 합쳐지고 각 source status 에 나타난다. `benzinga_pro` 와 `benzinga_market_movers` 는 `source_label="trial"` 로 표시된다. 점수 규칙은 바뀌지 않는다.
- **MCP 필터·수집 상태 (hk 6616 / hk 6663)**: `session`, `side`, `source`, `min_dollar_volume`, `limit` 은 선택 필터다. 지원 면은 기존 KIS up/down, Alpaca up/down/active, Benzinga Pro up/down과 함께 KIS price fluct up/down, volume surge active, new highlow up/down, volume power active, Toss up/down/active, Benzinga movers up/down이다. 상태는 `ok|empty|error|not_collected|unsupported`; 미지원 면은 `unsupported`다. 새 소스도 기존 선택 관측의 거래대금 버킷·순위 로직을 공유하고 NULL 은 0으로 간주하지 않는다. `error` 또는 미수집 지원 면은 무움직임의 증거가 아니다. 읽기 전용이며 KR 출력·도구 이름·점수 규칙은 바뀌지 않는다.
- **금지**: `review.screener_pick_log` 쓰기(하드룰 13), 주문·원장·승인·브로커 변경 모듈 import(정적 테스트 — US CLI 만 KIS 읽기 클라이언트를 import 한다), 스케줄러 등록, 빈 순위를 성공으로 기록하는 것, 벤징가·뉴스·스크레이핑.
- **테스트**: `tests/services/invest_momentum_events/test_us_intraday.py`, `test_us_new_sources.py`, `test_us_intraday_db.py`(CI DB), `tests/test_hk6510_us_movers_migration.py`, `tests/test_hk6663_us_mover_sources_migration.py`, session-minutes tier/target 테스트. 신규 샘플 픽스처는 공식 응답 구조를 기록한 `*_doc_example.json` 이며 live 응답 캡처가 아니다.

### 선물 시세 읽기·분봉 수집 — KIS 실전 선물 시세 view + research 선물 분봉 (hk 6148)

설계 `hk:doc design/2026-11-24/at-session-timeline` §1(선물 행)·§5, 결정 `decision/2026-11-24/at-session-timeline` 항목 2·3. 🔴 주문·취소·승인·원장 경로, `app/services/kis_futures_mock/*` 동작(상수·달력은 읽기만), 옵션·주식선물, 5750 overnight_context, retro/v1, Dagu 등록, 과거 백필은 범위 밖이다. 스케줄러 등록 없음(하드룰 6).

- **게이트**: `KIS_FUTURES_QUOTES_ENABLED` 정확히 `"true"`(기본 off, 기존 `KIS_FUTURES_READ_ENABLED` 와 별개). `open_quotes_view()` 가 KIS 클라이언트를 만들기 **전에**, KIS 계층(`futures_quotes.py`)이 토큰 조회 전과 후에 다시 검사한다(꺼지면 `FuturesQuotesGateOff`, CLI 종료 코드 2). 실전 호스트(`https://openapi.koreainvestment.com:9443`)·실전 앱키 네임스페이스만 쓰며 새 자격증명은 없다. 모의 클라이언트·다른 호스트는 요청 전에 거부된다.
- **표면**: `app/services/brokers/kis/futures_quotes.py`(`/uapi/domestic-futureoption/v1/quotations/` 두 경로뿐 — 시세 `inquire-price` TR `FHMIF10000000`, 분봉 `inquire-time-fuopchartprice` TR `FHKIF03020200`, 시장 코드 `F`; 근거: KIS 공식 샘플 `examples_llm/domestic_futureoption/{inquire_price,inquire_time_fuopchartprice}/`와 `examples_user/domestic_futureoption/domestic_futureoption_functions.py`, https://github.com/koreainvestment/open-trading-api) + `KISClient.quote_futures_{master,price,minutes}` + 읽기 view `app/services/kis_futures_quotes/view.py`(`price`·`minute_bars`·`master`·`close` — 종목마스터는 계약월 해석에 필요한 공개 다운로드). `/trading/` 경로·주문 TR·계좌번호는 도달 불가(정적 테스트 `tests/services/kis_futures_quotes/test_view_and_layer.py`가 import·문자열 상수·허용 메서드를 고정한다). `[unverified]` 미니 선물도 시장 코드 `F` 인지, `stck_cntg_hour` 가 시작 라벨인지는 운영자 첫 스모크로 확인한다.
- **🔴 야간은 `unsupported`**: KIS 공식 샘플에 야간 시세·분봉 TR 이 없다(야간 샘플은 잔고·주문·체결·증거금뿐, 야간 시세는 실시간 웹소켓). `minute_bars(session="night")` 는 `FuturesQuotesUnsupported` 이고 수집기 출력은 `night: "unsupported"` 로 이를 드러낸다(0행을 조용히 두지 않는다). 야간 TR 이 문서화되면 별도 PR.
- **닫힌 상품·계약월**(`contracts.py`): KOSPI200 선물(`F200`, 마스터 상품종류 `1`, 이름 `F YYYYMM` — `[unverified]` 레포의 기존 마스터 픽스처 기준)과 미니 KOSPI200 선물(`MF200`, kis_futures_mock 상수 재사용). 근월·차근월은 종목마스터 행(상품종류·기초자산·이름 패턴·단축코드의 연도 숫자·월 일치)에서만 정하고 코드를 추측하지 않는다. 같은 달에 단축코드가 둘이면 그 달은 버린다. `roll_state` ∈ {front, next, expiring, expired}: expired = 최종거래일 다음 날부터, expiring = 최종거래일이 든 주(월–일)의 최종거래일까지, 그 외는 만료 전 계약 중 순서(근월=front, 차근월=next, 셋째 이후는 `ValueError`). 최종거래일 = 둘째 목요일 — kis_futures_mock 달력 범위(2026-11-23~12-30) 안에서는 휴장 보정, **밖에서는 휴장 보정 없는 둘째 목요일**(docstring 에 명시).
- **세션·거래일**(`session_segment.py`, `session_segment_of("futures", …)`·`futures_session_date`, venue 무시, KR/US 출력은 바이트 동일): KST 시작 시각 기준 08:45–15:45 `FUT_DAY`(XKRX 거래일만, `session_date` = 그 날), 18:00–익일 06:00 `FUT_NIGHT`(그 야간이 **시작된 날** D 가 XKRX 거래일일 때만, `session_date` = D 다음 XKRX 거래일 — 금요일 야간 → 월요일, 휴일 전날 야간 → 휴일 다음 거래일), 그 밖·비거래일·달력이 다음 거래일을 확인하지 못하면 `UNKNOWN` + `session_date` NULL(추측 없음). `session_date` 규칙은 시세 행에만 쓴다.
- **표**: `research.kr_futures_candles_1m`(마이그레이션 `20261124_hk6148_futures_min`, 추가형) — `time_utc`(봉 시작)·`symbol`(`MF200.2612`)·`product`·`contract_month`(YYMM)·`roll_state`·`session_segment`(FUT_DAY|FUT_NIGHT|UNKNOWN)·`session_date`(nullable)·`source`(KIS|UNKNOWN)·OHLC·`volume`·`retrieved_at`(최초 수신)·`batch_id`, PK `(time_utc, symbol)`. `value` 열은 없다(`acml_tr_pbmn` 은 누적, 분 단위 값 미증명 — 6145 와 같은 이유). `open_interest` 열도 없다(분봉 TR 은 미결제약정을 봉별로 주지 않는다). timescaledb 가 있을 때만 하이퍼테이블, 보관·refresh 정책 없음, `at_app` 조건부 GRANT(SELECT·INSERT, 하드룰 18), downgrade 는 행이 있으면 거부.
- **수집기**: `app/services/research_candles/futures_minutes_collector.py` + 수동 CLI `scripts/collect_futures_minutes.py [--dry-run]`(6145 수집기의 대상 선정 코드는 건드리지 않았다). 마스터에서 근월·차근월을 해석해 당일(KST) 주간 분봉을 읽고, 닫힌 봉(`시작 + 1분 + 10초 <= 요청 직전`)만 `ON CONFLICT (time_utc, symbol) DO NOTHING` 으로 쓴다(재실행은 0행·`retrieved_at` 불변). 출력 JSON: `inserted`/`already_present`/`skipped_forming`/`skipped_invalid`/`products_resolved`/`night`/`errors`/(dry-run 만) `samples`(+`error_details`: 종목·예외 클래스만), 종료 코드 0 = 정상·1 = 오류·2 = 게이트 꺼짐. 해석되지 않은 상품은 `UnresolvedProduct` 오류다.
- **진단**: `scripts/diagnose_session_coverage.py --market futures --date D`(같은 READ ONLY·8초 규칙). 예상 분은 주간 세션만이고 야간 행은 예상 0 으로 따로 나오며 `night_collection: "unsupported"` 가 붙는다.
- **DAG 사본**: `deploy/dagu/at-futures-minutes/`(주간 월–금 08:40–15:50 KST, 야간 월–금 17:55–익일 06:10 KST, 5분 간격 — 등록되지 않는 복사본, 등록은 별도 운영자 승인). **테스트**: `tests/services/kis_futures_quotes/`, `tests/services/research_candles/test_futures_{session_segment,minutes_collector,session_coverage,minutes_db}.py`, `tests/test_hk6148_futures_minutes_migration_db.py`, `tests/scripts/test_dagu_futures_minutes_dags.py`(DB 는 CI). 런북 `docs/runbooks/futures-minutes.md`.

### 투자자 수급 history 종가의 출처 표시 (hk 6317)

`get_investor_trends`(`data[]`, `period=week|month` 버킷 포함)와 `get_intraday_investor_flow`의 `confirmed.history[]`가 내는 `close`는 네이버 모바일 trend JSON의 `closePrice`(`app/services/naver_finance/investor.py` `_parse_trend_row`, `fundamentals_sources_naver._fetch_investor_trends_naver`)다. 이 값은 KRX 정규장 확정 종가가 아니다. 2026-11-24 005930은 네이버가 `closePrice` 182,900을 주지만, 다음 세션(11-25) 네이버 비교 필드로 역산한 확정 종가는 189,400이다(000660도 1,113,000 대 1,158,000). 확정 일봉 종가는 `public.kr_candles_1d`다.

- 🔴 `close`를 가진 모든 행은 `close_source`(`naver_trend_closePrice`)와 `close_basis`(`provider_unverified`)를 같이 싣는다(`_investor_flow_common.label_provider_close`). `close`가 없으면 두 키는 null이다. 키 집합은 행마다 같다.
- `close` 값 자체와 `change`·`change_pct`는 바꾸지 않았다(하위 호환). 이 두 파생값도 같은 공급자 종가에서 나오므로 같은 basis를 따른다.
- 확정 KRX 종가로 바꾸는 선택은 하지 않았다. 이 도구는 네이버만 읽고 DB 의존을 더하지 않는다. 확정 종가가 필요하면 `kr_candles_1d`를 같은 거래일로 읽는다.
- 🔴 `investor_flow_snapshots.close`(18:10 KST job, `app/services/investor_flow_snapshots/builder.py:247-264`)는 같은 공급자 값이 레이블 없이 저장된다. 이 테이블을 읽는 리더는 같은 레이블을 붙이거나 확정 종가를 써야 하며, 현재 MCP 수급 도구는 이 열을 노출하지 않는다.
- 테스트: `tests/mcp_server/test_investor_flow_close_basis.py`(실제 네이버 trend 페이로드 4행 픽스처 `tests/fixtures/investor_flow/005930_trend_2026-11-24_provider_close.json`).

### KR 밸류에이션 스냅샷 소스 — Naver 모바일 integration API (hk 5754)

`market_valuation_snapshots` 의 `source='naver_finance'` KR 행은 `fetch_valuation`(`app/services/naver_finance/valuation.py`)이 만든다. Naver 가 PC `main.naver`/`sise.naver` 를 같은 Next.js SPA("Npay 증권")로 바꾸면서 레거시 셀렉터(`div.wrap_company`, `em#_per`, `em#_pbr`, `em#_dvr`, `p.no_today`, 52주 표 행)가 전부 0 매치가 되어 PER/PBR 수집이 비었다(스냅샷 결측 ~09-14, 수집 중단 ~11-17). hk 5754 부터는 모바일 JSON 이 지표의 1차 소스다.

- 🔴 `GET https://m.stock.naver.com/api/stock/{code}/integration` 의 `totalInfos` 가 `per`·`pbr`·`eps`·`bps`·`marketValue`·`dividendYieldRatio`·`highPriceOf52Weeks`·`lowPriceOf52Weeks` 를, `/basic` 이 `stockName`·`closePrice`·`fluctuationsRatio` 를 준다. `_parse_total_infos` 가 파싱하고 `_fetch_integration` 이 반환 dict 에 싣는다.
- PC HTML 파싱은 계속 시도하지만(레거시 응답·다른 소비자 호환) `fetch_valuation` 은 `_INTEGRATION_OVERLAY_KEYS` 로 모바일 값을 HTML 결과 위에 오버레이한다. 모바일 값이 `None` 이거나 skip-zero 키(`per`·`pbr`·`high_52w`·`low_52w`)에서 0 이면 HTML 값을 유지한다. 모바일 API 실패는 fail-open — HTML 값만으로 진행하고 결측은 NULL 로 남는다.
- 🔴 결측 표기: KR 행의 `per`/`pbr`/`roe`/`dividend_yield`/`market_cap`/`high_52w`/`low_52w` 가 NULL 이면 `raw_payload['_missing_reasons']` 에 필드별 닫힌 사유가 실린다 — `naver_mobile_totalInfos_missing`(응답에 읽을 값이 없음) 또는 `naver_finance_not_provided`(ROE: Naver 가 제공하지 않음). `high_52w_date` 는 KR 에서 설계상 NULL 이라 사유를 달지 않는다. `roe` 는 모바일 `totalInfos` 에도 없어 계속 `naver_finance_not_provided` 다.
- `market_cap` 은 `marketValue` 문자열("1,049조 4,070억")을 `parse_korean_number` 로 펼친 원화 정수다 — `FOREIGNERS_MIN_MARKET_CAP_KRW` 필터의 `naver_finance` KRW market_cap 계약(#1029)은 그대로다. `dividend_yield` 는 비율로 저장한다(`3.45%`→`0.0345`, `%` 접미사를 파서가 /100 한다).
- 픽스처·테스트: `tests/fixtures/naver_valuation/2026-11-27/`(실제 캡처 `main_005930.html`·`sise_005930.html`·`basic_005930.json`·`integration_005930.json`), `tests/test_naver_finance.py::TestParseTotalInfos`·`TestFetchValuation`, `tests/test_invest_coverage_valuation.py::test_default_valuation_fetcher_kr_missing_reasons`.

### Go↔Python 분봉 전환 비교 (hk 6345)

`scripts/compare_go_py_minutes.py` 는 Go `market-tap` JSONL 과 `public.{kr,us}_candles_1m` 을 `(time_utc, symbol, venue)` 로 맞춰 전환 판정을 낸다. Python 표의 OHLCV·`value` 는 `receipt_ohlcv` 가 있으면 그 첫 수신 값을 projection 하고 없으면 표 값을 쓴다. 판정 함수는 `app/services/research_candles/go_py_compare.py`(순수, DB·네트워크 없음)이며 막는 조건은 **통째로 없는 종목 또는 (종목, venue, 거래일) 세션**뿐이다. 비교할 근거가 없으면(한쪽 0행, 겹치는 봉 0개, 요청 종목이 양쪽에 없음) PASS 가 아니라 `INCONCLUSIVE`(종료 코드 4)다. Python 쪽은 세션 수집기 행(`batch_id` 접두어 `session-minutes-`)만 본다. Go 입력은 정규 venue(KR `KRX`·`NTX`, US `NASD`·`NYSE`·`AMEX`)만 보며, 같은 키의 반복 행은 첫 행만 쓰고 중복 수를 보고에 남긴다. 행 수 허용오차 밖, 표본 OHLCV 불일치, value 차이, 부분 결손은 목록에만 남는다. 양쪽 `retrieved_at` 이 있으면 수신 지연 분포와 Go−Python 시차를 목록에 남기고, 한쪽 일부 또는 전부가 없으면 `partial`/`unavailable` 로 표시한다. CLI 는 `READ ONLY` 트랜잭션과 `statement_timeout 8s` 안에서 SELECT 만 실행하고 주문·원장·브로커 모듈을 import 하지 않는다(정적 테스트 고정). 실패 코드는 hk 6299 어휘로 매핑하는 표(`FAILURE_CODE_MAP`)를 가지며 테스트가 고정한다. 런북 `docs/runbooks/session-minutes.md` §5.

### KR 5분봉 RSI 관측 저장소 (hk 7790, 마이그레이션 hk 7901) — 은퇴 (hk 8713)

`research.kr_rsi_5m`은 저장된 `public.kr_candles_1m` 분봉에서 계산한 종목·venue(`KRX`|`NTX`)·5분 버킷 시작·정책 버전별 RSI(14) 관측의 추가 전용 저장소였다. 기본 키는 `(symbol, venue, bucket_start, policy_version)`이고 `rsi`가 NULL이면 `reason`이 `insufficient_bars`|`undefined_rsi` 중 하나여야 하며 둘은 항상 한쪽만 채워진다(CHECK `(rsi IS NULL) = (reason IS NOT NULL)`). `first_received_at`은 Wilder 입력 접두사의 실행 최대 수신 시각, `late`는 입력 5분 봉이 마감+180초 뒤에 수신됐는지, `stored_at`은 DB `clock_timestamp()` 기본값이다. 마이그레이션 `20261202_hk7901_kr_rsi_5m`(및 `20261211_hk8674_receipt_indexes`의 색인)은 그대로 있고 **표와 그 행은 삭제하지 않았다**(나중의 정리 작업이 다룬다). 트리거 `reject_mutation`·권한·downgrade 거부도 그대로다.

- **은퇴 (hk 8713)**: 이 표에는 이제 **쓰는 코드도 읽는 코드도 없다.** 기록기 `scripts.record_rsi_5m`, 미등록 Dagu 사본 `deploy/dagu/at-rsi-5m/`, 표를 읽던 후보 점수 리더, 변경 감지의 `research.kr_rsi_5m` 소스, 사용량 진단 항목을 삭제했다. `rsi_5m` 요인은 읽을 때 분봉에서 직접 계산한다(아래 「정책 v5」의 `rsi_5m`). 순수 기준 구현 `app/services/research_candles/rsi_5m.py::observe_day`(기록기가 저장했을 값)는 남아 있고 골든 테스트가 읽기 쪽 값과의 일치를 고정한다. 🔴 `app/`·`scripts/`의 코드는 이 표 이름을 쓰지 않는다(`rsi_5m.py` 모듈 설명의 노트 하나만 예외, 정적 테스트가 고정). 스케줄이 이미 설치된 호스트의 `at-rsi-5m` DAG 제거는 운영자 몫이다.

### FnGuide 컨센서스·추정치·투자지표 일별 스냅샷 (hk 6508)

운영자 결정 `decision/2026-11-25/at-public-scraping-fnguide`에 따라 로그인 없이 열리는 FnGuide 공개 CompanyInfo 페이지를 읽는다. 🔴 확인 사실(2026-11-25): `comp.fnguide.com/CompanyInfo/*`는 `wcomp.fnguide.com`으로 302를 보내며, 두 호스트의 `robots.txt`는 `User-agent: *` 전면 `Disallow: /`이다. 이 수집기는 robots 준수를 구현하지 않는다. 운영자가 스크래핑을 승인했고 이 승인은 이 수집기에만 적용된다. 승인 범위를 넓히거나 robots 정책을 바꾸려면 새 결정이 필요하다.

- **소스**: `https://wcomp.fnguide.com/CompanyInfo/{Consensus|Invest|Finance}?cmp_cd=<6자리>`만 허용한다(호스트·스킴·포트는 요청 전에 검사하고 `follow_redirects=False`, 3xx는 기록만 하고 따르지 않는다). `www.fnguide.com`(SPA, 로그인)은 쓰지 않는다. 요청은 동시 2개 이하, 전체 약 1초 간격, 일반 User-Agent `at-research-collector/1.0`. 재시도는 timeout·transport·5xx에만 제한 횟수로 한다. 4xx는 즉시 기록한다.
- **파싱**: 페이지가 내장한 JSON만 읽는다 — `key: {"header":[…],"data":[…]}` 차트 블록(`header`/`data` 는 같은 객체의 인접 멤버여야 한다), 평면 `{"ACC_NM":…}` 컨센서스 행, `{"RPT_TITLE":…}` 리포트. 숫자는 페이지 원문 문자열을 유지하고(`parse_float=str`), 검증된 정확한 10진 문자열만 값으로 쓴다(쉼표 제거). 빈 값·`-`는 `missing`, 해석 불가는 `unparsable`로 NULL과 사유를 남기며 0으로 채우지 않는다. 페이지 제목의 종목 코드가 요청 코드와 다르면 `code_mismatch`, 로그인·없는 페이지는 `login_or_missing`으로 저장하지 않는다.
- **헤더 라벨**: 컨센서스 표의 `source_label`은 페이지가 준 라벨 텍스트 그대로다. 컨센서스 `VAL1`의 라벨은 페이지가 `당기순이익`이라고 준다(값과 맞지 않는 페이지 표기이며 재해석하지 않는다). `VAL2`–`VAL5`는 `1개월전`·`3개월전`·`6개월전`·`1년전`이고 `consensus_estimates.lookback`으로 저장된다. 재무제표 열의 라벨(`2025/12`, `2026/09 (최근분기)`)은 `period_end`·`period_scope`로 풀리며 원문 라벨은 `period_label`에 남는다. 전망(`(E)`)·YoY 파생 열·차트 블록은 사실로 저장하지 않고 건수를 센다.
- **저장 (hk 8730, 이 절의 이전 저장·저장 목록 문단을 대체한다)**: 데이터 종류별 표에 항목 × 기간 값으로 쓴다. 단일 writer `app/services/financial_data/writer.py`(`FinancialDataWriter`)가 `public.financial_statement_values`(재무제표·투자지표 사실: 범주·계정·`period_end`·`period_scope`·`value`), `public.consensus_estimates`(컨센서스 지표 × `current`/`1m_ago`/`3m_ago`/`6m_ago`/`1y_ago`), `public.financial_statement_confirmations`(관측 × 사실: 어느 페이지 관측이 어느 불변 개정을 봤는가), `public.collection_observations`(페이지별 수집 기록: 신선도·상태·사유·행 수, 옛 스냅샷에서 옮긴 것은 `source_snapshot_id`·`source_committed_at`), `public.analyst_reports`를 추가 전용으로 쓴다. 표 이름은 데이터 종류이고 출처는 `source='fnguide'` 열이다. 페이지가 주는 항목은 전부 저장한다(결정 `dr-8730-1` A — 재무제표·컨센서스에 한해 `decision/2026-12-10/at-store-needed-only`를 대체). 공급자 응답 원문은 저장하지 않는다. 같은 (소스·데이터셋·페이지·종목·관측일)의 수집 기록이 이미 있으면 그 날 재실행은 아무것도 쓰지 않는다. 재무제표 사실의 값은 그 관측일에 유효한 개정과 달라졌을 때만 `revision_seq`를 올려 새 개정 행을 추가하고(번호가 겹치면 사실을 버리지 않고 페이지 트랜잭션을 중단한다), 값이 같아도 **정상 페이지는 사실마다 확인 행을 하나** 쓴다 — 읽기는 개정 번호가 아니라 확인으로 값을 고른다. 컨센서스는 관측일마다 한 판이다. 값 없는 셀은 `value`가 NULL이고 `value_reason`(`missing`/`unparsable`)이 남는다 — 기간 열이 있었다는 사실이 최신 기간 판정에 쓰이기 때문이다. 다섯 표는 UPDATE·DELETE·TRUNCATE를 모든 역할에 거부하고 `at_app`은 SELECT·INSERT, `at_factortrail_reader`는 SELECT만 받는다(역할이 있을 때만, 하드룰 18). downgrade는 행이 있으면 거부한다(마이그레이션 `20261211_hk8730_financial_data`). 가져오기 실패(요청 단위 오류)는 저장하지 않고 CLI 보고에만 닫힌 종류와 HTTP 상태로 남긴다. 설계: `docs/design/8730-data-model.md`.
- **이전 테이블 (hk 8730)**: `fnguide_snapshots`·`fnguide_values`·`fnguide_reports`는 더 이상 쓰지 않는다(읽기 전용 이력). 읽는 쪽 네 곳(`kr_screener/inputs.py`, `candidate_scoring/non_price.py`, `fnguide_consensus/query.py`, `research_symbol_extras.py`)은 새 표를 읽는다. 이전 이력은 `uv run python -m scripts.backfill_financial_data [--symbols …|--limit N] [--commit]`(기본 dry-run)이 원래 수신·기록 시각과 `backfilled=true`로 새 표에 옮기고, 옛 스냅샷 번호(`source_snapshot_id`)와 커밋 시각(`source_committed_at`)을 관측 행에, 옛 값 행이 스냅샷과 같은 트랜잭션이었는지를 사실별 확인 행(`legacy_cell_proven`)에 남긴다. 이전 표 삭제는 새 표를 읽는 하루가 깨끗하게 지난 뒤의 후속 작업이다.
- 🔴 **배포 게이트 (hk 8730)**: 읽는 쪽 이미지 승격과 새 쓰기는 **검증된 재생 뒤에만** 연다. 순서: ① 마이그레이션 적용(옛 이미지가 옛 표를 계속 읽고 쓴다), 새 표 5개가 비어 있음을 확인 → ② 옛 FnGuide 쓰기 경로 전부 정지·드레인(Dagu `at-fnguide-consensus` 시작 중지, on-demand 종목 맥락 수집, 수동 수집; 진행 중 쓰기 종료 확인) → ③ 승격할 이미지의 일회용 컨테이너에서 `scripts.backfill_financial_data --commit`(빈 대상에서 시작) → ④ 같은 CLI 드라이런이 종료 코드 0(`missing_in_target`·`conflicting_in_target`·`missing_confirmations`·`missing_estimates` 모두 0)이고 대표 컷오프·현재 읽기가 옛 이미지와 같음(`scripts.kr_screener run --all --date D --cutoff C` 드라이런 비교)을 확인; `commit_unproven`·`cells_unproven` 는 세어 기록 → ⑤ 이미지 승격 → ⑥ 수집기 DAG·on-demand 경로 해제. 페이지-날 존재만으로는 검증이 아니다(다른 쪽이 먼저 잡은 같은 페이지-날은 `conflicting`). 검증이 실패하면 승격하지 않고, 옛 이미지·옛 수집기를 다시 열 수 있다(옛 표는 그대로다).
- 🔴 **읽기 규칙 (hk 8730)**: 사실의 값은 자격 있는 **확인**을 먼저 거른 뒤 확인한 관측의 날짜가 가장 늦은 것이 가리키는 개정의 값이다(개정 번호는 순서에 쓰지 않는다). 자격 = 확인한 관측의 `observed_date <= 기준일`, 수신·기록 시각 `< 컷오프`, 커밋 기준 읽기에서는 증명된 커밋 시각 `< 컷오프`(살아 있는 확인: 자기 `xmin` 의 커밋 시각, `track_commit_timestamp = on` 일 때만 호출하고 NULL 이면 보이지 않는다; 백필 확인: `legacy_cell_proven` 이 참일 때의 관측 `source_committed_at`). 수신 시각만 보는 읽기 모델(컨센서스·펀더멘털)도 같은 관측 순서를 쓴다.
- **사유**: 파싱은 됐지만 값이 없으면 `status='no_values'`와 닫힌 사유(`no_embedded_blocks`·`no_consensus_rows`·`all_consensus_values_null`·`no_values_present`·`no_mapped_values`)를 준다. `no_mapped_values`는 페이지에 값은 있으나 사실로 옮길 수 있는 셀(재무제표·투자지표 범주 또는 컨센서스)이 하나도 없는 경우다(hk 8730). 컨센서스 값이 전부 비었지만 다른 차트 값이 있으면 `status='parsed'`이고 `reason='all_consensus_values_null'`이다. 028300이 이 경우이며 목표주가·투자의견 행을 만들지 않는다.
- **읽기 함수**: `app/services/fnguide_consensus/query.py::read_latest_consensus(session, symbol)`은 최신 컨센서스 스냅샷과 목표주가·EPS의 리비전(현재 `VAL1` 대 `VAL2`–`VAL5`, 그리고 직전 저장일 `VAL1`)을 정확한 10진 문자열로 준다. 직전 저장일은 날짜를 함께 보여 수집 공백이 드러난다. 읽기 전용이며 MCP 도구로 등록하지 않는다(후속). 거래·승인·주문 경로는 이 데이터를 읽지 않는다.
- **유니버스·실행**: 기본 대상은 `kr_symbol_universe`의 활성 KOSPI·KOSDAQ 중 `security_type='STOCK'`이다. 수동 CLI `uv run python -m scripts.collect_fnguide_consensus [--symbols …|--limit N] [--pages …] [--dry-run|--commit]`이며 기본은 dry-run이다. `--symbols`를 주면 DB를 열지 않는다. 스케줄은 `deploy/dagu/at-fnguide-consensus/`의 사본이며 저장소가 등록하지 않는다.
- **테스트**: `tests/services/fnguide_consensus/`(저장된 HTML 픽스처 005930·000660·028300·005930 invest, 네트워크 없음), `tests/services/financial_data/`(사실 매핑·writer·옛 화면 함수와의 동등 비교·마이그레이션 모양), DB 왕복은 CI다. 정적 테스트가 패키지의 주문·브로커·MCP·승인 모듈 import가 없음을 고정한다.
- **운영 주의**: 보존 기간 정책은 별도 운영자 결정 대상이다. 다른 데이터 종류(애널리스트 목표가·투자자 수급·공매도·대차·신용·증시자금)의 표 정리는 후속 hk 작업이다(`docs/design/8730-data-model.md`).
- **쓰기 실패 분류**: 일시 오류(OperationalError, 연결 무효화, SQLSTATE 40001/40P01)만 2회까지 재시도한다. 재시도는 writer 가 세 자연키 `ON CONFLICT DO NOTHING` 이라 안전하다. 그 밖의 오류(무결성·CHECK)는 즉시 기록한다. 연속 5회 쓰기 실패면 수집을 멈추고(대기 중인 가져오기 취소) 종료 코드 1 로 끝나며, 그때까지 쓴 행은 남는다. 유니버스는 `cmp_cd` 로 쓸 수 있는 6자리 숫자 코드만 받고, 그 밖의 행은 제외 수를 보고서에 남긴다.

### OpenDART·네이버 재무 데이터 수집 (hk 8780)

- 활성 KOSPI·KOSDAQ의 숫자 6자리 `STOCK`을 대상으로
  `uv run python -m scripts.collect_financial_data [--source all|opendart|naver] [--symbols …] [--limit N] [--dart-budget N] [--commit]`을 실행한다.
  기본은 DB 쓰기 없는 dry-run이다. Dagu 사본은 `deploy/dagu/at-financial-data/at-financial-data.yaml`에 있다.
- OpenDART `fnlttSinglAcntAll.json`에 `corpCode` 레지스트리의 유일한 종목 매핑, 사업연도, 보고서 종류를 전달한다.
  연결(`CFS`)의 무자료 코드 `013`에서만 별도(`OFS`)를 요청한다. 호출 간 최소 250ms,
  실행당 최대 19,000회(레지스트리 몫 포함)이며 제한 응답 시 해당 소스 수집을 중단한다.
  기본 유니버스의 시작 위치는 실행일과 시각에 따라 순환해 제한으로 밀린 종목을 다음 실행에서 확인한다.
  직전 연도 사업보고서와 현재 연도의 끝난 분기 보고서를 다시 확인한다.
  전체 재무제표 응답에는 기간 말일이 없으므로 `company.json`이 12월 결산을 확인한 회사만
  현재 구현에서 발행하고 다른 결산월은 집계한다.
  [OpenDART 단일회사 전체 재무제표](https://opendart.fss.or.kr/guide/detail.do?apiGrpCd=DS003&apiId=2019020)
- `source='opendart'`의 계정 값은 원통화 단위로 저장한다.
  `qualifier`에 연결/별도, 표 종류, 계정 ID 원문, 직접기·비교기 구분, 계정 상세를 남긴다.
  관측의 `source_url`에는 접수번호(`rcept_no`)가 포함된 DART 공시 링크를 남긴다.
  자본변동표는 `balance`에 표 종류 `SCE`로 구분하며 분기 비교열은 저장하지 않는다.
  분기 손익은 1분기의 3개월 값과 반기·3분기의 누적 열을 쓰고
  전년 동기 또한 같은 방식으로 저장한다. 분기 재무상태표의 전기말 열은 직전 연말,
  현금흐름의 전기 열은 전년 동기다. 수집 시각과 KST 관측일로 hk 8730의 관측·확인·개정 계약을 적용한다.
  OpenDART는 통화만 달라져도 새 개정으로 기록한다. 같은 계정의 금액이 있는 행과 전액 결측 행이 함께 오면 금액이 있는 행을 저장한다. 전액 결측 행만 있으면 기간과 결측 사유를 저장한다.
- `source='naver'`는 모바일 종목 integration의 `consensusInfo.priceTargetMean`(평균 목표주가, 원),
  `recommMean`(평균 투자의견 점수), `totalInfos.cnsEps`(추정 주당순이익, 원)를 `current`로 저장한다.
  목표가와 의견의 제공자 기준일 `createDate`는 `source_label`에 보존한다.
  EPS 응답은 회계 기간이나 제공자 기준일을 표시하지 않는다. 세 값의 PIT는 모두 실제 수신·기록 시각을 따른다.
  [네이버 모바일 integration 응답](https://m.stock.naver.com/api/stock/005930/integration)
- hk 10448 — 같은 접수번호는 다시 저장하지 않는다(A): `source='opendart'`이고 `backfilled=False`인 페이지는 같은 종목·데이터셋·페이지의 가장 최근 관측(관측일이 페이지 관측일 이하인 행 중 관측일·`id` 내림차순 첫 행)과 `source_url`(접수번호)·`status`·`row_count`가 모두 같으면 관측·개정·확인 행을 하나도 쓰지 않고 `inserted=False`, `unchanged=True`를 돌려준다. 그 밖의 경우는 기존과 같다. 정정 공시(새 접수번호)는 쓰고, 이전 접수번호로 되돌아가는 경우(A→B→A)도 가장 최근 관측만 비교하므로 쓴다. `row_count`를 비교에 넣어 같은 공시에서 더 많은 계정을 읽는 파서 변경은 저장된다. `fnguide`·`naver` 페이지와 `backfilled=True` 페이지는 이 조회를 하지 않으며, 변하지 않은 값도 기존처럼 값마다 확인 행을 쓴다.
- hk 10448 — 회사 고유 계정 충돌은 그 키만 뺀다(C): 같은 사실 키에 서로 다른 금액이 두 번 들어오면, 그 행의 계정 코드가 `-표준계정코드 미사용-`일 때만 그 키를 페이지에서 뺀다. 행 순서와 중복 횟수와 무관하게 그 키의 값을 모두 버리며, 전액 결측 행이 다시 넣지 않는다. 페이지는 나머지 사실을 저장하고 뺀 키 수를 `conflicting_facts`로 센다. 다른 계정 코드의 충돌은 여전히 `dart_conflicting_account`로 공시 전체를 거부한다. 동일한 중복은 하나로 합치고, 금액이 있는 행이 전액 결측 행보다 우선하는 규칙은 그대로다.
- hk 10448 — 종료 코드와 요약(D): `scripts/collect_financial_data.py`의 `exit_code_for(counts)`가 결과를 정한다. 종목 수가 0이거나, `dart_stop_*`(`dart_stop_budget` 포함), 어느 소스든 `http_429`(`error_http_429`·`error_naver_http_429`), `error_dart_registry`가 있으면 항상 1이다. 그 밖의 `error_*`는 종목별 오류로 합산하며, 합계가 `max(5, 종목 수 // 100)`(정수 나눗셈)를 넘을 때만 1, 그 밖에는 0이다. 요약에는 모든 `error_*` 카운터와 함께, 0이 아닐 때 `opendart_unchanged`(A로 건너뛴 페이지 수)와 `opendart_conflicting_facts`(C로 뺀 키 수)를 출력한다.

### KR 관리·시장경고·정리매매·거래정지 플래그 (hk 6503)

국내 종목의 관리종목·시장경고·정리매매·거래정지 상태를 `public.kr_symbol_trading_flags`(PK `(symbol, category)`, 마이그레이션 `20261125_hk6503_kr_trading_flags`, 추가형)에 둔다. 🔴 **행이 없으면 unknown 이며 `none` 이 아니다.** `none` 은 소스가 명시한 값(KIS `N`, 네이버 `tradeStopYn=N`, 시장경고 `00`)에서만 온다.

- **소스와 오프라인 계약**: KIS 종목정보(`kospi_code.mst`·`kosdaq_code.mst`)의 tail 고정폭 필드(거래정지·정리매매·관리종목·시장경고)는 공개 스펙 `github.com/koreainvestment/open-trading-api` `stocks_info/kis_{kospi,kosdaq}_code_mst.py` 의 오프셋으로 읽는다(`app/services/kr_trading_flags/kis_master.py`). 스펙은 개행을 포함한 줄에서 `row[-228:]`/`row[-222:]` 로 자르므로, 개행을 뗀 줄(다운로더가 주는 형태)에서는 tail 이 227/221 자이고 폭 합과 같다. 228/222 로 자르면 모든 플래그가 한 칸 앞 열로 읽힌다(PR #2584 리뷰 지적, `test_kis_master.py` 가 전체 폭 표로 고정). 🔴 **[unverified]** 스펙은 필드 이름과 폭만 주고 값 샘플은 주지 않는다. 시장경고 `02`/`03` 과 `Y/N` 의 실제 분포는 라이브 스모크 전에는 확정하지 않는다. 네이버 `manageStatusGb=1` 을 관리로 보는 것도 픽스처 224060 에서만 추정한 것이다(`naver_status.py`).
- **쓰기 가드**(`store.py`, SQL 에 있다): 새 `observed_at` 만 기존 행을 덮는다. `unmapped` 은 매핑된 상태를 절대 덮지 않는다(읽지 못한 코드가 이미 제외된 종목을 다시 열지 못하게 한다). 매핑되지 않는 코드는 `raw_code` 로 보존하고 추측하지 않는다.
- **닫힌 어휘**: 관리 `designated|none|unmapped`, 시장경고 `none|caution|warning|risk|unmapped`(투자주의=caution, 투자경고=warning, 투자위험=risk), 정리매매 `in_progress|none|unmapped`, 거래정지 `halted|none|unmapped`. DB CHECK 가 카테고리별 상태를 강제한다.
- **스크리너 게이트**(`app/services/kr_trading_flags/gate.py`, `app/mcp_server/tooling/screening/trading_flag_filter.py`, `screen_stocks` 진입점의 halt 필터 뒤): 관리·투자경고·투자위험·정리매매·거래정지는 제외되고 `meta.trading_flag_excluded` 에 사유 코드(`management_designated`·`market_alert_warning`·`market_alert_risk`·`delisting_trade_in_progress`·`trading_halt`), 출처, 관측 시각, 소스 사유 코드, 지정일이 남는다. **투자주의는 제외하지 않고** 행의 `trading_flag_labels` 로만 표시한다. 저장소 읽기 실패는 fail-open(모든 행 유지, `meta.trading_flags_check_skipped`). 행 키는 `kr_row_symbol`(`symbol` → `short_code` → 6자 `code`)로 정한다. 레거시 경로의 `code` 는 ISIN 이다. 96시간(`FLAG_MAX_AGE`)보다 오래된 관측은 unknown 으로 보고 제외하지 않는다(`meta.trading_flags_stale`). 기준값과 장중 보조를 함께 돌리지 않으면 해제 상태가 남기 때문이다. 이 게이트는 `screen_stocks`(매수 후보 fanout 포함)에만 있고 DB-only `screen_stocks_snapshot` 에는 아직 없다(후속).
- **halted_suspect**: 판정 로직은 그대로다. 국내 종목에 halt suspicion 이 서고 저장된 `trading_halt=halted` 행이 있을 때만 `halt_suspect.confirmed_halt_flag` 로 근거를 붙인다(`app/services/kr_trading_flags/lookup.py`).
- **쓰기 경로(운영자 수동)**: `scripts/sync_kr_trading_flags.py --source kis-master|naver-intraday [--dry-run]`. 소스 실패·형식 오류는 쓰기 전에 종료 코드 1. 네이버 목록은 상태가 있는 종목만 준다. 목록에 없는 종목은 "해제"의 증거가 아니므로 아무것도 쓰지 않는다. 스케줄 등록은 없다. DAG 사본은 `deploy/dagu/at-kr-trading-flags/`(등록 안 됨): 장중 10분 간격 보조 + 월–금 07:00 일 기준값. 두 DAG 는 함께 등록한다. kis-master 쓰기는 한 카테고리의 대부분(20행 이상, 50% 초과)이 `unmapped` 이면 거부한다.
- **범위 밖**: 주문 경로, Upbit, US, KRX 거래정지 마스터(`halted_suspect` 의 `krx_halt_master: unavailable` 는 그대로다), 스냅샷 전용 스크리너(`screen_stocks_snapshot`), KOSDAQ 의 `투자주의환기종목여부`(별도 필드).

- **Toss 스냅샷 차이 보고 (hk 7348)**: `scripts/diagnose_kr_trading_flags_toss.py --snapshot F --candidates F`는 저장된 6503 `trading_halt`·`delisting_trade` 상태와 Toss 비공식 스냅샷(정지 = `tradingSuspended` 또는 `krxTradingSuspended`, 정리매매 = `clearance`)을 종목별로 대조하고, #925 목록과 규칙 상한 후보 파일을 비교해 후보가 빠진 이유를 한 가지로 나눈다. 읽기 전용 트랜잭션, SELECT 전용, 8초 제한이며 어떤 표도 쓰지 않는다. 행이 없는 상태는 `unknown`이고 `none`이 아니다. 6503 행이 96시간보다 오래되면 `unknown`이다. Toss 코드는 `A` + 6자리 단축코드이며 그 밖의 행은 건너뛴다. `nxtSupported`는 이 보고가 읽지 않는다. 런북 `docs/runbooks/kr-trading-flags-toss-diff.md`.

### Upbit 원화장 장중 그림자 신호·가상 원장 기록기 (hk 6036)

`app/services/upbit_intraday_shadow/` + 수동 CLI `scripts/upbit_intraday_shadow.py` 는 hk 6035 동결 규칙을 마감된 15분 봉에 적용해 **전향 증거만** 쌓는다. 6035 는 세 계열 모두 `NOT_SUPPORTED` 였으므로 이 행들은 매매 신호·알림·정책 입력이 아니다. 🔴 주문·미리보기·승인·원장 모듈을 import 하지 않고(정적 import 폐쇄 + 새 인터프리터 로드 검사 `tests/services/upbit_intraday_shadow/test_static_boundary.py`), 스케줄러 등록 없음(하드룰 6: `deploy/dagu/at-upbit-intraday-shadow/` 는 미등록 복사본, 등록은 마이그레이션 적용 뒤 설계 세션).

- **데이터**: Upbit 공개 GET 두 경로(`/v1/market/all`, `/v1/candles/minutes/15`)만, 6035 의 허용 목록·파싱·페이서 재사용(키 없음, 요청 간격 0.15초, 429/5xx 재시도). websocket 대신 candles GET 인 이유: 규칙이 이 거래소 집계 봉으로 시험됐고, 상주 프로세스가 필요 없고, 놓친 회차가 있어도 같은 페이지를 다시 읽는다. 봉은 마감 10초 뒤부터만 읽고 형성 중 봉은 요청하지 않는다. 1분봉 저장은 이 기록기 범위가 아니다.
- **규칙**: `research/upbit_intraday/rules.py` 를 import 해 12개 설정 전부를 평가한다(`selected_config` = `frozen_selection.json` 의 3개). 파일 sha256 이 6035 매니페스트 핀과 다르면 실행 전에 거부한다(종료 코드 2). 규칙·평가 파일은 고치지 않는다. 스테이블 제외·보유 집합 분할은 규칙의 것이고 제외 행을 만들지 않는다.
- **후보 행** `research.upbit_shadow_candidates`(키 `rules_version, market, config_id, signal_bar_open_at`): 동결 신호, 또는 가격·거래량 배수 조건은 맞지만 거래대금 20,000,000 KRW 미만인 후보(16봉 쿨다운 밖)가 한 행이다. 쿨다운이 눌러 준 원 조건과 룩백 봉이 75% 미만인 시각(unknown)은 행이 없다. `disposition` ∈ `signal`|`excluded`, `exclusion_reasons` 는 닫힌 어휘 `market_event_warning`·`market_event_caution`·`market_event_unknown`·`market_event_stale`·`liquidity_below_floor`·`cooldown_unverified`(해당하는 것 전부, 이 순서). `cooldown_unverified` = 패널 안에 16봉을 넘는 공백이 없어 동결 쿨다운 결과를 보지 못한 봉으로부터 확정할 수 없는 경우. 신호 봉 OHLC·거래대금, 직전 N 고/저(`ref_level`)·이격, 중앙값·배수, 24시간 거래대금·구간, 수수료(편도 0.05%)·동결 왕복 비용·호가 단위(`app/core/upbit_tick.py`), 경보 상태·타입·관측 시각을 함께 남긴다. `signal_time` = 봉 마감, `first_received_at` = 마감 봉을 처음 받은 시각.
- **경보 상태**: 그 회차의 `market/all` 의 `market_event` 를 `app/services/upbit_market_event.classify_market_event`(hk 6026 어휘)로 분류한다. 이 기록기에서는 `caution` 도 제외 사유다(구매측 리더 규칙은 바뀌지 않는다). 🔴 관측이 신호 시각보다 30분 넘게 늦으면(놓친 회차를 따라잡는 경우) 그 시각의 상태를 모르므로 `market_event_unknown` 이고 과거 상태를 지어내지 않는다.
- **가상 왕복** `research.upbit_shadow_virtual_trades`(키 `candidate_id, horizon_bars` = 4·16·96, `is_virtual` 항상 true, `disposition` 은 복합 FK 로 후보와 결속 — 제외 후보의 행도 있으므로 소비자는 반드시 구분한다): 🔴 진입은 **신호 다음 봉의 시가뿐**이다. 저가·고가가 가격에 닿는 것은 체결이 아니며, 다음 15분에 봉이 없으면 진입 없이 `missing_reason=next_bar_no_trades` 다. 청산은 진입 봉부터 `h` 번째 봉 종가, 그 칸에 체결이 없으면 직전 체결 종가(`exit_basis`). `gross_return`(방향 부호 적용 — C 는 매도 뒤 재매수 이득)·`mae`·`mfe` 는 동결 함수 값, `net_return = gross - 왕복 비용`. 아직 판정할 수 없으면 행이 없고(다음 회차), 영원히 판정할 수 없으면(상장 목록에서 빠지고 404 = `market_unavailable`) 사유만 있고 숫자는 NULL 이다 — 0 으로 채우지 않는다(DB CHECK).
- **쓰기**: 두 표의 유일한 writer 는 `writer.py`, `ON CONFLICT DO NOTHING` 삽입뿐이라 재실행은 첫 수신 시각과 값을 바꾸지 않는다. 어떤 live·mock 체결 표와도 분리돼 있고 그 표를 읽거나 쓰지 않는다. 마이그레이션 `20261125_hk6036_upbit_shadow`(추가형, `at_app` 조건부 GRANT SELECT·INSERT·schema USAGE, downgrade 는 행이 있으면 거부).
- **실행**: 기본은 드라이런(DB 접근 0, 후보·가상 행 출력), `--commit` 만 쓴다. `--catchup-bars`(기본 4, 최대 96), `--markets`. 시장 하나의 실패는 `errors` 에 남기고 계속하며 종료 코드 1. 실계좌·전략·게이트 변경 없음.
- **테스트**: `tests/services/upbit_intraday_shadow/`(2026-11-25 BTC·XRP·SAHARA 녹화 봉 재생, 터치=진입 아님, 동결 해시), `tests/test_hk6036_upbit_shadow_migration_db.py`(DB 부분은 CI), `tests/scripts/test_dagu_upbit_intraday_shadow_dag.py`. 이미지에는 `research/upbit_intraday` 의 규칙·fetch·선택 파일과 `research/crypto_universe/public_http.py` 만 더 싣는다.

### Upbit 15분 squeeze forward shadow recorder (hk 7246)

`app/services/upbit_squeeze_shadow/` 와 `scripts.upbit_squeeze_shadow` 는 `public.crypto_candles_1m`에서 UTC 경계 15분 OHLC를 만들고, 사전등록된 KRW-BTC 질문의 전향 관측만 기록한다. Upbit 는 체결 없는 분의 캔들을 만들지 않으므로 15개 분 캔들이 모두 있을 때만 완전봉이다. 결손은 UNKNOWN 이며 0봉으로 보거나 채우지 않는다. 주문·제안·승인·체결·알림 경로가 없고, `deploy/dagu/at-upbit-squeeze-shadow/`는 미등록 복사본이다.

- **고정 규칙**: BB(20,2)는 종가 SMA20 ± 모집단 표준편차 2배, KC(EMA20, 1.5×Wilder ATR20)는 종가 EMA20 ± ATR 1.5배다. EMA와 ATR은 첫 20개 유효 값의 단순 평균으로 시드하고 TR에는 전봉 종가 갭을 포함한다. 완전봉 100개 연속 warmup 이전, 입력 결손 이후 재워밍 중, 또는 불완전 15분봉은 UNKNOWN 이다. BB 양 밴드가 KC 안에 엄격히 들어가면 ON, 나머지 계산 가능한 상태는 OFF다. 이벤트는 두 인접 상태가 알려진 ON→OFF 한 건이며 방향 신호가 아니다.
- **기록 형태 (hk 7266)**: `research.upbit_squeeze_shadow_bars`의 v2 상태 행은 입력을 읽고 상태를 결정한 뒤 커밋한다. 별도 트랜잭션에서 DB `clock_timestamp()`로 적격 결정 영수증을 기록하며, 라벨은 이 영수증을 기준으로 삼는다. 인접한 영속 상태를 기준으로 ON→OFF를 판정한다. UNKNOWN은 이벤트 연결을 끊고, 완전하지만 warmup이 짧았던 봉은 이후 수치 계산에 포함한다. 다음 15분 마감까지 영수증이 없으면 해당 슬롯은 커버리지 집계에만 들어간다. release와 대조군 모두 결정 영수증 시각 이상인 최초 정분부터 60개 1분 수익률을 사용한다. 기준 가격은 직전 분의 종가다. 구버전 행은 v2 표본에서 제외한다.
- **커버리지**: collector는 실제로 탐색을 마친 시장별 반개구간 `[covered_from, covered_until)`과 완료 시각을 캔들과 같은 트랜잭션으로 append한다. 끝점은 탐색 상한과 마지막 수집 가능 분의 open + 1분 중 이른 값이다. recorder는 커밋된 구간의 합집합에서 필요한 15분 또는 60분과 직전 분을 확인한 뒤 확정한다. 구간 안에서 실제로 빠진 분은 UNKNOWN 또는 `missing_minutes`로 보존한다. `research.upbit_squeeze_shadow_source_checks`의 후속 출처 확인은 별도로 append하며 최초 판정을 수정하지 않는다.
- **사전등록**: `HK-7246-upbit-squeeze` manifest v5(v3·v4를 대체, 결정 `hk:doc/decision/2026-11-29/at-7303-squeeze-v4-registration`)는 결정 시각과 라벨 경계를 등록한다. `--activate`가 독립 영수증을 한 번 기록하며 시작은 max(2026-11-29T00:00:00Z, 활성화 영수증), 끝은 2027-02-01T00:00:00Z exclusive다. 활성화 기한은 2026-12-01T00:00:00Z(포함)이며, 이 시각 이전 활성화는 끝까지 62일 이상이라 8주 조건을 만족한다. v3의 기한 2026-11-29T00:00:00Z는 활성화 영수증 없이 지나갔고, v4는 그 뒤 기한·끝 값만 바꾼다(판정 규칙·대조군·UNKNOWN 규칙·INSUFFICIENT_SAMPLE 규칙은 그대로다). 끝에서 8주 또는 KRW-BTC 적격 release 30개가 부족하면 `INSUFFICIENT_SAMPLE`로 닫고 열람하지 않는다. 사전 질문은 KRW-BTC release의 60분 실현분산이 같은 UTC 요일·UTC 시각·직전 실현분산 quintile의 대조군보다 큰지다. 한쪽 97.5% 구간의 하한이 0보다 크면 지원, 상한이 0보다 작으면 미지원, 그 외는 불확정이다. 창의 UNKNOWN 비율이 5%를 넘으면 판정 보류다. ETH/XRP는 탐색용이다. 기한 뒤의 `--activate`는 `activation_cutoff_missed`를 반환하고 표본 수집을 시작하지 않는다. 기한과 끝의 SQL 값은 마이그레이션 `20261129_hk7303_squeeze_v4`가 `research.activate_upbit_squeeze`·`close_upbit_squeeze`·`admit_upbit_squeeze`와 두 창 CHECK(closure·admissions)에서 바꾼다. 행은 재작성하지 않으며, 다운그레이드는 2027-01-24 이후 행이 있으면 거부한다. 새 전향 등록은 별도 승인 사항이다. k=0이며 창 종료 뒤에는 이미 적격인 행의 라벨 정산만 이어갈 수 있다.
- **쓰기**: 연구 영수증과 관측은 append-only이며 UPDATE·DELETE·TRUNCATE를 거부한다. `at_app`은 활성화·결정 영수증·종료 표를 조회하며, DB 함수로만 이 표에 기록한다. CLI의 기본 dry-run은 읽기 전용이며 모든 모드는 운영 상태만 내보낸다. `--commit`이 관측 및 종료를 기록한다. `--markets` 기본값은 KRW-BTC/ETH/XRP다.
- **Dagu**: 매시 1·16·31·46분(24/7, UTC 정렬 15분 마감 1분 후) 실행 복사본을 둔다. 이 PR은 DAG 등록·설치, 운영 데이터 조회, 마이그레이션 적용을 하지 않는다.
- **테스트**: pure minute fixture의 완전성·warmup·전환·결손 RV·decimal 및 BTC candle→state→release→60분 outcome end-to-end, writer 멱등 SQL, 경계 import, migration shape, registry lint, DAG 복사본 검사를 둔다. DB 왕복은 CI다.

### Upbit 관찰 vs 실행 가능 후보 스냅샷 (hk 7356)

라이브 세션이 Upbit 원화 후보를 "보는 것"과 "지금 실행 가능한 것"으로 나눠 읽는 읽기 표면이다(dots, hk 6667 comment 40336). 🔴 주문·미리보기·취소·승인·원장 경로가 없고 어떤 게이트도 바꾸지 않는다. 패키지는 `app/services/upbit_exec_candidates/`(순수 `ranking`·`book`·`events`·`snapshot`, SELECT 전용 `reader`, 유일한 writer `store`, 공개 호가 GET `public_book`, 조립 `service`)이고 정적 테스트가 브로커·주문·승인·원장·라우터·태스크 모듈 도달이 없음을 import 폐쇄로 고정한다.

- **가격 순위(DB만)**: 저장된 1분봉 `crypto_candles_1m`(Upbit spot KRW 종목)만 읽는다. 기준 시각(anchor)은 읽은 시각 직전에 마감된 1분봉의 시작(UTC)이다. 끝 가격은 anchor 이하 10분 안의 최신 봉 종가, 시작 가격은 `anchor − L` 이하 30분 안의 최신 봉 종가이며 L은 **1h·24h** 두 개다. 상대강도 = 종목 수익률 − KRW-BTC 수익률(%p, 소수 4자리). 24h 거래대금 = `(anchor − 24h, anchor]` 봉의 `quote_volume` 합(KRW, 정확한 decimal)이다. 24h 시작 봉이 없으면 창 전체 수집을 증명할 수 없어 `value_coverage_incomplete`, `quote_volume` NULL 봉이 있으면 `value_null_quote_volume`으로 null이다. BTC 수익률을 모르면 상대강도는 `benchmark_unknown`, 최근 10분 안에 봉이 없으면 `no_recent_bar`, 시작 종가가 0 이하이면 `invalid_close`로 null이다. 최근 봉이 없는 종목도 모집단(`universe_size` = 저장된 Upbit KRW spot 종목 수)에 남는다. 순위는 1이 가장 크고 동률은 같은 순위(1,2,2,4)이며 null은 순위가 없다(0으로 세지 않는다). 🔴 **강도 순위와 거래대금 순위는 둘 다 남기며 주문 우선순위가 아니다.** 후보는 각 순위(1h 강도·24h 강도·24h 거래대금)의 상위 `limit`(1–30, 기본 10) 합집합이고 종목 코드 순으로 나열한다.
- **실행 가능 판정(읽는 시점)**: 후보마다 ① Upbit 공개 `GET https://api.upbit.com/v1/orderbook?markets=…`(호스트·경로 고정, 인증 없음, 리다이렉트 거부, 30종목 단위, 숫자는 문자열로 디코드해 정확한 decimal) — 수신 시각, 거래소 `timestamp`(Upbit 문서상 조회 시각, hk 6371), 최우선 매수·매도, 스프레드(bp, mid 기준), 양쪽 10·25bp 안 호가 금액(KRW). 반환된 모든 단계가 띠 안이면 그 금액은 하한이고 `depth_truncated`로 표시한다. ② `upbit_symbol_universe` 의 market_event 상태(hk 6026, `load_market_event_states`). ③ 저장된 Upbit 공지(hk 6787 `upbit_notice`/`crypto_exchange_notice`, 제목에서 한 종목으로 귀속된 행만). 유의·거래지원 종료 공지는 최근 30일을 읽고, 입출금 공지는 기간과 무관하게 종목별 가장 최근 중단/재개 공지 하나를 더 읽는다(30일보다 오래된 중단이 재개 없이 남아 있으면 여전히 중단이다). 공지 피드는 가장 최근 `first_received_at`이 48시간보다 오래됐거나 행이 없거나 읽지 못하면 unknown이다(수집 실행 기록이 없어 쓰는 대리 지표).
- **닫힌 사유**: 호가 `spread_wide`(> 25bp), `depth_thin`(25bp 띠 양쪽 중 작은 쪽 < 5,000,000 KRW), `stale_book`(거래소 시각 없음 또는 수신 시각과 5초 넘게 차이), `book_unavailable`(조회 실패·응답에 종목 없음·빈 쪽·교차/잠김·판독 불가) / 이벤트 `warning`(market_event 유의, 또는 저장된 관측보다 새 유의 지정 공지), `caution`(주의 타입이 하나라도 켜짐 — 이 스냅샷은 매수 측 리더 규칙보다 엄격하게 실행 불가로 둔다), `unknown_event_state`(market_event 미상·stale·행 없음, 또는 공지 피드 unknown), `deposit_withdrawal_suspended`(마지막 입출금 공지가 중단), `delisting_notice`(거래지원 종료 공지). 사유가 하나라도 있으면 `executable=false`다. 이 기준값은 관찰 라벨이며 주문 게이트가 아니다.
- **분리 표기**: 행마다 `price`(순위·수익률·상대강도·거래대금, 미상 사유), `book`, `events`를 따로 싣고 `book_reasons`와 `event_reasons`를 나눈다. `executable_on_book`은 이벤트 사유를 뺀 판정이고, `event_changed_judgement`는 호가로는 실행 가능하지만 이벤트 때문에 실행 불가가 된 경우다. `event_change_since_previous`는 직전 저장 스냅샷 대비 추가·해제된 이벤트 사유다. 직전 스냅샷이 없으면 `previous: null`, 직전 스냅샷에 그 종목이 후보로 없었으면 `previous: "not_a_candidate"`이고 `added`·`removed`는 null이다(그때 읽지 않은 사유를 새로 생긴 것으로 세지 않는다). 🔴 **입출금 중단은 거래정지가 아니다**: 별도 플래그 `deposit_withdrawal`(`suspended|resumed|none_noticed|unknown`)이며 `trading_halt_inferred_from_deposit_withdrawal`은 항상 false다. 🔴 **토큰 언락 소스는 연결되어 있지 않다**(#7316): `token_unlock = {state: "unknown", reason: "source_absent"}`이고 `none`으로 쓰지 않는다. 판정을 막지는 않는다.
- **저장(추가 전용)**: `public.upbit_exec_candidate_snapshots`(헤더: 관측·anchor 시각, `origin` `mcp|cli`, 규칙 버전 `hk7356-v1`, 기준값 `params`, 개수, 공지 피드 상태, 경고)와 `public.upbit_exec_candidate_rows`(종목별 핵심 열 + 전체 행 `payload`). 마이그레이션 `20261129_hk7356_upbit_exec`(추가형), 트리거가 두 표의 UPDATE·DELETE·TRUNCATE를 모든 역할에 거부하고, `at_app`에는 조건부 SELECT·INSERT(+시퀀스)만, downgrade는 행이 있으면 거부한다. CHECK가 사유를 닫힌 목록으로 묶고 `executable = (사유 0개)`를 강제한다. 유일한 writer는 `store.insert_snapshot`이다.
- **MCP**: `get_upbit_exec_candidates(limit=10)` — DEFAULT 프로필에만, `UPBIT_EXEC_CANDIDATES_ENABLED`(기본 false) 뒤에 등록된다. 레인 광고는 `config/mcp_lane_allowlists/crypto.txt`의 `spec:upbit-exec-candidates`. 호출마다 스냅샷을 저장해 나중 회고가 세션이 본 것을 읽게 한다. 저장이 실패해도 읽은 결과는 돌려주며 `persisted=false`·`persist_error`(예외 클래스)로 드러낸다. route_request 분류는 읽기 전용 자문 묶음이다.
- **CLI**: `uv run python -m scripts.upbit_exec_candidates [--limit N] [--dry-run|--commit]` — 기본 드라이런은 같은 읽기(DB + 공개 호가 GET)를 하고 출력만 하며 아무것도 저장하지 않는다. `--commit`만 저장한다(`origin=cli`). 스케줄러·DAG 등록 없음.
- **알려진 한계**: 후보 모집단은 1분봉 수집기(hk 6701)가 모으는 종목(보유 ∪ BTC/XRP/ETH ∪ 24h 거래대금 상위 N)뿐이다. 여러 종목을 함께 적은 공지는 종목으로 귀속되지 않아 반영되지 않는다. 호가는 Upbit 기본 단계 수만 받으므로 깊이는 하한일 수 있다. 신규·추가·감축 구분, 보유 여부, 지갑 상태 API(인증 필요)는 범위 밖이다.
- **테스트**: `tests/services/upbit_exec_candidates/`(순수 순위·호가·이벤트·조립, 공개 GET 계약, 정적 경계, 마이그레이션 모양, DB 왕복은 CI의 `test_store_db.py`), `tests/mcp_server/test_upbit_exec_candidates_tool.py`, `tests/scripts/test_upbit_exec_candidates_cli.py`.

### Upbit 원화 1분봉 저장소 수집기 (hk 6701)

`app/services/minute_candles/upbit_collector.py`와 수동 CLI `scripts.collect_upbit_minute_candles`는 Upbit 공개 REST 분 캔들(`GET /v1/candles/minutes/1`)을 읽어 `MinuteCandlesRepository.insert_rows`로 `public.crypto_candles_1m`에 삽입한다. 대상은 보유 KRW 마켓 ∪ KRW-BTC/XRP/ETH ∪ 24시간 거래대금 상위 N개이며 N은 `UPBIT_MINUTE_CANDLE_TOP_N`(기본 20, 최대 100)이다. 대상 합집합과 N은 결과에 함께 보고한다.

- **완결성과 페이지**: `candle_date_time_utc + 62초 <= request_time`인 봉만 저장한다(분 마감 60초 + 2초 여유). 매분 `:02` 실행에서 직전 분 봉을 저장하면서 현재 형성 중인 봉은 제외한다. Upbit은 해당 분에 체결이 있을 때만 캔들을 반환하므로 결손 구간을 보간하지 않는다. 수집기 source 행이 없는 마켓의 현재 KST 날짜를 페이지당 최대 200봉, 최대 8페이지로 따라잡으며 한도를 채워 날짜 시작 전까지 닿지 못하면 해당 마켓은 오류로 보고한다. 이후에는 마지막 수집기 source 봉 이후만 조회하며, 마지막 source 봉이 현재 저장 가능한 최신 분 이상이면 그 마켓의 candle 요청을 건너뛴다.
- **삽입과 시각**: 자연키 `(instrument_id, time)` 충돌은 `DO NOTHING`이다. 같은 source의 기존 행도 덮어쓰지 않는다. `time`은 응답의 `candle_date_time_utc`에서 온 거래소 UTC 봉 시작 시각, `source_event_at`은 그 페이지를 처음 받은 로컬 시각, `ingested_at`은 DB 기록 시각이다. 응답의 `timestamp`는 마지막 체결 시각이며 별도 컬럼에 저장하지 않는다. 세 시각을 서로 바꿔 쓰지 않는다. 결과는 마켓별 `rows`(가져온 마감 봉 수)·`new`(DB 신규 삽입 수, 드라이런에서는 null)·`error`를 낸다. 오류 시장은 `rows=null`로 보고되며 정상 시장 처리는 계속한다.
- **공개 API·요청 속도**: 키 없이 조회 전용으로 `/v1/market/all`, `/v1/ticker`, `/v1/candles/minutes/1`만 허용하고 리다이렉트를 따르지 않는다. 요청 시작은 전체 작업에서 0.15초 간격을 유지하고(마켓 수집은 최대 4개 동시 대기), 429/5xx는 지수 대기 후 제한 횟수만 재시도한다. Upbit 공식 문서는 분 캔들 그룹 한도를 IP당 초당 10회, 한 응답 최대 200개로 규정한다([분 캔들 조회](https://docs.upbit.com/kr/reference/list-candles-minutes)).
- **실행·스케줄**: CLI는 기본 드라이런이고 `--dry-run`은 DB 세션을 열지 않는다. `--commit`만 writer를 호출한다. `deploy/dagu/at-upbit-1m/`은 매분 24/7 실행을 기술한 미등록 사본이며 Dagu 등록은 없다. WebSocket 집계와 Binance는 범위 밖이다.
- **retro/v1 참고**: `app/services/retro_v1/daily_bars.py::get_bars`는 저장된 `crypto_candles_1m` 행을 계속 읽는다. 이 수집기는 해당 reader의 쿼리·출력 계약을 변경하지 않는다.
- **마켓별 저장**: fetch 작업은 최대 4개까지 겹치지만, 각 마켓은 fetch가 끝나는 즉시 별도 insert/commit을 한다. 한 마켓의 느린 fetch가 다른 마켓의 이미 닫힌 봉 저장을 막지 않는다.
- **테스트**: `tests/services/minute_candles/test_upbit_collector.py`(문서 응답형 fixture, `:02` 완결 시각, 형성 중 봉 제외, target union/cap, 삽입 전용 SQL, 오류 격리), `tests/scripts/test_dagu_upbit_1m_dag.py`; DB round-trip은 CI에서 검증한다.

### Upbit 코인별 입출금 지갑 상태 읽기 (hk 6372)

`app/services/upbit_wallet_status.py`는 Upbit 공식 읽기 전용 `GET /v1/status/wallet`을 JWT 인증(기존 `settings.upbit_access_key`/`upbit_secret_key`, 쿼리 파라미터 없음 → `query_hash` 없음)으로 조회한다. 응답은 **(currency, network) 행**이다 — USDT 같은 멀티체인 자산은 `net_type`/`network_name`별 행이 여러 개다. 필드: `currency`, `wallet_state`, `block_state`, `block_height`, `block_updated_at`, `block_elapsed_minutes`, `net_type`, `network_name`. `wallet_state` 닫힌 어휘는 `working`·`withdraw_only`·`deposit_only`·`paused`·`unsupported`(입출금 미지원 — paused 와 같이 어느 방향도 불가)이고, 누락·미인식 값은 `unknown`이다 — **`working` 으로 채우지 않는다**. 근거 페이지: [입출금 현황](https://docs.upbit.com/kr/v1.5.9/reference/입출금-현황)(영문 우선순위는 한국어 판) 및 [global-docs wallet-status](https://global-docs.upbit.com/v1.2.2/reference/wallet-status). 🔴 Upbit 공지: 이 데이터는 실제 서비스 상태보다 수 분 지연될 수 있는 **참고용**이며 실제 입출금 전 공지·현황 페이지 확인이 필요하다.

- **파서**: `parse_wallet_status`는 최상위가 list가 아니면 `WalletStatusError`. `currency` 없는 행·객체가 아닌 행은 귀속 불가로 버린다. 코인 단위 rollup(`currency_statuses`)은 방향별로 **한 네트워크라도 가능하면 가능**으로 본다(운영자가 네트워크를 고른다). `unknown` 행이 하나라도 있으면 known 행만으로 입출금 양방향이 모두 증명될 때만 hold 없음이고, 그 외에는 `wallet_status_unknown`이다 — 미파싱 행이 유일한 working 네트워크일 수 있기 때문이다.
- **hold reason 닫힌 어휘**: `deposit_withdraw_paused`·`withdraw_only`·`deposit_only`·`wallet_status_unknown`, hold 없으면 `None`. 응답에 없는 코인도 `wallet_status_unknown`(`status_for_currency`). plan/screen 소비자는 이 함수만 읽고 원시 행을 재해석하지 않는다.
- **held 코인**: 같은 모듈의 `fetch_accounts()`가 `GET /v1/accounts`를 읽어 `held_currencies`(KRW 제외, `balance+locked > 0`, 파싱 불가 잔고는 held 로 간주)로 보유 코인을 돌려준다.
- **수동 CLI**: `scripts/upbit_wallet_status.py`(`uv run python -m scripts.upbit_wallet_status [--top-n N]`)는 보유 코인 ∪ KRW 24시간 거래대금 상위 N(`app.services.minute_candles.upbit_public`의 공개 market/all+ticker, DB 없음)의 코인별 hold reason과 네트워크별 상태를 출력하는 읽기 전용 드라이런이다. 스케줄러·DB 테이블·쓰기 경로 없음.
- **경계**: 모듈은 `app.services.brokers.credential_firewall`의 `assert_broker_credentials_allowed`만 허용하고 그 외 `app.services.brokers.*`(특히 `upbit` 패키지 — `__init__`이 주문 제출을 import)·주문·원장·DB·스케줄러·MCP를 import하지 않는다. JWT 서명은 `client.py::_request_with_auth`의 GET 경로와 동일 규칙을 자체 구현한다(패키지 import가 주문 경로를 끌어오므로 재사용 불가). 정적 import 폐쇄 + 새 인터프리터 로드 검사는 `tests/services/test_upbit_wallet_status.py`.
- **테스트**: `tests/services/test_upbit_wallet_status.py` + fixture `tests/fixtures/upbit_wallet_status_response.json`(문서 응답 예시 그대로 — 6개 state 전부 포함).

## Benzinga Pro 캡처 수신 (hk 6579)

- `POST /trading/api/research/benzinga-pro/ingest`는 `benzinga-pro-capture/v1` JSON을 받는다. `BENZINGA_PRO_INGEST_ENABLED` 기본값은 false이며 환경 변수 값이 정확히 `true`일 때만 열린다. DB 접근 전에 게이트 off는 404, 토큰 또는 헤더 이름 미설정은 403, 토큰 불일치는 401을 반환한다. 전용 토큰 `BENZINGA_PRO_INGEST_TOKEN`은 `BENZINGA_PRO_INGEST_TOKEN_HEADER`(기본 `X-Benzinga-Pro-Ingest-Token`)에서만 받는다.
- Benzinga Pro 브라우저 세션 키는 auto_trader에 전달되지 않는다. 스키마에 키 필드가 없으며 중첩 객체를 포함해 `apikey`, `key` 등 미정의 필드를 422로 거부한다. 응답은 삽입 건수만 담는다.
- `captured_at`은 수집기의 UTC 관측 시각이다. 해당 시각의 첫 캡처를 단일 트랜잭션으로 기록하고 재전송의 삽입 건수는 모두 0이다. 상승·하락 스냅샷은 각각 `us:benzinga_pro:<session>:<side>`에 기록하며 각 방향에 run을 하나 남긴다. 빈 배열은 `empty/no_rows`, 행이 있는 배열은 `ok`다. 쓰기 실패는 캡처 전체를 롤백한다. `no_session_price`는 `order_type=excluded`와 원본 사유로 남긴다.
- 속보는 `market_events`에 `source=benzinga_pro`, `category=breaking_news`로 기록한다. 제공자 ID 단위로 최초 행을 유지하며 `first_received_at`은 캡처 시각이다. 이 캡처의 DB 행이 있으면 마이그레이션 다운그레이드가 중단된다.
- `SESSION_MINUTES_BENZINGA_PRO_MOVERS_ENABLED`(기본 false)는 US 분봉 수집 대상 승격에만 적용된다. 켜면 제외 행을 뺀 Benzinga Pro movers가 기존 점수 규칙에 들어간다.

### Save+ 뉴스 그림자 비교 소스·개인 관심도 스냅샷 (hk 6694)

`scripts/benzinga_news_shadow.py` 는 `--saveticker` 가 있을 때만 Save+ 의 공개 앱 백엔드
`https://api.prod.fivelines.co.kr` 를 읽고 기존 외부 JSONL 에 기록한다. DB 저장·`get_news` 노출·인증
endpoint·`www.saveticker.com`/Cloudflare·SSE·캘린더 ingest 는 범위 밖이다. Save+ 백엔드는 비공식이고
변경될 수 있다. `/api/news` 는 1–10 페이지, 페이지당 1–100건으로 제한하고 `page`, `page_size`,
`total_count` 로 페이지를 계산한다(`window`/`next_window`/`has_older` 는 미사용). 검색은
`/api/search?search=<term>` 이며 `query`/`q`/`keyword` 는 쓰지 않는다. `/api/news/top-stories` 는
page 를 무시하는 고정 목록(기본 15건)을 함께 읽는다. 매 run 에
`/api/news?sort=view_count_desc&page=1&page_size=50` 인기 스냅샷도 읽는다. 유효 sort 는
`created_at_desc`, `created_at_asc`, `view_count_desc` 다. 요청은 timeout, redirect 금지, 고정
User-Agent 와 요청 간 최소 0.5초 간격을 쓴다. 출력 폴더의 bounded seen-ID sidecar 는 article 행
중복만 막는다. 이미 본 ID도 검색된 페이지에서 attention 을 관측하며, item 당 run 별 attention 행은
하나만 기록한다. 관측된 ID 는 sidecar 의 최근성을 갱신하므로 지속 관측 항목은 10,000개 제한에서
밀려나지 않는다. 검색은 심볼마다 별도 `poll_status`(`query_symbol` 기록)를 남기며, 한 심볼의 실패가
다른 심볼의 검색을 막지 않는다. `view_count_desc` 에서 새로 찾은 기사는 그 `poll_status.count` 에 합산된다.

- 목록 응답은 `news_list` 배열이어야 한다. 항목은 유효한 `id`, `title`, timezone 포함 `created_at` 을
  요구한다. `created_at` 원문과 UTC 파싱값을 모두 보존한다. 잘못된 항목은 버리고 `malformed_count` 를
  남기며, 알 수 없는 제공자 필드는 `raw_item` 에 보존한다. 요청 실패는 `poll_status/status=error` 와
  예외 클래스만 기록하고 종료 코드를 실패로 만든다. 다른 뉴스 소스 polling 은 계속한다 — 오류를 0건으로
  숨기지 않는다.
- 미국 ticker 만 매핑한다: `$SYMBOL` 형식의 `tag_names` 와 `tickers[{id,symbol,name,primary}]` 에서
  ticker 를 읽고 `app/core/symbol.py::to_db_symbol` 로 정규화한다. Save+ 는 한국 기사에 ticker 를
  제공하지 않는다. KR 기사는 label-only 이므로 `symbol=null` 로 미매칭하고 summary 에 미매칭 사실을
  표시한다. 폴링 대상과 일치하는 US ticker 마다 기사 행을 하나 쓰고, 미일치 기사도 한 번 기록한다.
- `record_type=attention` 은 수집된 각 provider ID 당 poll 별 하나다: `observed_at`, 조회·댓글 수,
  전체 like/vote stats 와 정수 count, top-story 여부, 라벨, ticker 를 저장한다. 한 기사가 여러 폴링 심볼에
  일치해도 attention 은 중복 쓰지 않는다.
- `created_at` 은 Save+ publish time 이고 `extra.source_created_at` 은 provider event time 이다.
  둘은 각각 `created_utc` 와 `source_created_utc` 로 보존한다. `observed_at` 은 수집기 시계다.
  first-seen 순서는 `observed_at` 으로 정렬하고 event-time 비교는 `source_created_at` 을 쓴다.
- summary 는 Save+ 커버리지와 첫 관측 순서를 별도 `saveticker` 블록에 포함한다. 한국어 번역 제목은
  정규화 제목 기준으로 Save+ 내부에서만 중복을 비교한다. 다른 소스와의 headline overlap 은 제목을
  비교하지 않고 ticker 교집합 + provider event time 차이 10분 이내로 판정한다. 이 값은 순차 요청의
  관측 신호이지 정밀 지연 측정이 아니다.
- `deploy/dagu/at-news-shadow/` 의 Benzinga/Finnhub/KIS 주기는 기존 ET 30분으로 유지한다.
  Save+ 3분 주기는 별도 `deploy/dagu/at-saveticker-shadow/` 미등록 복사본에만 둔다.
  주기 등록·DB 적재는 별도 승인 없이는 하지 않는다.

### KIS KSD 기업 일정 (hk 6583, hk 6662)

국내 KSD 일정은 KIS output1 행을 읽어 market_events에 적재한다. 이 경로는
읽기 전용이며 실계좌 클라이언트만 허용한다. 배당은 KISClient.ksd_dividends
(/uapi/domestic-stock/v1/ksdinfo/dividend, HHKDB669102C0)이고, 추가 11종은
표의 KISClient 메서드다. 메서드 이름, URL, TR ID, 공식 샘플과 이벤트 기준
날짜를 표에 고정한다.

모든 종류는 CTS="", F_DT, T_DT, SHT_CD를 보낸다. 유상증자는 공식 샘플의
GB1(1 기본값)을, 액면교체는 MARKET_GB(0 기본값)를 추가한다. 모의 클라이언트는
네트워크 요청 전에 거부하며 응답의 tr_cont 페이지 연결은 사용하지 않는다.
샘플의 실제 호출과 request parameter shape는 연결한 chk_*.py에도 있다.

| kind | TR ID / URL suffix | event_date 기준 필드 | 종류별 추가 날짜 필드 | 정확한 Decimal 값 필드 | 공식 KIS 샘플 |
|---|---|---|---|---|---|
| paidin_capin | HHKDB669100C0 /paidin-capin | record_date | right_dt, sub_term_ft, sub_term, list_date | tot_issue_stk_qty, issue_stk_qty, fix_rate, disc_rate, fix_price | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_paidin_capin/ksdinfo_paidin_capin.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_paidin_capin/chk_ksdinfo_paidin_capin.py) |
| bonus_issue | HHKDB669101C0 /bonus-issue | record_date | right_dt, odd_pay_dt, list_date | fix_rate, odd_rec_price, tot_issue_stk_qty, issue_stk_qty | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_bonus_issue/ksdinfo_bonus_issue.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_bonus_issue/chk_ksdinfo_bonus_issue.py) |
| purreq | HHKDB669103C0 /purreq | record_date | opp_opi_rcpt_term, buy_req_rcpt_term | buy_req_price | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_purreq/ksdinfo_purreq.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_purreq/chk_ksdinfo_purreq.py) |
| merger_split | HHKDB669104C0 /merger-split | record_date | td_stop_dt, list_dt, odd_amt_pay_dt | merge_rate, tot_issue_stk_qty, issue_stk_qty | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_merger_split/ksdinfo_merger_split.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_merger_split/chk_ksdinfo_merger_split.py) |
| rev_split | HHKDB669105C0 /rev-split | record_date | td_stop_dt, list_dt | inter_bf_face_amt, inter_af_face_amt | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_rev_split/ksdinfo_rev_split.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_rev_split/chk_ksdinfo_rev_split.py) |
| cap_dcrs | HHKDB669106C0 /cap-dcrs | record_date | td_stop_dt, list_dt | reduce_cap_rate | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_cap_dcrs/ksdinfo_cap_dcrs.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_cap_dcrs/chk_ksdinfo_cap_dcrs.py) |
| list_info | HHKDB669107C0 /list-info | list_dt | — | issue_stk_qty, tot_issue_stk_qty, issue_price | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_list_info/ksdinfo_list_info.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_list_info/chk_ksdinfo_list_info.py) |
| pub_offer | HHKDB669108C0 /pub-offer | record_date | subscr_dt, pay_dt, refund_dt, list_dt | fix_subscr_pri, face_value, pub_bf_cap, pub_af_cap, assign_stk_qty | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_pub_offer/ksdinfo_pub_offer.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_pub_offer/chk_ksdinfo_pub_offer.py) |
| forfeit | HHKDB669109C0 /forfeit | record_date | subscr_dt, refund_dt, list_dt | subscr_price, subscr_stk_qty | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_forfeit/ksdinfo_forfeit.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_forfeit/chk_ksdinfo_forfeit.py) |
| mand_deposit | HHKDB669110C0 /mand-deposit | depo_date | — | stk_qty, tot_issue_qty_per_rate | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_mand_deposit/ksdinfo_mand_deposit.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_mand_deposit/chk_ksdinfo_mand_deposit.py) |
| sharehld_meet | HHKDB669111C0 /sharehld-meet | gen_meet_dt | record_date | vote_tot_qty | [함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_sharehld_meet/ksdinfo_sharehld_meet.py), [호출 예](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ksdinfo_sharehld_meet/chk_ksdinfo_sharehld_meet.py) |

배당은 record_date를 이벤트 날짜로, divi_pay_dt/stk_div_pay_dt/odd_pay_dt를
추가 날짜 값으로 보존하고 per_sto_divi_amt를 float 변환 없는 Decimal dps로
저장한다. 11종은 각 표의 날짜 필드를 이벤트 날짜로 쓴다. 타입별 추가 날짜 및
날짜 구간은 market_event_values.value_details에 원 필드와 ISO 날짜 또는 원
구간 문자열로 보존한다. 금액·비율·수량 값은 Python Decimal로 파싱해 actual에
넣으며 float 변환을 하지 않는다. 이벤트는 category=corporate_event(배당은
dividend), market=kr, source=kis_ksd이고 종목은 app/core/symbol.py의
to_db_symbol 규칙을 거친다. first_received_at은 최초 관측 시각이며 모든 DB
쓰기는 MarketEventsRepository 경유다.

fetch_ksd_event_window는 배당 및 11종 공용이다. 100행 이상을 받은 날짜 구간을
반으로 나누어 재조회하고, 하루 구간도 100행이면 행을 보존하며 해당 창을
truncated_windows로 반환한다. 호출자는 각 절단 창을 경고한다.

수동 실행은 python -m scripts.ingest_kis_ksd_dividends --kinds <kind...>
--from-date YYYY-MM-DD --to-date YYYY-MM-DD --dry-run|--commit 이다. --kinds를
생략하면 배당과 11종 전체를 조회한다. 기본 실행은 dry-run이며 DB 세션을 만들지
않고, 쓰기에는 명시적 --commit이 필요하다. deploy/dagu/at-kis-ksd-dividends/
에는 매일 실행하도록 작성한 미등록 DAG 복사본만 있다. 스케줄러 등록은 추가하지
않는다. US 기업 일정과 주문·계좌 API는 범위 밖이다.

**정규화 실패와 미정 일정 (hk 7106)**: 세 가지를 구분해 센다.
- `skipped_unscheduled`: `list_info`의 `list_dt`가 비어 있으면(`""` 또는 없음) 날짜가 아직 배정되지 않은 정상 일정 행이다. 달력 날짜가 없어 어디에도 놓을 수 없으므로 저장하지 않고 `KSDUnscheduledRowError(reason=no_listing_date)`로 건너뛰며 실행 요약에 따로 센다. 공식 샘플은 `list_dt`를 상장/등록일로 정의하지만 빈 값의 뜻은 문서화하지 않는다. 이 해석은 **미검증 가정**이며 실제 빈 행 한 건으로 확인해야 한다.
- `malformed`: 나머지 모든 정규화 실패다. 빈 값을 포함한다. 파싱할 수 없는 값은 형태 마스크만 남긴다(숫자는 `9`, 구분자 `/ - ~ . ` 공백은 유지, 그 밖은 `?`, 24자 제한). 값 자체는 로그에 남기지 않는다. `mand_deposit.depo_date`는 2026-11-28 pi 읽기 전용 관측(mand_deposit 20261101..20261231, 20/20행)에서 항상 `YYYY/MM/DD ~ YYYY/MM/DD`이었다. 이 형태만 파싱한다. 시작일은 `event_date`, 종료일은 `value_details.deposit_end`(ISO)와 `raw_payload_json.deposit_end`에 둔다. 종료일이 시작일보다 이르거나 형태가 다르면 malformed다. 단일 날짜는 기존 규칙대로 받는다. `depo_reason`의 `-` 같은 값은 원문 문자열로 둔다. `list_info.list_dt`의 빈 값 가정은 같은 관측에서 확인되지 않았다(window 내 8자리 100/100행). 그대로 가정으로 둔다.
- 🔴 **종료 코드 규칙**: 실행은 `malformed`가 `MALFORMED_EXIT_THRESHOLD`(5)를 넘을 때만 1로 끝난다. `skipped_unscheduled`는 종료 코드에 들지 않는다. 전송·HTTP 오류는 예외로 올라가 여전히 비정상 종료한다. 절단 구간은 경고와 요약에 남기며 종료 코드를 바꾸지 않는다. 임계값 5는 정책상 작은 값이며 운영자 확인 대상이다.
- 요약 로그 형식: `KSD 저장=N, 정규화 실패(malformed)=M, 미정 생략(skipped_unscheduled)=K, 절단 구간=T`(dry-run은 `dry-run 조회·정규화=N, 저장=0, …`). 테스트 `tests/services/market_events/test_kis_ksd_events.py`가 이 규칙을 고정한다.

배당 선행 근거: [KIS 국내주식 함수 샘플](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/domestic_stock/domestic_stock_functions.py),
[KIS 국내주식 호출 샘플](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/domestic_stock/domestic_stock_examples.py).

### KR 수급·이벤트 신호 조회 (hk 6664)

`TossReadClient`는 `STOCK_TRADING_TREND` 그룹(10 TPS)의 공매도·대차·신용·프로그램매매 endpoint와 `RANKING` 그룹(5 TPS)의 투자자 랭킹 endpoint를 strict DTO로 읽는다. 문자열 decimal은 `Decimal`, `date`는 `date`, `updatedAt`/`rankedAt`은 timezone-aware datetime으로 바꾸며 malformed row는 `TossResponseContractError`다. 신용 endpoint의 null `marginLoan`/`stockLoan`은 null로 유지한다. 프로그램매매는 KRX 거래량만 포함하고 거래대금이나 NXT 거래를 덧붙이지 않는다. `investor_trading_rankings`는 외국인·기관·개인 모두의 net-buy/net-sell 행을 받아 호출자가 요청한 investor/side로 투영한다. 공식 명세·예시: [Toss Open API v1.2.28](https://openapi.tossinvest.com/openapi-docs/latest/openapi.json).

`KISClient.inquire_vi_status`는 국내 VI TR `FHPST01390000`과 요청 종목·당일 KST 날짜를 사용한다. 응답 종목 키 `mksc_shrn_iscd`, 영업일 `bsop_date`, 체결 시각 `cntg_vi_hour`/취소 시각 `vi_cncl_hour`, 가격·괴리 필드(`vi_prc`, `vi_stnd_prc`, `vi_dprt`, `vi_dmc_stnd_prc`, `vi_dmc_dprt`)와 건수 `vi_count`를 보존하며 수치는 float 없이 Decimal로, 날짜는 date로 엄격 정규화한다. `inquire_member`는 TR `FHKST01010600`에서 회원사 코드·이름과 `total_shnu_qty{n}`/`total_seln_qty{n}`를 상위 매수/매도 수량으로 정규화한다. malformed 행과 요청 심볼 불일치는 `KISFlowResponseContractError`다. 두 호출은 기존 KIS 토큰 인증 transport만 이용하며 주문·계좌 표면에 닿지 않는다. 공식 샘플: [국내주식 함수](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/domestic_stock/domestic_stock_functions.py) 및 [국내주식 호출 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/domestic_stock/domestic_stock_examples.py).

MCP `get_kr_flow_signals(symbol, days=20)`는 6자리 국내 종목코드와 `days` 1..100을 받고 `risk`와 `reference`로 나눈다. `risk`는 VI 이벤트와 hk 6503의 `kr_symbol_trading_flags` 저장소 조회를 포함하며, 저장 행 부재는 `state="unknown"`이지 `none`이 아니다. `reference`는 네 Toss 종목 수급 endpoint, Toss 투자자 랭킹, KIS 회원사 창을 소스별 블록으로 반환한다. 각 소스에 독립 `status`·제공자 `as_of`·로컬 `fetched_at`이 있고 제공자 시각이 없을 때는 `as_of=null`이다. `get_kr_investor_rankings`도 선택한 투자자/side 결과를 `reference.toss_investor_rankings`로 반환한다. 소스 실패는 해당 블록의 `error_class`에 한정되며 빈 결과는 `empty`이지 0값 행이 아니다. 저장소 조회 외 수집·저장·정책·주문 경로는 추가하지 않는다.

## KR 일일 계획 v0 발행 (hk 6751)

`DAILY_PLAN_ENABLED`는 기본 false다. 켜면 DEFAULT 프로필의 KR 레인이
`daily_plan_write_version`, `daily_plan_confirm_links`, `daily_plan_get`,
`daily_plan_list`를 쓴다. 발행은 날짜별 트랜잭션 잠금 아래 기준 버전을
확인한 뒤 변경 행과 `PUBLISHED` 버전을 함께 추가한다. 읽기는 해당 버전까지
행 키별 마지막 변경을 접는다. 입력 번들의 값·관측 시각·해시를 고정하며,
필수 입력이 누락되거나 오래됐거나 시점을 증명할 수 없으면 사유와 함께
`watch`로만 발행한다.

관찰 행은 발동·무효화 조건, 가격 상한, 만기와 입력 기준 시각을 저장한다.
만기 뒤 이월 허용 행은 정책 상한 안에서 다음 거래일의 장전 재평가 목록에
오른다. 상한에 닿거나 이월을 허용하지 않으면 `expired`로 닫힌다. 이월의
원천은 이전 발행 행이다. 이 경로는 주문·제안·감시·위임장을 쓰지 않는다.

**사용 불가 표기 (hk 6769).** 번들 값 자리의 `{"unavailable": "<사유>"}` 객체는
발행을 거부하지 않는다. 필수 소스의 `event_at`·`first_observed_at`, 보유 행
`risk_inputs`(전체·`quantity`·`average_cost`·`plan`·`bars`·`price_fresh`·
`prior_decision`), `add`·`trim`·`risk_sell`의 미체결 매도·보호 수량, `add`의
`average_costs`·`last_close`가 그 객체면 해당 행은 `watch`이고 `reason_code`·
`not_executable_reason`은 객체의 사유다(닫힌 어휘 `UNAVAILABLE_REASONS` 밖은
`input_missing`). 필수 소스가 아예 없으면 `input_missing`이 우선한다. 위험 재생은
`skip`·`status=unknown`이며 0이나 계획 있음으로 읽지 않는다. 봉 `volume`은 위험
규칙이 미상으로 읽으므로 내리지 않는다. 예외(hk 6973, 설계 §7.2): 주차 종목
(`is_parking_instrument`) 보유 행은 입력 결측보다 먼저 분류해 위험 재생이 항상
`skip`·`parking_instrument`·`not_applicable`이고, 그 `hold`·`watch` 행은 손실절단
규칙만 읽는 `plan`·`bars`·`price_fresh`·`prior_decision` 결측으로 내리지 않는다.
수량·평단·`risk_inputs` 전체 결측, 필수 소스, `add`·`trim`·`risk_sell` 행의 결측
처리는 위와 같다. 소스 객체 자체의 `unavailable` 표시는
기존 매핑(`price_stale`→`input_stale`, 시각 없음→`observed_time_unproven`, 그 밖
→`input_missing`)을 유지한다. 계획 행의 심볼은 숫자·대문자 영문 6자리 KR
단축코드다(`ck_daily_plan_rows_kr_symbol`). 입력 번들 후보 규칙(`daily-plan-candidates/v1`)도 같은
`[0-9A-Z]{6}` 단축코드를 고른다(hk 6970, 위 후보 규칙 절).

설계 §8.2의 역할 구성은 hk 6751 디자인 레인 결정으로 조정했다.
`at_migration_owner`는 `NOCREATEROLE`이고 앱 로그인은 `at_app`을 상속한다.
기존 `at_app`에 객체별 조건부 `SELECT`·`INSERT`를 부여한다.
`app/services/daily_plan`이 단일 writer이며 모든 역할에서 트리거가
`UPDATE`·`DELETE`·`TRUNCATE`를 거부한다.

쓰기 요청의 기준은 `session_date`와 `expected_prev_seq`이며, 동일 재시도는
`idempotency_key`를 재사용한다. `asof`, `kind`, `strategy_id`,
`strategy_rule_version`, `rows`를 함께 보낸다. 서버가 저장한 번들을 참조할
때는 `input_bundle_id`와 `input_bundle_sha256`을 함께 지정한다. 조건은
`kind`와 `value`로 구성하며 가격과 수량은 십진 문자열이다. 매수 계획은
`would_be_quantity`와 `would_be_notional` 중 하나를 지정한다.
`decision_table_validate`는 주문 결정표의 수치형 호가·구간 문법을 검증하므로
계획 입력에는 KRX 호가 단위 계산만 재사용한다.

채택 행 응답에는 결정적 `adoption_key`와 `forecast_id`가 있다. 세션은
기존 예측을 먼저 조회하고, 새 예측이 필요한 경우에만 별도 `forecast_save`를
호출한다. `daily_plan_confirm_links`는 기존 예측과 기각 판단을 대조하고
연결 사실을 추가한다.

### 미국·크립토 행과 executable 모드 (hk 6981, 6939 §1.1 N1)

마이그레이션 `20261127_hk6981_plan_widen`은 제약만 바꾼다(새 객체·GRANT 없음): heads `market`
`kr|us|crypto`·`mode` `plan_only|executable`, rows `execution_state` `plan_only|executable`, 시장별
심볼 CHECK(KR 6자 영숫자, US DB 점 표기 `^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$`, crypto
`^KRW-[A-Z0-9]{1,20}$`). downgrade 는 넓힌 값이 하나라도 있으면 거부한다.
`daily_plan_write_version` 요청의 선택 필드 `market`(기본 `kr`)이 (시장, 날짜) head 를 고른다. 🔴 그날의 mode 는
요청·CLI 가 아니라 정책 `daily_plan.executable_markets`(기본 비어 있음 → 모두 `plan_only`) 하나가 정한다
(`store.day_mode`). head 를 만드는 두 writer(`write_version`, `store_input_bundle`)가 같은 값을 쓰므로 08:20 번들
작업이 먼저 돌아도 mode 를 정하지 않는다. 요청의 `mode` 는 확인용일 뿐이고 정책과 다르면 head 를 만들기 전에
`plan_mode_conflict`, 기존 head 의 mode 와 정책이 다르면(장중 정책 변경) 역시 `plan_mode_conflict` 다. 시장을
켜려면 정책 파일 운영자 PR 이 필요하다. 행 시장이 요청 시장과 다르면 `market_mismatch`다. 크립토 최소 주문액은
Upbit KRW 5,000원(`UPBIT_KRW_MIN_ORDER_KRW`, 수량×지정가 또는 금액)이고 KR·US 는 금액이 1주 이상이어야 한다. 정규화는 시장별이다: KR 은 기존 대문자화(hk 6769), US 는
`to_db_symbol`(`BRK/B`·`BRK-B`→`BRK.B`), crypto 는 `to_upbit_symbol`(`KRW-BTC` 유지, `BTC`→`KRW-BTC`)이고
US·crypto 는 소문자 입력을 거부한다. venue·세션: `NASD`/`NYSE`/`AMEX` × `us_pre`/`us_regular`/`us_post`,
`UPBIT` × `crypto_24h`, venue 의 시장이 행 시장과 달라도 `invalid_venue_session`. 시계는 US=XNYS·ET
(장전 버전 상한 04:00 ET, `us_pre` 종료=정규장 개장, `us_post` 종료=마감+4시간), crypto=UTC 하루(장전
상한 00:00). 호가 단위는 US 0.01(1 USD 미만 0.0001), crypto `app/core/upbit_tick.py`. 서버 입력 번들은
KR 전용이라 다른 시장의 번들 참조는 `bundle_market_unsupported`다. `ACCOUNT_MODES` 에 `upbit_live` 와
결정이 이름 붙인 모의 계좌가 더해졌다. 🔴 `executable` 행을 읽는 코드는 E1 의도 발급기(hk 6991, `read_issuable_row`) 하나뿐이며, 실행 필드를 바꾸는 발행은 그 행의 (계좌, 심볼, venue) advisory lock 을 잡고 `fill` 버전은 실행 필드를 바꿀 수 없다(브로커·레저 계약 "v3 의도" 절).
주문·E1 경로 import 는 여전히 없고 경계 테스트는 그대로다.

### 순위 입력·예산 배분 비교 (hk 6790)

발행할 때마다 순수 모듈 `app/services/daily_plan/allocation.py`가 비교 블록
(`daily-plan-allocation/v1`)을 만들고, 단일 writer가 같은 트랜잭션에서
`review.daily_plan_versions.metadata`의 `allocation_comparison`에 저장한다.
같은 `idempotency_key` 재시도는 다시 계산하지 않는다. 모듈은 DB·브로커·
네트워크·주문 코드를 import하지 않으며, 주문·제안·감시·위임장을 쓰지 않고
주차 종목도 팔지 않는다.

🔴 **이 블록은 운영자 전용이다.** `daily_plan_write_version`(재시도 포함),
`daily_plan_get`, `daily_plan_list`, `daily_plan_confirm_links` 응답에는 이 키가
없다. 순위 A는 설계 §4.2 대조군 C에서 수급을 뺀 것이어서, 세션이 보면 C에
앵커링한다. MCP 도구·인자를 더하지 말고 SQL로 읽는다.

```sql
SELECT v.seq, v.metadata -> 'allocation_comparison'
  FROM review.daily_plan_versions v
  JOIN review.daily_plan_heads h ON h.id = v.head_id
 WHERE h.session_date = DATE '2026-11-27'
 ORDER BY v.seq;
```

이 비교는 사전등록(`hk-5750-daily-plan-score-vs-control`)의 S·C 판정, manifest
해시, `k`를 바꾸지 않는다.

**대상과 시점.** 후보는 그 발행 직후 유효한 후보 행 전부(앞 버전에서 이어진
행 포함)이고, 입력은 그 발행이 참조한 번들뿐이다. 정보 경계 `cutoff_at`은
번들의 `bundle_closed_at`(번들이 없으면 요청 `asof`)이며 premarket 버전은
08:30 KST 이전이다. 값은 `event_at`과 `first_observed_at`이 둘 다 시간대와 함께
있고 경계 이하이며 `event_at`이 직전 세션 정규장 마감 이후일 때만 `present`다.
그 밖은 `unknown`과 닫힌 사유(`input_missing`·`input_invalid`·
`observed_time_unproven`·`observed_after_cutoff`·`input_stale`·
`direction_unclassified`)이며 0이나 "악재 없음"이 되지 않는다. 후보마다 입력별
상태와 순위에 쓴 입력(`inputs_used`)을 남긴다. 예외(hk 7434): 수집 파티션으로
확인된 빈 목록 입력(`{"items": [], "state": "none_confirmed"}`)은 `unknown`이
아니라 어느 쪽도 아닌 순방향 0으로 센다(중립 점수와 같다). 항목이 있는데
그 상태면 `input_invalid`다.

**번들의 선택 키.** 후보 evidence 행의 `ranking_inputs`에서
`dist_to_support_pct`·`rsi_14`·`daily_turnover`·`pbr`·`foreign_net`은
`{value, event_at, first_observed_at}` 또는 `{unavailable}`이고, `news`·
`disclosures`는 `{items: [{direction, event_at, first_observed_at}]}`
(`direction`은 `positive`·`neutral`·`negative`)이다. 기준가는 같은 행의
`last_close`와 `sources.price`다. 최상위 `accounts`는
`{account_ref, currency, cash, parking}` 목록이며 `cash`는
`{value, event_at, first_observed_at}`, `parking` 항목은 `symbol`·`quantity`·
`price`·`sell_cost_bps`·`event_at`·`first_observed_at`이다. 금액·수량은 십진
문자열이다. 번들은 아래 「일일 계획 입력 번들 조립」의 CLI 가 만든다. 번들을 참조하지
않은 발행의 블록은 `unknown`뿐이다.

**순위.** A는 가격·유동성·장부(`dist_to_support_pct`·`rsi_14`·
`daily_turnover`·`pbr`), B는 A에 `foreign_net`·`news`·`disclosures`를 더한다.
수치 입력은 설계 §4.2 2의 백분위 점수이며 관측이 2개 이상일 때만 점수가 된다
(제안 상태인 지표 최소 관측 수는 적용하지 않는다). 뉴스·공시는 경계 안 항목의
순방향을 `negative` 0·`neutral` 0.5·`positive` 1로 매긴다. 경계 안일 수 있는데
시각이나 방향을 모르는 항목이 하나라도 있으면 그 입력 전체가 `unknown`이고,
경계 뒤 항목과 오래된 항목은 빼고 센다. 합성은 있는 입력 점수의 동일 가중
평균이다. 동점은 같은 순위이며 예산은 `symbol` 오름차순으로 순회한다. 수급의
종가는 쓰지 않는다. 지표마다 한 출처·단위를 지키는 것은 번들 조립기 책임이다.
시장 공통 일일 맥락(hk 6786)은 종목을 가르지 않아 순위 입력이 아니다.

**예산.** A와 B 각각에 W(상위 대기 예약)와 N(다음 순위 허용)을 계좌·통화별로
계산한다. `daily_plan.max_adopt`는 순위·정책 조합마다 계좌 합산 한도다. 자격은
`new`·`add`·`watch`, 처분이 `dropped`가 아님, `not_executable_reason` 없음,
발행 시각에 만료 전, `would_be_account_ref`와 그 계좌 사실 있음, 금액 있음
(`would_be_quantity`×지정가 또는 `max_buy_price`, 다음 `would_be_notional`, 다음
`planned_amount`)이다. 자격이 없으면 어느 정책에서도 배분이 없다. 진입 조건은
증명된 기준가가 `trigger`와 `max_buy_price`를 모두 만족할 때만 `met`이고 사건
trigger는 `unknown`이다. 미충족·미상 상위 후보의 금액과 한도 한 자리를 W는
보유하고(`reserved_waiting`) N은 넘긴다(`skipped_waiting`).

**자금.** 현금을 먼저 쓰고 모자라면 `would_sell_parking`
(`symbol`·`quantity`·`est_cost`·`reason="cash_short"`, 총액·순액 포함)을
가정으로만 기록한다. 대상은 `is_parking_instrument` 종목뿐이고 수량은 정수 주
내림이라 1주 순액보다 작은 부족분은 채우지 않는다(`partially_funded`).
`sell_cost_bps`를 모르는 보유는 쓰지 않으며, 현금을 모르면 배분도 가정 매도도
없다. 가정 매도가 붙은 배분은 `precondition=
buy_must_not_proceed_until_broker_orderable_cash_has_increased`를 싣는다. 이
문자열을 강제하거나 매도를 실행하는 경로는 없다.

### 일일 계획 입력 번들 조립 (hk 6902, 설계 §9 T2 첫 조각)

`app/services/daily_plan/bundle_builder.py`(순수) + `bundle_reader.py`(SELECT 전용) +
수동 CLI `scripts/build_daily_plan_bundle.py --date D [--cutoff HH:MM] [--dry-run|--commit]`.
DB 만 읽고 `store_input_bundle` 로만 저장한다. 브로커 호출, 계획 버전 쓰기, 주문·제안·감시·위임장
경로, 스케줄러 등록은 없다(mandate 패키지에서는 CLI 가 순수 참조 함수 `derive_account_ref` 하나만 쓴다).

**CLI.** 기본은 드라이런이고 `REPEATABLE READ READ ONLY` 트랜잭션(statement timeout 60초) 하나로
읽은 뒤 후보 수·sha256·입력별 present/unknown 계수(저장 비교가 읽는 그대로)를 출력한다.
`--commit` 은 두 번째 트랜잭션에서 저장 writer 를 한 번 부른다. `bundle_closed_at` 은 D 의 `--cutoff`
(기본 08:20, 최대 08:30 KST)다. 그 시각 전 실행은 `cutoff_not_reached`, 오늘이 아닌 날의 `--commit` 은
`commit_date_not_today`(소급 없음), 비거래일은 `skipped`(종료 0), 거부는 종료 2 다. 입력이 그대로인
재실행은 같은 바이트·같은 `bundle_id` 이고, 판정에 영향을 주는 행이 바뀌면 새 번들이다.

**후보 규칙** `daily-plan-candidates/v1`(번들에 본문·`candidate_rule_sha256`·`candidate_set_sha256` 저장).
KR 단축코드만(hk 6970): `validator.KR_SHORT_CODE`와 같은 `[0-9A-Z]{6}`를 `strip`·대문자화한 심볼에 적용한다(`candidate_rule.symbol`에 저장되어 `candidate_rule_sha256`에 들어간다 — 이 값이 바뀌면 규칙 해시가 바뀐다). 숫자 6자리가 아닌 영문 포함 코드(예: 0256C0)는 후보다. 형식이 맞지 않는 값(5·7자, 구분자 포함 등)만 `non_six_digit_symbol` 사유로 제외 수에 센다(사유 이름은 호환을 위해 유지). 주차 종목 제외(제외 수 기록).
- 스크리너: `invest_screener_snapshots` 의 직전 세션 파티션 중 `updated_at`·`created_at` 이 마감 이하인 행.
  거래대금 상위 40, 등락률 상위 20, 연속 상승 3일 이상 상위 20, 지지선 거리 하위 20
  (동점은 거래대금 내림차순 → symbol).
- 후보 로그: `review.screener_pick_log` `admitted`, 직전 세션일 00:00 KST ~ 마감. 최신순, source 당 20,
  합계 60. `candidate_call_ids` 에 call id 를 남긴다.
- 보유: KIS·Toss 의 `account_value_snapshots`(`market='account'`) 계좌별 마감까지의 최신 행, 상한 없음.
비어 있거나 낡은 소스는 `candidate_sources` 에 상태·사유를 남기고, 스크리너를 못 쓰면
`gap_reason="candidate_source_unavailable"` 이다(후보 0건으로 말하지 않는다).

**입력 출처.** 모든 입력은 값과 `event_at`·`first_observed_at`·`source_name`·`revision_id`, 또는
`{"unavailable": <닫힌 사유>}` 다(0·중립값·키 생략 없음, 금액은 정확한 decimal 문자열).

| 입력 | 출처와 값 |
|---|---|
| `last_close`·`sources.price`·`rsi_14` | `public.kr_candles_1d` KRX, 직전 세션까지 최대 250봉, RSI 는 `technical_math` 단일 산식 |
| `dist_to_support_pct` | 같은 마지막 60봉의 quick 분석과 같은 지지선 중 가장 가까운 것까지 `(종가−지지)/종가×100`; 아래 지지선이 없으면 `input_missing` |
| `daily_turnover` | `invest_screener_snapshots` 의 직전 세션 이하 최신 행 |
| `pbr` | `market_valuation_snapshots` `naver_finance`, 양수만 |
| `foreign_net` | `investor_flow_snapshots` `naver_finance` 의 직전 세션까지 확정 5세션 합, 단위 `shares`(close 는 읽지 않는다, hk 6317) |
| `news` | `news_articles` + `symbol_news_relevance`; 마감 전에 판정된 `excluded` 만 뺀다. 분·초 정밀도 발행 시각만 `event_at` |
| `disclosures` | `market_events` `dart`·`naver_disclosure`; 발행 시각·제공자 시각·DART 접수 시계가 없으면 시각 미증명. 항목이 하나도 없고 창(직전 세션~`session_date`의 모든 일자)을 덮는 `dart` 수집 파티션이 전부 `succeeded`이면 `{"items": [], "state": "none_confirmed"}`의 명시된 빈 입력을 낸다; `pending`·`failed`·없는 파티션이 하나라도 있으면 `input_missing`을 유지한다(hk 7434) |
| `accounts` | 계좌 가치 스냅샷의 KRW 현금(읽은 0 은 `{"value":"0",…}`)과 주차 보유 |

- **시각 규칙**: 마감 뒤에 생긴 행은 `observed_after_cutoff`, `updated_at` 이 `created_at` 보다 늦거나
  기사·공시에 `revised_at` 이 있으면 `observed_time_unproven`, 직전 세션 마감보다 오래되면
  `input_stale`, 세션이 끝나기 전에 본 값과 비정상 값·`halted_suspect` 일봉은 `input_invalid` 다.
- 일봉에는 `created_at` 이 없어 `ingested_at`(현재 값의 마지막 쓰기)을 최초 관측의 상한으로 쓴다.
  hk 7095 이후 동일 값 재작성은 `ingested_at` 을 바꾸지 않는다. 예외는 정착 시각(KR 20:00 KST) 전에
  저장된 값을 정착 시각 이후에 시작한 동기화 요청이 같은 값으로 다시 받는 정착 확인 한 번이며
  `ingested_at` 을 올린다. 이 번들은 `first_received_at`·개정 로그를 읽지 않는다.
  마감 뒤 재작성은 `observed_after_cutoff` 이고, 그 시각보다 이른 관측을 주장하지 않는다.
- **방향 없음**: 어떤 원천도 뉴스·공시 방향을 저장하지 않으므로 항목에 `direction` 을 넣지 않는다.
  비교는 `direction_unclassified` 로 읽는다. 키워드 추정을 만들지 마라(하드룰 1).
- **계좌 참조**: 설정된 KIS·Toss 계좌의 스냅샷 시리즈만 `derive_account_ref` 로 묶고
  (`routable_account_modes` 에도 같은 참조), 그 밖은 `accounts_unidentified` 다.
- **주차 매도 비용**: 저장된 원천이 없어 `sell_cost_bps` 는 `{"unavailable":"input_missing"}` 이고
  비교는 주차 자산을 쓰지 않는다.
- 이 조각에 없는 것: `c_rank`·`E_t`·`J_t`, 브로커 보유 스냅샷과 계좌별 보유 행, 읽기 전용 위험
  평가기와 −8% 추가매수 불가 행, 지표 외 §7.1 번들 항목. MCP 도구도 없다.
- 미등록 Dagu 사본: `deploy/dagu/at-daily-plan-bundle/`(평일 08:20 KST).


## DB증권 미니 KOSPI200 선물 시세 수집 (hk 7326)

- `python -m scripts.collect_dbsec_mini_futures --session day|night --symbol CONTRACT`는 기본 dry run이다. `--commit` 시 설정의 `DBSEC_MARKETDATA_ENABLED`가 정확히 `true`여야 하고 DB증권 모의 앱 키를 사용한다. REST 호스트는 운영·모의 공용이며 키의 종류를 검증하는 읽기 전용 응답은 [unverified]다. WS는 모의 포트 17070으로 고정한다. Dagu 사본은 미등록 수동 실행용이다.
- OAuth 발급과 거부 토큰 무효화는 `BROKER_TOKEN_ISSUANCE_MODE=self`에서만 한다. 다른 모드는 DB증권 전용 Redis 키에서 읽고 토큰이 없으면 종료한다. 야간 수신은 DB 쓰기와 독립적으로 진행하며, 수신 마감 후 큐를 비운다. 연결 조기 종료나 큐 초과 시 이미 기록한 행을 보존하고 실패로 보고한다.
- 허용 표면은 OAuth 토큰 발급, 주간 현재가 `FOPRICE` (시장구분 `KF`), 야간 시세 구독 `F40/F41`이다. 종목코드는 해당 세션의 DB증권 미니 계약 코드를 지정한다. 야간 미니 WS 접두어 `EK`는 REST 시장구분에서 가져온 [unverified] 값이며, 야간 모의 스트림의 실제 수신은 [unverified]다. 주문·계좌 TR 및 운영 WS 포트는 허용하지 않는다.
- `research.dbsec_mini_futures_day_quotes`, `research.dbsec_mini_futures_night_events`는 append-only다. PIT 조회에는 UTC `first_received_at`을 사용한다. `FOPRICE`의 공급자 시간은 [unverified]이며 날짜와 시간을 NULL로 저장한다. `F41`에는 호가 시간만 문서화돼 공급자 날짜는 [unverified]로 NULL을 유지한다. `F40`의 공급자 날짜·시간은 원문 달력 성분으로 보존한다. 자정 경계에서 날짜 의미, 시간대, 와이어 날짜·시간 형식은 [unverified]이며 파서는 YYYYMMDD/HHMMSS를 기대한다. 가격과 수량은 공급자 문자열로 보존한다.

## 레벨 플랜 — fillwire 대기 주문 (hk 7464)

운영자 방향(2026-11-30, `decision/2026-11-30/at-all-markets-strategy-stack`): 즉시 주문하지 않고
매수·매도 가격을 먼저 정해 두고 fillwire 가 시장이 그 가격에 닿을 때 주문한다. 이 생산자는 시장마다
상위 N(기본 20) 후보의 매수 구간(지정가·상한가), 수량, 매도 목표, 손절, 무효화, 만기를 계산해
추가 전용으로 저장하고 토큰 게이트 읽기 API 로 노출한다. 🔴 주문·원장·승인 경로가 없고 스케줄러
등록도 없다(DAG 사본만).

- **시장(닫힌 집합)**: `kr`(KRX 정규), `kr_nxt`(NXT 프리·애프터), `us`(미국 정규),
  `us_day`(Toss/KIS 데이마켓), `upbit`(Upbit KRW), `binance`(Binance USDT 현물 — 공개 데모 호스트
  시세만 읽으므로 항상 `mock_only`).
- **가격 근거**: 완결 일봉(`public.kr_candles_1d`·`public.us_candles_1d`·`public.crypto_candles_1d`)
  이고 `binance` 만 공개 `demo-api.binance.com/api/v3/klines` 를 읽는다(서명·자격증명·주문 endpoint
  없음). 봉은 cutoff 에서 닫힘이 증명돼야 한다 — 일봉의 마감은 **시장 현지 세션 종료**다(KR 20:00
  KST, US 그 날짜의 XNYS 정규장 마감, crypto 다음 UTC 자정). KR 결정 입력은 아래 hk 7624
  종가 근거도 적용한다. `binance` 의 cutoff 는 공개 읽기를 **시작한** 시각이고 그 시각까지 닫힌 봉만 쓴다(읽는 동안
  닫힌 봉은 들어오지 않는다). 마지막 봉이 오래되면(주식 7일·크립토 2일 초과) `watch`(`stale_bars`)다.
- **규칙 `level-plan-v1`**(순수 `app/services/level_plans/rules.py`): ATR14 = 최근 14 TR 평균,
  지지 = 종가 아래 최근 스윙 저점(없으면 종가−2×ATR), 저항 = 매수 구간 위 스윙 고점(없으면 최근
  20봉 고점, 그다음 종가+3×ATR). 매수 지정가 = `min(종가−0.5×ATR, 지지+ATR/4)` 내림, 매수 상한 =
  종가 내림(추격 금지). 목표 = `max(저항, 종가+ATR)` 올림이며 지정가 대비 최소 2%(크립토 1.5%)
  이상이어야 한다. 손절 = `min(지지−ATR/2, 지정가−ATR)`, 무효화 = `지지−ATR` 내림이고 손절 폭은
  주식 8%·크립토 15% 를 넘지 않는다. 수량 = 예산/지정가(주식 정수 주, 크립토 8자리 내림)이며 주식은
  1주 이상, 크립토는 Upbit 5,000 KRW·Binance 5 USDT 최소 주문 이상이어야 한다. 호가 단위는 KRX 표
  (`app.mcp_server.tick_size`)·Upbit KRW 표·US 센트·Binance 유효숫자 6자리를 쓴다.
- **비가격 입력(시점 고정)**: `kr`·`kr_nxt` 만 쓴다. `investor_flow_snapshots.foreign_net` 최근 5세션
  합이 음수면 `flow_against` 로 예산 ×0.5, 최근 10일 DART·네이버 공시(`first_received_at` ≤ cutoff)가
  있으면 `disclosure_recent_unclassified` 로 예산 ×0.5(방향은 추론하지 않는다). FnGuide 컨센서스
  목표주가 상승여력 ≥10% 는 `consensus_upside` 표지일 뿐 크기·가격을 바꾸지 않으며, 저장 스냅샷의
  `fetched_at` 이 cutoff 이하일 때만 쓴다. 입력 부재는 `None`(unknown)이며 0이 아니다.
- **워치리스트 경계(hk 7454)와 `mock_only`(실주문 자격)**: `public.operator_watchlist_current` 가 있고
  그 시장(`kr`·`kr_nxt`→`kr`, `us_day`→`us_day`, `upbit`, `binance`)에 행이 있으면 예산·`allowed_side`·
  `max_buy_price`·`min_sell_price` 를 지킨다 — 매도 전용이면 `watch`(`watchlist_side_sell_only`),
  상한이 구간 아래면 `watch`(`watchlist_max_buy_below_zone`), 하한 매도가는 목표를 올린다. KRW 예산은
  KRW 표시 시장에서 그대로 쓰고 USD/USDT 표시 시장에서는 빌드 시점 USD/KRW 로 환산해 입력에
  출처·시각을 남기며(`fx_converted_budget`), 환율을 얻지 못하면 `watch`(`fx_unavailable`)다.
  🔴 **라이브 자격은 운영자가 그 종목을 워치리스트에 올렸을 때만이다**: 행이 없는 종목(그리고
  `operator_watchlist_current` 뷰 자체가 없는 경우의 모든 종목)은 `mock_only=true`다 — fillwire 는
  그 계획으로 실주문을 내지 않는다. `binance` 레벨 플랜에는 라이브 실행 경로가 없으므로 행이 있어도 항상
  `mock_only=true`(`mock_venue`)다. 수동 P7과 armed-line 청산은 이 레벨 플랜과 별개다. 뷰 부재는 `watchlist_state="absent"` 로 보고되지만 계획은 만들어진다.
  **`us`(정규장, hk 8354)**: 워치리스트 행이 있고 **그 계획의 전략**(발급기가 읽는
  `level_plan.<row.rule_version>`)이 전략 레지스트리에서 시장 `us` 에 `live` 일 때만
  `mock_only=false`·`account_type=live` 다. 레지스트리를 읽지 못하면 fail-closed(행이 있어도 mock)다.
  `us_day` 는 **이 레지스트리 조건의 대상이 아니다** — 워치리스트 규칙만 따르므로 워치리스트에 오른
  `us_day` 종목은 이전과 같이 `account_type=live` 로 저장된다(동작 불변). 다만 그 행은 어느 E1 발급
  경로도 받지 않는다(발급기는 정규장 `us` 만 Toss 로 발급한다). 바뀌는 것은 `us` 의 이 표지뿐이고
  매수 구간 규칙·후보 선정은 그대로다. 그 live 표지를 읽는 발급 경로는 브로커·레저 계약의
  「v3 의도 — level plan 발급 경로의 toss_live (hk 8354)」 절이다.
- **유동성 상한 (hk 9124)**: 매수 행의 수량은 예산 수량과 유동성 상한 중 작은 값이다. 상한 = 최근 완결 일봉
  20개의 일 거래대금 **중앙값의 1%** 를 매수 지정가로 나눈 값을 시장 단위로 내린 것(주식 정수 주, 크립토
  Upbit 8자리)이다. 봉의 거래대금은 저장된 `value`(KR·US `value`, 크립토 `quote_volume`, KR 공식 일봉이면
  공식 거래대금)가 있으면 그것이고 없으면 `종가 × 거래량`이다. 근거는 20개 전부 저장값이면
  `stored_value`, 전부 파생이면 `close_x_volume`, 섞이면 `mixed`로 기록한다. 상한은 예산·가격 검사가 모두
  통과한 뒤 마지막에 적용되며 상한이 예산 수량보다 작을 때만 구속한다(`liquidity_capped`).
  🔴 봉이 20개 미만이거나 20개 중 하나라도 값이 없으면(거래대금·거래량 모두 없음, 음수, 비유한) 상한을 만들지
  않고 예산 수량 그대로 두며 `liquidity_unknown` 을 남긴다(모름은 0이 아니다). 저장된 0은 실제 0이라 상한 0
  → 아래 `illiquid`. 상한 뒤 수량이 주식 1주 미만 또는 Upbit 5,000 KRW 미만이면 `watch`·`illiquid`
  (가격·수량 열 없음, 근거 코드에 `liquidity_capped` 포함). 상한·기준·구속 여부는 계획 `inputs.liquidity`
  (`window_bars`·`fraction`·`state`·`reason`·`basis`·`median_traded_value`·`cap_value`·`cap_quantity`·
  `budget_quantity`·`bound`)에 정확한 십진 문자열로 남고 `input_sha256` 에 들어간다. 상한이 정해지지
  않은 행(감축·보류 행, 모의 전용 Binance, 크기 계산 전에 거부된 watch)에는 이 키가 없어 그 행의 입력
  해시는 바뀌지 않는다. 수량은 실행 필드이므로 상한이 수량을 바꾸면 새 `plan_version` 이다(의도한 동작).
  새 닫힌 코드 3개(`liquidity_capped`·`liquidity_unknown`·`illiquid`)는 마이그레이션
  `20261215_hk9124_liquidity_codes`(추가형, 근거 CHECK를 정의로 찾아 교체, 새 코드를 쓴 행이 있으면
  downgrade 거부)가 DB CHECK에 더한다. `rules.Bar.value` 는 새 선택 필드이며 읽기 쿼리가 채운다. 이 상한은
  손실 후 쿨오프·갭/꼬리 사이징·주문 경로·E1·스케줄을 바꾸지 않는다.
- **일일 계획 결선(KR)**: `review.daily_plan_*` 의 해당 세션 `PUBLISHED` 버전들을 접어 **행 키
  (`row_kind`+`account_ref`)별 가장 최근 행**을 유효 집합으로 삼는다(버전은 변경 행만 담고 한 종목에
  candidate·holding 행이 공존할 수 있다). 유효 행 중 하나라도 `new`·`add`·`watch` 가 아니면
  `watch`(`daily_plan_row_not_actionable`)이고, `max_buy_price` 는 유효 행들의 최솟값,
  `min_sell_price` 는 최댓값, `valid_until` 은 가장 이른 값으로 보수적으로 접는다
  (`daily_plan_bounds_applied`). 🔴 레벨 플랜은 daily_plan 버전을 쓰지 않는다 — 버전 체인의 유일
  writer 는 daily-plan writer 이고 레벨 플랜은 발행된 경계 안에 머문다.
- **만기**: 주식은 세션 날짜 기준 5번째 거래 세션 23:59(시장 현지), 크립토는 cutoff+3일. 달력이
  확인하지 못하면 `watch`(`calendar_unknown`)다.
- **저장(추가 전용)**: `public.level_plan_batches`(시장·관측·cutoff·세션 날짜·규칙 버전·params·
  워치리스트 상태·경고·개수)와 `public.level_plans`(시장·종목·`plan_version`(종목별 증가)·state·
  reason·rationale codes·quote 통화·지정가/상한/수량/명목/목표/손절/무효화/만기·예산과 출처·cutoff·
  마지막 봉·`mock_only`·ATR/지지/저항·`input_sha256`·inputs JSON). UPDATE·DELETE·TRUNCATE 는 모든
  역할에 트리거가 거부하고 `at_app` 은 조건부 SELECT·INSERT(+시퀀스)만 받는다(하드룰 18). downgrade 는
  행이 있으면 거부한다.
- **상태**: `active`(가격·수량·목표·손절·무효화·만기 모두 존재)와 `watch`(닫힌 `reason_code`)뿐이며
  `watch` 는 매수 구간이 아니다. rationale codes 는 닫힌 목록이고 DB CHECK·마이그레이션 리터럴·
  `vocabulary.py` 가 같은 값이다(테스트가 대조).
- **가격 배치 실패 격리 (hk 8494)**: 규칙은 손절·무효화 값을 호가 단위에 올리기 전에 원시 `Decimal` 로
  검사한다. `atr` 은 절대 범위(갭 포함 평균)이므로 급락 뒤에는 매수 지정가나 지지선을 넘을 수 있고,
  그러면 `buy_limit - atr`·`support - atr/2`·`support - atr` 이 0 이하가 된다. 그 값은 호가 단위가
  없으므로 `risk_too_wide`(손절·무효화) 또는 `zone_empty`(매수 지정가)로 `watch` 한다(예외 없음).
  생산자는 한 종목의 규칙 계산이 예외를 내도 그 종목만 `watch`·`plan_computation_failed` 로 기록하고
  같은 시장의 나머지 종목은 계속 만든다. 실패 종목은 배치 `warnings` 에
  `plan_computation_failed`, `params.plan_computation_failures` 에 닫힌 사유와 종목 목록을 남기며,
  CLI는 종목 실패가 있으면 종료 코드 1을 반환한다. 실패 종목이 전체 계획의 과반이면 `--commit` 은
  그 시장의 배치를 `not_stored` 로 보고하고 저장하지 않는다. 예외 클래스는 로그에만 남고 행에는
  저장하지 않는다. sell-board(held) 기호에서 `plan_held` 가 예외를 내면 결과는 `v2.derive_reduce_watch`
  를 가진 `side=reduce` watch 행이며 `inputs.held` 에 `decision=watch` 와
  `reason=plan_computation_failed` 를 남긴다.
- **읽기 API**: `GET /trading/api/level-plans?market=kr|kr_nxt|us|us_day|upbit|binance[&state=active|
  watch][&symbol=…]` 은 최신 배치 하나와 그 행들을 준다. `LEVEL_PLANS_ENABLED` 가 정확히 `true` 일
  때만 열리고(아니면 DB 접근 전 404), 토큰 미설정은 403·불일치는 401 이며 세션 쿠키는 대체가 아니다
  (헤더 기본 `X-Level-Plans-Token`). 배치가 없으면 `success=false, error="no_batch"` 다.
- **생산**: 수동 `uv run python -m scripts.build_level_plans [--markets …] [--top-n N] [--symbols …]
  [--from-scoring-run latest|RUN_ID] [--commit]`(기본 드라이런, 종료 0 정상·1 일부 시장 실패·2 거부).
  후보는 워치리스트 종목 먼저, 그다음 스크리너 거래대금 상위(KR 은 활성 보통주, `kr_nxt` 는 NXT 적격),
  Upbit 은 최근 3일 거래대금이다. Binance 는 현재 `binance` 워치리스트와 Binance Spot Demo
  `/api/v3/ticker/24hr`의 quote volume 상위 `--top-n` USDT 현물 pair 합집합이며,
  `/api/v3/exchangeInfo`에서 `status=TRADING`인 pair만 쓴다. `research.crypto_universe.universe`의
  안정 자산·법정화폐 base 제외와 레버리지 토큰 제외를 적용하고 거래대금 내림차순, 동률은 심볼
  오름차순으로 정렬한다. `inputs.<symbol>.candidate_sources`에 `operator_watchlist`,
  `demo_24h_quote_volume`, `configured`, `fallback_fixed_universe` 중 해당 출처를 기록한다. 공개 ticker 또는 exchangeInfo
  읽기가 실패하면 워치리스트와 고정 `BTCUSDT`·`ETHUSDT`·`SOLUSDT`·`XRPUSDT`로 대체하고 배치
  warning `binance_universe_read_failed`를 기록한다. Binance 계획은 항상 `mock_only`다.
- **Binance Spot Demo 보유·격자 (hk 8826·8822)**: Spot Demo 원장 서비스에서 E1 의도·child·계좌·주문과 검증 체결로
  확인한 열린 매수 루트를 읽는다. 수동 hk 8701 루트는 제외한다. 확인된 매수 기초자산 수량에서 정산된 매도만 차감한
  잔량으로 hk 8024 감축·보류 규칙을 적용한다. 같은 배치에서 보유 심볼의 행이 매수 후보보다 우선하고 심볼마다 한 행을 쓴다.
  원장 읽기 실패는 미리보기에서 `binance_demo_positions_read_failed` 경고를 표시하고, Binance 배치 저장을 차단해 이전 배치를 유지한다.
  원래 진입 계획의 E1 청산 상한은 격자에서 내린 뒤 감축 목표가의 상한으로 쓴다. 그 상한이 손절가 이하이거나 운영자의
  최소 매도가를 충족할 수 없으면 `price_missing` 감시 행과 `binance_exit_price_ceiling_conflict` 상세 사유를 기록한다.
  공개 demo `exchangeInfo`의 PRICE_FILTER에서 매수 지정가·상한·손절·무효화는 내림하고, 목표가(운영자 최소 매도가 포함)와
  감축의 보호 하한은 올림한다. 수량은 LOT_SIZE step으로 내림한다. 격자를 확인할 수 없으면 `price_missing` 감시 행과
  `binance_exchange_info_unavailable` 상세 사유를 기록한다.
- **점수 회차에서 후보 받기 (hk 7906)**: `--from-scoring-run`(값 생략 시 `latest`)을 주면 후보를
  저장된 후보 점수 회차(`review.candidate_scoring_runs`)의 보드에서 가져온다. 순서는 ① 워치리스트
  종목(운영자 경계는 그대로 적용), ② 매수 보드의 **순위가 있는** 행을 순위 순으로 `--top-n`(기본 20)개까지,
  ③ 매도 보드의 모든 종목(보유 종목)이다. 회차가 순위를 주지 않은 매수 행(시장 위험·자산군 제외,
  필수 요인 누락, 준비도 미달)은 **후보가 아니다** — 제외된 종목에 매수 구간 계획을 만들지 않는다.
  같은 종목이 두 보드에 있으면 매수 행이 그 종목의
  `scoring_board`/`scoring_rank`/`scoring_score` 가 된다. 시장 매핑은 점수 `kr` → 계획 `kr`(전체)과
  `kr_nxt`(`kr_symbol_universe.nxt_eligible` 부분집합만), `us` → `us`, `upbit` → `upbit` 이고,
  `binance` 점수는 USD-M 선물 인데 계획 `binance` 는 USDT 현물이라 `plan_product_unsupported` 로
  건너뛰며(배치 행 없음), `us_day` 는 대응 점수 회차가 없어 `scoring_market_unmapped` 다.
  `latest` 는 매핑된 점수 시장의 **컷오프가 6시간 이내**인 최신 회차만 쓰고, 없으면 그 시장은
  실패로 끝나고 배치를 저장하지 않는다(hk 9129; 사유 `no_recent_scoring_run`; 명시 RUN_ID 는
  `scoring_run_not_found`/`scoring_run_market_mismatch`/`scoring_run_id_mismatch`). 스크리너 폴백은
  `--from-scoring-run` 없는 빌드에만 남는다. 매수 규칙(`level-plan-v1`)은 바뀌지 않는다. 매도 보드(보유) 종목은
  hk 8024의 보유 종목 전용 규칙을 받는다(hk 8497 예외는 아래 「보유 종목의 감축·보류 행」 참조). 계획 행의 `inputs` 에
  `scoring_run_id`·`scoring_board`·`scoring_rank`·`scoring_score` 가 실리고(회차에서 온 종목만),
  배치 `params.scoring_run_id` 가 그 회차를 가리킨다. 이 키들은 읽기 API 의 `derived_level_plan`
  연결의 정본이다.
- **점수 회차의 매수 제외와 보유 읽기 상태 (hk 8005)**: 회차가 매수 보드에서 순위를 주지 않은 행
  (`rank` 없음: 시장 위험·자산군 제외·필수 요인 누락·준비도 미달)의 종목은 **어느 경로로 들어와도
  매수 계획을 만들지 않는다.** 아래 hk 8497의 Upbit 운영자 선언은 예외다. 워치리스트가 강제로 넣은 종목이 이런 행이고 매도 보드에 없으면 계획
  행은 `watch`, `reason_code="scoring_run_excluded"`, `reason_detail` = 회차가 저장한 이유
  (`exclusion_reason`, 없으면 `score_unavailable_reason`, 둘 다 없으면 `not_ranked`: `market_risk`·
  `stable_list`·`required_factor_missing:<요인>` 등)이고 가격·수량 필드는 비어 있다. 워치리스트에도
  없는 제외 행은 전과 같이 후보가 아니며 행도 없다. 🔴 같은 종목이 매도 보드(보유)에도 있으면
  감축 결정은 매수 제외와 별개이므로 기존대로 매도 보드 행으로 계획이 만들어진다(hk 8497 예외는 아래 참조). 이때 매수 제외는
  계획 행의 `inputs.scoring_buy_exclusion = {scoring_run_id, reason, outcome}` 에만 기록되고
  (`outcome` = 계획이 막힌 `watch`, 보유라 계획이 유지된 `reduce`) 계획 필드는 바뀌지 않는다.
  새 닫힌 코드 `scoring_run_excluded` 는 `RATIONALE_CODES`·`WATCH_REASONS` 에 더해졌고 마이그레이션
  `20261202_hk8005_plan_excluded` 가 rationale CHECK 를 정의로 찾아 그 목록으로 바꾼다(추가형,
  downgrade 는 그 코드를 쓴 행이 있으면 거부). 점수 회차 빌드는 회차의 보유 읽기 상태를 배치
  `params.holdings_state` 에 싣는다 — `read_failed`(어느 계좌든 읽기 실패)·`unavailable`(쓸 수 있는
  스냅샷 없음)·`unconfirmed`(오래됨·일부)·`confirmed_empty`(완전한 읽기에서 포지션 0)·`ok`·
  `not_applicable`·`not_recorded`(상태 블록 없는 옛 회차). 앞 세 가지는 배치 경고
  `holdings_read_failed`·`holdings_unavailable`·`holdings_unconfirmed` 도 남긴다. 읽기 실패나
  미확인은 "보유 없음"이 아니며 `confirmed_empty` 만 사실이다(경고 없음). 스크리너 빌드에는 이
  키들이 없다.
- **경계**: 생산자·저장소·API 는 주문·원장·승인·브로커 주문 모듈을 import 하지 않는다(정적 테스트).
  유일한 브로커 import 는 공개 데모 마켓데이터 리더다. 스케줄러 등록 없음 —
  `deploy/dagu/at-level-plans/` 는 미등록 사본이고, 점수 회차 DAG 사본 세 개
  (`deploy/dagu/at-candidate-scoring/at-candidate-scoring-{kr,us,crypto}.yaml`)가 보유 캡처 →
  점수 → `build_level_plans --commit --from-scoring-run latest` 단계를 그대로 옮겨 적는다.
- **테스트**: `tests/services/level_plans/`(규칙·생산자·점수 후보·정적 가드·마이그레이션 형태),
  `tests/routers/test_level_plans.py`, `tests/scripts/test_build_level_plans_cli.py`,
  `tests/scripts/test_dagu_candidate_scoring_dags.py`; DB 왕복은 CI.

### 레벨 플랜 v2 저장 필드와 읽기 계약 (hk 8002)

배관이다 — `level-plan-v1` 규칙·숫자·후보 선정은 바뀌지 않고, 기존 값이 새 필드로 사상된다(hk 8003이 이 위에 매수/감축 규칙을 얹었다: 아래 "레벨 플랜 v2 규칙" 절). 이 절의 낱말·사상 중 hk 8003 이 바꾼 것은 그 절이 우선한다. 매수/감축 방법(hk 8003),
E1 의도 발급(hk 8004), Fillwire 감시(hk 7465), 회고(hk 7963/7995)가 이 필드로 조인한다. 방향 정본은
`decision/2026-12-02/score-plan-trigger-retro-loop` §2b.

- **마이그레이션** `20261202_hk8002_plan_v2`(추가형, 기존 열 변경 없음): `public.level_plans` 에 nullable 열만 더한다.
  `scoring_run_id`(uuid, 인덱스 `ix_level_plans_scoring_run`) · 묶음 `session`/`venue`/`account_type`/`side`/`rule_version`/`horizon` ·
  트리거 `trigger_kind`+`trigger_params`(jsonb) 와 주문 가격 `price_method`+`price_lower`+`price_upper`(서로 분리 저장) ·
  장기 `judgement`/`thesis_state`/`next_review_date`. 수량·만기·무효화는 기존 `quantity`/`valid_until`/`invalidation_price` 를 쓴다.
  v2 이전에 저장된 행은 모든 v2 열이 NULL 이고 소급 채움은 없다(테이블은 계속 추가 전용: UPDATE·DELETE·TRUNCATE 트리거 불변).
  새 테이블·시퀀스·함수가 없어 새 객체 GRANT 는 없고, 기존 `at_app` SELECT·INSERT 테이블 GRANT 를 조건부로 다시 건다(하드룰 18).
  CHECK 는 `NOT VALID` 추가 후 같은 트랜잭션에서 `VALIDATE`. downgrade 는 v2 값이 든 행이 하나라도 있으면 거부한다.
- **닫힌 어휘**(`app/services/level_plans/vocabulary.py`, 마이그레이션 리터럴과 모델 CHECK 가 같은 텍스트이고 테스트가 대조):
  `session` = `krx_regular|nxt_pre|nxt_after|us_pre|us_regular|us_post|us_day|crypto_24h`(`us_day` 는 토스/KIS 미국 데이마켓 시장 때문에
  더한 값) · `venue` = `KRX|NXT|US|US_DAY|UPBIT|BINANCE`(점수 회차의 venue 와 같고 `US_DAY` 만 더했다) ·
  `account_type` = `live|mock|demo|shadow` · `side` = `buy|reduce` · `horizon` = `short|long` · `judgement` = `hold|reduce|exit`(NULL 가능) ·
  `thesis_state` = `intact|weakened|broken|unreviewed` · `trigger_kind` = `price_at_or_below|price_at_or_above`(hk 8002; hk 8003 이 `ask_at_or_below|bid_target_or_stop` 을 더했다) · `price_method` = `limit_zone`(hk 8002; hk 8003 이 `limit_at_plan|limit_at_bid` 를 더했다).
  (시장, venue, 세션) 조합은 닫혀 있다(`MARKET_VENUE_SESSIONS`). 🔴 이 어휘를 늘리는 것은 새 마이그레이션이다(hk 8003 이 `20261202_hk8003_plan_v2_rule` 로 그렇게 했다).
- **불변식(DB CHECK)**: 그룹 6열은 모두 NULL(v2 이전 행) 이거나 모두 값. `active` v2 행은 트리거·가격 5열이 전부 값이고
  `watch` v2 행은 전부 NULL. `account_type='live'` 는 `mock_only=false` 와 정확히 같다. `price_lower > 0`, `price_upper >= price_lower`.
  `horizon='long'` 은 `thesis_state`·`next_review_date` 필수, `horizon='short'` 는 `judgement`·`thesis_state`·`next_review_date` 가 NULL.
- **사상(순수 `app/services/level_plans/v2.py::derive` — hk 8003 이후에는 v2 이전 행을 읽을 때만 쓴다; 매수 행 저장은 `derive_buy`, 보유 종목은 hk 8024 의 `held.plan_held`)**: `side='buy'`, `horizon='short'`,
  `rule_version=배치 rules_version`; `session`: `kr→krx_regular`, `us→us_regular`, `us_day→us_day`, `upbit/binance→crypto_24h`,
  `kr_nxt→` 컷오프 KST 08:50 이전 `nxt_pre`·그 뒤 `nxt_after`; `venue` 는 시장별 하나; `account_type`: `mock_only=false→live`,
  `binance→demo`, 그 밖 `mock`(`shadow` 는 기록 전용 예약값이라 이 생산자가 만들지 않는다); `active` 면 트리거 `price_at_or_below`
  `{"price": 매수 지정가}` 와 주문 가격 `limit_zone` 하한=`buy_limit_price`·상한=`buy_max_price`, `watch` 면 둘 다 NULL.
  이 사상의 트리거(`price_at_or_below`)는 기준 호가를 말하지 않으므로 **어떤 시세로도 주문을 일으키지 않는다** — hk 8002 시절에 저장된 행을
  Fillwire·E1 이 실행 대상으로 읽으면 안 된다. 감축(`reduce`)·장기 행은 hk 8024 가 보유 종목에 대해 쓴다(아래). 매도 보드 종목이 이 사상을 받던
  hk 8003 의 임시 분기(`derive_for_store`)는 사라졌다: 보유 종목의 v2 필드는 `held.plan_held` 가 정하고 `Plan.v2` 로 실려 `store` 가 그대로 쓴다.
- **`scoring_run_id`**: 배치 `params.scoring_run_id` 를 정규 UUID 로 행마다 저장한다(점수 회차 없이 만든 배치는 NULL, UUID 가 아니면
  어떤 쓰기 전에 `ValueError`). v2 이전 행은 읽을 때 `inputs->>'scoring_run_id'` 로 채운다.
- **읽기 API v2**: `GET /trading/api/level-plans/v2?market=…[&state=…][&symbol=…]` — v1 과 같은 게이트·토큰(접두 `/trading/api/level-plans`)이고
  같은 최신 배치를 낸다. 응답 `schema_version="level-plans/v2"`, 배치 `batch_id`·`scoring_run_id`, 행마다 `plan_id`·`batch_id`·`plan_version`·
  `scoring_run_id`(조인 키)·`session`/`venue`/`account_type`/`side`/`rule_version`/`horizon`·`trigger{kind,params}`·
  `order_price{method,lower_bound,upper_bound,params}`·`scoring_board`/`scoring_rank`/`scoring_score`·`quantity`·`expiry`·`invalidation_price`·`stop_price`·`sell_target_price`·
  `long_horizon{judgement,thesis_state,next_review_date}`(장기일 때만)·`v2_source`(`stored`|`derived`: 저장된 v2 열을 쓰면 `stored`,
  v2 이전 행을 같은 사상으로 만들면 `derived`)와 v1 의 나머지 정보 필드. 수치는 지수·패딩 없는 정확한 십진 문자열(`plain`)이고
  v1 은 DB 가 주는 문자열 그대로라 둘의 자릿수 표기가 다를 수 있다. 🔴 v1 경로·응답은 바이트 동일하다
  (`tests/fixtures/level_plans/v1_read_golden.json` 은 변경 전 origin/main 에서 캡처했고 `test_v2.py::test_the_v1_read_is_unchanged_byte_for_byte` 가 고정).
- **계약 파일**: `contracts/level-plans/v2/openapi.yaml`(스키마) + `examples/active_kr.yaml`(저장 행과 v2 이전 watch 행)·
  `examples/long_horizon_reduce.yaml`·`reduce_short_kr.yaml`·`long_horizon_hold.yaml`(hk 8003 규칙 예시). `tests/contracts/test_level_plans_v2_contract.py` 가 예시·실제 라우트 응답을
  스키마로 검증하고 Pydantic 모델과 파일의 필드 집합이 같음을 고정한다. 소비자 핀(`consumers.lock`)은 이 계약에 아직 없다.
- **테스트**: `tests/services/level_plans/test_v2.py`(사상·읽기 모양·v1 골든), `test_migration_v2_shape.py`(오프라인 렌더, 어휘·CHECK 대조),
- **E1 소비 (hk 8004)**: level plan 버전 행 하나가 `kis_mock`/KRX 의 불변 E1 v3 의도가 된다 — `scoring_run_id`·batch·plan row·plan 버전을 의도에 결속하고, 같은 (market, symbol)에 더 높은 `plan_version` 이 있으면 아무것도 발급하지 않는다. 규칙·거부 코드·결정성·기존 주문 상태 읽기는 브로커·레저 계약의 「v3 의도 — level plan 버전 결속 (hk 8004)」 절이다. 이 읽기 계약의 필드·어휘는 바뀌지 않았다.
- **매수 현금 예약 (hk 8027)**: 같은 시점에 트리거된 매수 계획은 `inputs.scoring_rank`/`scoring_score`(읽기 API 의 `scoring_rank`/`scoring_score`와 같은 값) 순으로 모의 계좌의 주문가능현금에서 차례로 예약된다. 읽기 계약의 필드·어휘는 바뀌지 않았고, 규칙은 브로커·레저 계약의 「v3 의도 — level plan 매수의 현금 예약과 예산 우선순위 (hk 8027)」 절이다.
  `test_store_db.py`(CI DB: 쓰기 왕복·v2 이전 행 파생·CHECK 거부), `tests/contracts/test_level_plans_v2_contract.py`.

### 레벨 플랜 v2 규칙 — 매수 방법 하나, 감축 방법 하나 (hk 8003)

방향 정본은 `decision/2026-12-02/score-plan-trigger-retro-loop` §2c다. 순수 규칙은 `app/services/level_plans/trigger_rules.py`(DB·시계·네트워크·브로커 없음)이고
저장 매핑은 `v2.py`의 `derive_buy`·`derive_reduce`·`derive_long_hold`다. 🔴 hk 8002의 `derive`는 v2 이전 행을 읽을 때 쓰므로 **그대로**다 — 규칙이 없던 때의 행이
새 규칙을 주장하지 않는다. 행 단위 `rule_version`은 `level-plan-v2-rule-1`(새 규칙으로 저장한 행)이고 배치 `rules_version`은 `level-plan-v1` 그대로다(수준 숫자는 안 바뀌었다).
마이그레이션 `20261202_hk8003_plan_v2_rule`(추가형, 운영자 적용): 트리거 종류·가격 방법·근거 코드 어휘 CHECK를 넓히고 `price_params`(nullable jsonb) 열과 CHECK를 더한다.
기존 낱말(`price_at_or_below`·`price_at_or_above`·`limit_zone`)은 hk 8002 행이 쓰므로 남는다. downgrade는 새 낱말·`price_params`를 쓴 행이 있으면 거부한다.

**결정표**

| | 매수 (side buy, short) | 감축 (side reduce, 보유 종목) |
|---|---|---|
| 트리거 | `ask_at_or_below`: 최우선 매도호가 ≤ 매수 지정가(`params.price`) | `bid_target_or_stop`: 목표 다리 = 최우선 매수호가 ≥ `params.target_price` **그리고** 최우선 매수호가 가격에 쌓인 잔량(하위 호가 누적 아님) ≥ `params.min_bid_depth`(= 수량); 손절 다리 = 최우선 매수호가 ≤ `params.stop_price`(잔량 불필요, 먼저 판정) |
| 주문 가격 | `limit_at_plan`: 매수 지정가(`lower_bound`)에 지정가, `upper_bound`(= `buy_max_price`)를 넘지 않는다(추격 금지) | `limit_at_bid`: 최우선 매수호가를 `[lower_bound, upper_bound]`로 자른 지정가. `upper_bound`=목표, `lower_bound`=보호 하한 |
| 보호 하한 | — | `lower_bound = ceil_tick(stop_price × (1 − max_slippage_bps / 10000))`, `max_slippage_bps = 100`(초기값, 행마다 `order_price.params`에 `stop_price`와 함께 저장). 틱 올림은 주문 가격이 호가 단위여야 해서이며 하한은 손절가를 넘지 않는다 |
| 수량 | 계획 수량 | 계획 수량 ≤ 증명된 보유 수량(미상·초과는 `RuleRefused`) |
| 만기·무효화 | 계획의 `expiry`·`invalidation_price` | 같음 |

손절 다리 틈 사례(표의 한 줄): 매수호가가 하한과 손절가 사이면 그 호가에 판다. 하한 아래로 갭이 나면 하한으로 올려 지정가를 두므로 **체결되지 않고 걸려 있을 수 있다** — 규칙은 하한 아래 체결가를 만들지 않는다.
목표 다리에서 매수호가가 목표보다 높으면 목표로 자른다(시장성 지정가). 목표에 닿았으나 잔량이 부족하면 `wait`(부분 청산을 내지 않는다); 잔량을 모르면 거부한다.

**시세 유효성 (고정 규칙)** — 시세는 계획의 `session`·`venue`와 같고 관측 시각이 `params.max_quote_age_seconds`(`5`) 이내일 때만 트리거를 일으킨다. 이 규칙은 모든 행의 `trigger.params`
(`session`, `venue`, `max_quote_age_seconds`, 모두 문자열)에 적혀 있고 소비자는 모듈 기본값이 아니라 그 값을 읽는다. 거부 코드: `quote_other_session`·`quote_other_venue`·`quote_time_unknown`
(시각 없음·시간대 없음)·`quote_from_future`·`quote_stale`·`max_quote_age_unknown`. 5초는 새로 정한 값이 아니라 E1 게이트의 호가 신선도(`autonomous_decisions.BOOK_MAX_AGE`)와 mandate 매도호가 검사(`ASK_MAX_AGE`)가
이미 쓰는 값이고 `test_trigger_rules.py`가 E1 값과 같음을 고정한다. 평가 함수 `evaluate`는 순수 참조 구현이다 — Fillwire가 같은 판정을 하는지 비교하는 기준이다.

**행별 순위 필드** — 읽기 API v2 행은 `scoring_board`·`scoring_rank`·`scoring_score`(점수 회차가 준 값, 계획 `inputs`에 이미 저장됨; 회차 없이 만든 계획은 null)를 싣는다. 동시에 트리거된 계획을 정책·가격·계좌 한도를 통과한 것만 점수로 순위 매기는 데(Fillwire hk 7465)
쓴다. `scoring_score`는 회차가 저장한 정확한 문자열이고 순위 없는 행은 `scoring_rank=null`이다. `order_price.params`는 `limit_at_bid`에만 있다(`stop_price`, `max_slippage_bps`); 다른 방법은 null.

**`plan_version` 규칙** — 버전은 행의 **실행 필드**가 바뀔 때만 오른다: `state`·`side`·`horizon`·`rule_version`·`venue`·`session`·`account_type`·트리거(종류·params)·주문 가격(방법·하한·상한·params)·`quantity`·`expiry`·`invalidation_price`·`stop_price`·`sell_target_price`·장기 판단 열(`app/services/level_plans/versioning.py::EXECUTION_FIELDS`). 설명용 필드(사유·근거·예산·ATR·지지/저항·`data_cutoff`·입력 해시·점수 id)는 배치마다 움직여도 버전을 올리지 않는다. 같은 실행 필드의 새 배치는 **같은 `plan_version` 의 새 행**이라 실행 중인 Fillwire 계획이 매 배치 폐기되지 않는다. 같은 시각의 다른 오프셋은 같은 값이고 v2 이전 행(v2 열 NULL)은 v2 행과 같지 않다. 그래서 `uq_level_plans_version (market, symbol, plan_version)` 은 일반 인덱스가 되고 배치당 종목당 한 행(`uq_level_plans_batch_symbol`)이 유일성을 맡는다. 🔴 `stop_price`·`sell_target_price` 는 요청 목록(side·트리거·주문 가격·수량·만기·무효화·venue/session/account)에 없었지만 매수 계획의 출구 다리가 쓰므로 실행 필드에 넣었다 — 바꾸려면 `EXECUTION_FIELDS` 한 곳이다.

**장기 판단** — 단기 목표 도달은 단기 감축 행의 `target` 다리 기록일 뿐 장기 판단에 들어가지 않는다. `judge_long_horizon(thesis_state, as_of)`만 장기 `judgement`를 정한다:
`intact`·`unreviewed` → `hold`, `weakened` → `reduce`, `broken` → `exit`; `next_review_date`는 14·7·7·1일 뒤. `hold`는 주문이 없으므로 `state=watch`, `reason_code=long_horizon_hold`로 저장한다(`v2_order_fields`).

🔴 **보유 종목의 감축·보류 행은 hk 8024 가 쓴다** — 아래 「보유 종목의 감축·보류 행」. 매도 보드의 Upbit 종목은 아래 hk 8497의 운영자 선언이 있을 때 매수 행을 받을 수 있다.
비교(눌림목 대 돌파)는 첫 루프 뒤다.

테스트: `tests/services/level_plans/test_trigger_rules.py`(트리거·가격 표, 오래됨·다른 세션·다른 거래소 거부, 보호 하한, 장기 hold), `test_v2.py`(저장 사상·읽기 모양·v1 골든·매도 보드 사상), `test_versioning.py`(버전 규칙, 가짜 세션), `test_migration_v2_rule_shape.py`.
마이그레이션은 코드보다 **먼저** 적용해야 한다(새 낱말·열·유일 제약). 로컬에서는 DB 테스트(`test_store_db.py`)를 돌리지 않았고 CI 가 증거다.

### 보유 종목의 감축·보류 행 (hk 8024)

방향: `decision/2026-12-02/sell-target-first` §2, `decision/2026-12-02/score-plan-trigger-retro-loop`. 점수 회차의 **매도 보드**(보유 종목,
주차 종목 제외)에 오른 종목은 매수 후보가 아니라 보유 포지션이다. 생산자(`producer._assemble`)는 이 종목을 `build_plan`(매수 구간) 대신 순수 규칙
`app/services/level_plans/held.py::plan_held` 에 넘기고, 종목마다 배치당 정확히 한 행을 얻는다 — 감축 행과 보류 행을 **함께** 내지 않는다.
같은 종목이 매수 보드에도 순위가 있으면 매수 행이 이긴다(기존 규칙, `scoring.select`). 🔴 매도 보드 행은 순위가 없는 경우가 보통이라 순위로 걸러지지 않는다.

**Upbit 운영자 선언 추가매수 (hk 8497)** — 보유 수량이 양수로 확인된 Upbit 종목의 현재 운영자 워치리스트가
`allowed_side='buy'`이면 기존 `level-plan-v1` 매수 규칙에 넘긴다. 점수 회차 빌드는 회차가 입증한 보유 스냅샷을 사용하고,
스크리너 빌드는 컷오프 기준 최신의 완전하고 유효한 보유 스냅샷을 사용한다. 워치리스트 예산이 한 회차 예산이며,
가격·수량·실전 적격성은 기존 매수 규칙을 따른다. 규칙이 `watch`를 반환하면 그대로 저장한다.
점수 회차의 매수 제외는 이 선언에 한해 매수를 막지 않으며 `inputs.accumulation = {declared_by: "operator_watchlist", scoring_buy_exclusion: <사유 또는 null>}`에
남긴다. 기존 `inputs.scoring_buy_exclusion`의 `outcome`은 이 경우 활성 행이면 `buy`, 감시 행이면 `watch`다.
`operator_accumulation` 근거 코드는 `20261205_hk8497_accumulation`이 rationale CHECK에 추가하며, 마이그레이션을 코드보다 먼저 적용한다.
`both`·`sell`·미등록 종목과 다른 시장에는 각각 기존 규칙이 적용된다.

**세 가지 행**

| 행 | 저장 | 언제 |
|---|---|---|
| 감축 행 | `state=active`, `side=reduce`, `horizon=short`, hk 8003 감축 방법(`bid_target_or_stop` + `limit_at_bid`) | 가격 근거가 강하고 비용 후 목표 수익률이 최소 이상, 장기 보유 선언이 없거나 논지가 약화·붕괴 |
| 보류 행 | `state=watch`, `reason_code=long_horizon_hold`, `side=reduce`, `horizon=long`, `judgement=hold`, `thesis_state`, `next_review_date` | 가격 근거가 약하거나(`held_weak_price_basis`) 비용 후 수익률이 최소 미만(`held_net_return_below_minimum`)이거나, 장기 보유로 선언된 종목의 논지가 intact·unreviewed(`thesis_intact`). `reason_detail` 에 사유 |
| 감시 행 | `state=watch`, `side=reduce`, `horizon=short`, 트리거·주문 가격 없음, 닫힌 `reason_code` | 쓸 수 있는 봉이 없음(`insufficient_history`·`stale_bars`·`price_missing`·`halted_suspect`·`calendar_unknown`·`expiry_passed`·`symbol_not_nxt_eligible`), 보유 수량 미상(`held_quantity_unknown`), 미체결 매도가 전량 예약(`held_fully_reserved`), 정수 단위·최소 주문액 미만, 워치리스트가 매수 전용(`watchlist_side_buy_only`), 논지가 약화·붕괴인데 가격 근거가 약함 |

감축 행은 매수 구간 열(`buy_limit_price`·`buy_max_price`)을 **갖지 않는다**. `quantity`·`notional`(= 수량 × 목표)·`sell_target_price`·`stop_price`·`invalidation_price`·`valid_until`
이 채워진다. 마이그레이션 `20261202_hk8024_reduce_rows`(추가형, 운영자 적용)가 `state_fields` 를 "active 행은 감축 행이 아니면 매수 구간 필수"로 완화하고
`v2_reduce_buy_zone`(감축 행은 매수 구간 NULL)을 더한다. 🔴 완화 식은 `side IS NOT DISTINCT FROM 'reduce'` 다 — `side = 'reduce'` 로 쓰면 v2 이전 행(side NULL)에서 CHECK 가 NULL 이 되어
통과한다. 구 CHECK 는 이름이 아니라 정의로 찾아 교체한다. 근거 코드 7개(`held_reduce`·`held_sell_reservation_unread`·`held_weak_price_basis`·
`held_net_return_below_minimum`·`held_fully_reserved`·`held_quantity_unknown`·`watchlist_side_buy_only`)가 더해졌다. 🔴 마이그레이션을 코드보다 **먼저** 적용해야 한다
(감축 행은 옛 `state_fields` 에서 거부된다). downgrade 는 활성 감축 행이나 새 코드가 있으면 거부한다.

**결정표** (`held.decision_table`, 모든 행의 `held.table` 에 기록)

- 가격 근거: 컷오프까지의 마지막 종가 위에 **이미 관측된** 가격. ① 종가 위 가장 가까운 스윙 고점(`swing_resistance`), 없으면 ② 최근 20봉(`prior_high_bars`)의 최고가가
  종가보다 높을 때 그 값(`recent_range_target`, 직전 고점). 둘 다 없으면 종가 + 3 ATR 만 남는데 이것은 관측된 가격이 아니므로 **약한 근거**(`atr_target_fallback`)다.
- 목표 = 근거 가격의 호가 단위 올림. 워치리스트·일일 계획의 `min_sell_price` 가 더 높으면 올린다(근거 종류는 그대로).
- 비용 후 수익률 = `(목표 − 마지막 종가) / 마지막 종가 − 비용`. 비용 = 후보 점수 정책의 시장별 왕복 bp(`COST_BPS`: KR 25, US 10, Upbit 15, Binance 25; `kr_nxt`→KR, `us_day`→US)를
  **전액** 뺀다(목표 매도를 왕복 완료로 본다). 최소 수익률 = 레벨 플랜 최소(주식 2%, 크립토 1.5%). 최소 미만이면 보류.
- 손절 = `floor_tick(지지 − ATR/2)`, 무효화 = `floor_tick(지지 − ATR)`, 지지 = 종가 아래 최근 스윙 저점(없으면 종가 − 2 ATR). 보호 하한 = `ceil_tick(손절 × (1 − 100bp))`(hk 8003).
- 수량 = 보유 수량 − 열린 매도 주문 수량. 주식은 정수 주 내림, 크립토는 8자리 내림이며 Upbit 5,000 KRW·Binance 5 USDT 최소 주문액 미만은 감시 행이다. 가격은 호가 단위를 지킨다.
- 익절(`take_profit`)과 손절(`stop`)은 행 안의 **분리된 조건**이다(`held.take_profit`·`held.stop`, 트리거는 `target_price`·`stop_price`). 논지 이탈(thesis break)은 가격 다리가
  아니다: `held.thesis`(상태·판단·다음 검토일·`source`)에 따로 기록한다. 감축 방법은 가격 다리뿐이므로 `broken` 논지가 무조건 청산 주문이 되지는 않는다.

**운영자 논지 저장소 (hk 8235)** — `long_horizon.thesis.v1`은 `review.long_horizon_theses`에
계좌 참조·시장·종목별 논지를 추가 기록한다. `scripts/long_horizon_thesis.py set`은
논지 본문, 가격 조건(`--invalidate-at-or-below`, `--invalidate-at-or-above`)이나 비가격 조건
(`--non-price-invalidation`), 다음 검토일과 `operator:<이름>`을 받는다. 기본 실행은 미리보기이고
`--commit`으로 버전을 추가한다. 비가격 조건의 성립을 확인한 운영자는 `--non-price-invalidated`를
붙여 새 버전을 기록한다. `list`는 계좌·시장·종목별 최신 버전을 조회한다. 버전 순서는 DB의 생성 시각과
ID로 결정한다. `at_app` 역할에는 SELECT와 입력 열의 INSERT만 부여하며 생성 시각은 DB가 기록한다.
`recorded_by`는 인증되지 않은 표기이며 저장된 논지는 주문 허용 여부를 결정하지 않는다.
UPDATE·DELETE·TRUNCATE는 거부하며 기록이 있는 테이블은 다운그레이드할 수 없다.

**장기 논지** — 레벨 플랜의 장기 논지 상태는 운영자 플래그로 선언한다. 운영자가 `scripts/build_level_plans.py --long-term-thesis 종목=상태`(반복 가능, `intact|weakened|broken|unreviewed`, 중복·잘못된 값은 거부)로 선언한
종목만 장기 보유로 본다(`held.thesis.source=operator_declared`). 선언이 없으면 모든 포지션은 단기이고 논지는 `unreviewed`(`none_recorded`)다. 선언된 intact·unreviewed 는 가격과 무관하게 보류,
weakened·broken 은 가격 다리를 그대로 두고 `judgement`(reduce·exit)와 검토일(7일·1일)만 기록한다. 선언 없이 약한 근거·낮은 수익률로 보류된 행의 논지는 `unreviewed`(검토일 7일 뒤)다.

**보유 수량** — 점수 회차가 매도 보드를 만든 바로 그 보유 스냅샷에서만 온다. `candidate_scoring.inputs.held_quantities` 가 회차와 같은 SQL·같은 컷오프·같은 활성 계좌 규칙으로
계좌별 수량을 읽고, `scoring.resolve_held` 가 회차에 저장된 계좌 상태(`board_states.sell.holdings_accounts`: 계좌 참조·`ok`·`last_good_snapshot_at`)와 맞춘다. 상태가 `ok`
이고 관측 시각이 정확히 같고 읽기가 완전할 때만 수량을 쓴다. 한 종목이 여러 계좌에 있으면 합산하고 `held.quantity.accounts` 에 계좌 참조별로 남긴다(행은 종목당 하나이므로 계좌 분배는 E1 발급기 몫).
열린 매도 주문(`readers.sell_reservations`)은 KIS·Toss·Upbit 실계좌와 KIS·키움 모의 원장의 `accepted|pending|partial` 매도 주문의 남은 수량(원장이 체결량을 가지면 주문 수량 − 체결량)을
시장별로 합산한다(14일 이내). 단 모의 원장에서는 E1 발급기가 level plan reduce 의도로 낸 주문을 세지 않는다(아래 hk 8051 절, hk 8063). 체결이 아직 대사되지 않은 주문도 열린 것으로 세므로 수량이 작아지는 쪽(안전)으로만 틀린다. **읽기에 실패하거나 크기를 읽을 수 없는 열린 주문이 있으면**
예약을 모르는 것으로 두고 수량은 보유 수량 전부, 근거 코드 `held_sell_reservation_unread` 와 `held.quantity.reservation_reason` 을 남긴다.

**보유 읽기 실패 (🔴 빈 목록이 아니다)** — 회차의 보유 상태(`scoring.holdings_state`)가 `ok`·`confirmed_empty` 가 아니면(`read_failed`·`unavailable`·`unconfirmed`(stale·부분)·`not_recorded`),
계좌 스냅샷을 다시 읽지 못하거나 저장된 상태와 맞지 않으면(`holdings_snapshot_mismatch`·`holdings_snapshot_unread`·`holdings_accounts_unverified`) 매도 보드 종목에는 **행을 만들지 않는다**. 배치는
이유를 남긴다: 경고 `held_reduce_skipped`(그리고 기존 `holdings_read_failed`·`holdings_unavailable`·`holdings_unconfirmed`), `params.held = {sell_symbols, rows: 0, skipped_reason,
skipped_symbols}`, `params.holdings_state`. 확인된 빈 보유(`confirmed_empty`)는 `params.held = {sell_symbols: 0}` 다 — 읽기 실패와 다른 사실이다. 정상일 때 `params.held` 는
`{sell_symbols, reduce_rows, hold_rows, watch_rows, reservation_state, reservation_reason}` 를 센다.

**읽기·소비자** — 읽기 API v2 행에 `held`(계약 `HeldBasis`: `decision`·`reason`·`table`·`quantity`·`take_profit`·`stop`·`thesis`)가 더해졌다(매수 행은 null, 추가형이라 기존 v2 필드는 그대로). 🔴 배치 v1 읽기(`read_current`)와 시점 읽기(`read_as_of`)는 매수 구간 모양이고 `side` 가 없으므로 감축 행을 **모두 제외**한다(`side IS DISTINCT FROM 'reduce'`) — v1 소비자가 매수 지정가 null 인 active 행을 보면 안 된다. 감축 행은 v2 읽기로만 나간다(v1 `plan_count` 는 배치 값 그대로라 행 수보다 클 수 있다). 점수 회차 `derived_level_plan`(`read_derived_for_run`)은 hk 8541부터 양쪽을 읽어 각 행에 그 행의 계획만 붙이고(`side` 를 싣는다) 매도 행에는 감축 계획만 준다.
재료는 `inputs.held`(입력 해시에 들어가므로 근거가 바뀌면 해시가 바뀐다)다. `plan_version` 은 hk 8003 규칙 그대로 실행 필드(수량·트리거·가격·만기·손절·목표·논지)가 바뀔 때만
오른다 — 같은 보유가 다음 배치에서 다시 계산돼도 설명 필드(ATR·지지·근거 코드·`held` 블록)만 움직이면 같은 버전이다. 매수 구간을 읽는 두 소비자는 감축 행을 제외한다:
결과 회고(`outcomes._COHORT`)와 KR 종목 퍼널(`kr_symbol_funnel` 의 `plans` 읽기)에 `p.side IS DISTINCT FROM 'reduce'` 가 걸린다.
감축 행의 체결 회고·가상 체결은 이 PR 에 없다(후속: hk 7963/7995 계열).

테스트: `tests/services/level_plans/test_held.py`(결정표: 강한 근거→감축·약한 근거→보류·장기 논지→보류·수량·예약·거부 사유·크립토), `test_held_readers.py`(회차 보유 상태와 수량 대조,
읽기 실패·불일치·불완전 → 사용 불가, 예약 SQL), `test_producer.py`(회차 단위: 감축 행·읽기 실패/stale/불일치 → 행 없음+사유), `test_versioning.py`(버전 안정),
`test_migration_reduce_rows_shape.py`, `test_v2.py`·`tests/contracts/test_level_plans_v2_contract.py`(`held` 읽기·계약 예시: `reduce_short_kr`, `long_horizon_hold`,
`hold_weak_basis_kr`), CI 전용 `test_store_db.py`(CHECK 왕복).

### kis_mock 계정 레벨 플랜 (hk 8051)

E1 발급기(hk 8004)는 `account_type=mock`·`kis_mock`·KRX 행만 받지만 점수 회차의 보유는 실계좌 스냅샷에서 오므로, 모의 계정(hk 6667 첫 매도 경로 검증)용 보유 기반 행이 없었다. `uv run python -m scripts.build_level_plans --account kis_mock --from-scoring-run [latest|RUN_ID] [--commit]` 가 그 계정의 플랜 묶음을 만든다. 🔴 `--account` 가 없으면 코드 경로·출력은 바이트 동일하다(`tests/fixtures/level_plans/hk8051_live_batch_golden.json` 이 변경 전 HEAD 에서 캡처한 골든이고 `test_live_batches_are_unchanged` 가 고정한다). 주문·게이트·스케줄은 없다.

- **범위**: 시장 `kr` 하나(`--markets` 생략 시 kr, 다른 시장은 종료 코드 2 `account_market_unsupported`), 점수 회차 필수(없으면 `account_requires_scoring_run`; 회차를 쓸 수 없으면 스크리너로 폴백하지 않고 그 시장은 만들지 않는다 — `from_scoring_run.skipped`). 모든 행은 `account_type=mock`·`venue=KRX`·`session=krx_regular`이고 같은 회차 id 에 결속된다(배치 `params.scoring_run_id` 와 행 `inputs.scoring_run_id`, 순위가 없는 행도).
- **보유**: `app/services/kis_mock_level_plan_holdings.py`(레벨 플랜 패키지 밖 — 그 패키지는 브로커·원장을 import 할 수 없다)가 읽는다. ① KIS 모의 잔고(`KISClient(is_mock=True).fetch_my_stocks_with_completion`, `validate_kis_mock_config()` 게이트 뒤, 읽기 전용)가 완전(`complete`)하고 모든 행이 읽히면 `basis=kis_mock_balance`(포지션이 0이어도 완전한 읽기만 `confirmed_empty`). ② 아니면 in-effect `kis_mock` 원장 순수량(`ExecutionLedgerRepository.net_quantity_by_match_key_since`, 365일 창, 음수 순량·행 없음은 사용 불가) `basis=kis_mock_ledger_net`; 창 밖 시작 lot 은 포함되지 않는 한계가 있다. 둘 다 안 되면 `MockAccount(state=read_failed|unavailable)`이고 reduce/hold 행은 만들지 않으며 배치가 `params.held.skipped_reason`·경고 `mock_holdings_unavailable`·`held_reduce_skipped` 로 이유를 남긴다 — 읽기 실패는 "보유 없음"이 아니다. 회차의 매도 보드(실계좌 보유)는 모의 빌드에서 쓰지 않는다. 계정 식별은 `derive_account_ref("kis_mock", KIS_MOCK_ACCOUNT_NO)`(발급기와 같은 규칙)이며 원문 번호는 저장하지 않는다.
- **규칙**: 매수 행은 hk 8003, 보유 행은 hk 8024 규칙 그대로이다. 열린 매도 주문 예약은 `review.kis_mock_order_ledger` 만 읽는다(`readers.sell_reservations(..., kis_mock_only=True)`). 🔴 단 E1 발급기가 level plan *reduce* 의도로 낸 주문(원장 `correlation_id = 'intent-gateway:lps:<intent id>'` 이고 그 의도의 `level_plan_side='reduce'`, hk 8063)은 예약에 세지 않는다(`readers._KIS_MOCK_OPEN_SELLS`, 실전 KR 합집합의 모의 원장 분기도 같다). 세면 resting 익절이 포지션 전체를 쥔 채로 다음 빌드가 `held_fully_reserved` watch 행(새 버전)을 내고, 이전 버전의 손절은 `plan_version_stale`·새 행은 `row_not_active` 라 포지션이 보호 없이 남는다. 발급기는 자기 주문을 읽고 취소를 요청한 뒤 `prior_order_working` 으로, 원장이 취소 확인을 보일 때까지 `prior_intent_unsettled` 로 거부할 뿐 다음 다리까지 이어서 내지 않는다 — 🔴 호출자(Fillwire)가 원장 정산을 확인한 뒤 같은 다리를 **다시 요청**해야 하며, 그때 현재 `sellable`·`position` 과 새로 조건을 만족하는 호가를 실어야 한다(안 하면 취소 뒤 포지션이 손절 없이 남는다). 그 주식은 계획이 다시 쓸 몫이고, 과매도는 호출자가 읽는 브로커 `sellable` 이 막는다. 다른 출처의 주문과 매수 의도의 게이트웨이 주문은 계속 센다. 운영자 워치리스트는 모의 계획에 적용하지 않는다(`mock_account_watchlist_not_applicable`).
- 🔴 **실계좌 계획과의 격리**: 한 (시장, 종목)의 `plan_version` 순서는 계정과 무관하게 공유되므로(`account_type` 이 실행 필드다) 실전 워치리스트에 오른 종목의 모의 행은 실전 계획의 버전을 올려 Fillwire 가 쥔 버전을 폐기시킨다. 모의 배치는 시장 키를 공유하므로 시장 단위 "최신 배치" 읽기가 모의 배치를 고르지 않도록 모든 실전 읽기(`service._BATCH`·`_DERIVED`·`_AS_OF`, 결과 회고 코호트, `kr_symbol_funnel` 계획 읽기)에 `params->>'account' IS DISTINCT FROM 'kis_mock'`(`vocabulary.live_batch_predicate`)를 건다; 모의 행은 plan id 로 읽는 E1 발급기만 본다. 그래서 워치리스트에 오른 종목은 모의 묶음에서 빼고 `params.mock_account.live_listed_skipped` 와 경고 `mock_account_live_listed_skipped` 로 남긴다. 계정 분리를 표로 하려면 새 시장 키/열이 필요하다(마이그레이션; 미결 설계 결정).
- **한계**: 행은 `account` 열이 없어 모의 계정 묶음은 배치 `params.account=kis_mock` 과 행 `inputs.account` 로만 구별된다. 발급기는 이 구분을 읽지 않는다(실전 빌드의 미등록 종목 행도 `account_type=mock` 이다). 모의 감축(reduce) 행은 E1 발급기가 의도로 발급한다(hk 8063, `kis_mock`/KRX 한 곳뿐, 규칙은 브로커·레저 계약의 「level plan 감축(reduce) 행의 매도 의도」). 아직 열린 것은 이 배치/행 표지를 발급기가 읽지 않는다는 점이다.
- **테스트**: `tests/services/level_plans/test_mock_account.py`(보유 → reduce/hold 행 결속, 읽기 실패 사유, 실계좌 골든, 워치리스트 격리, 잔고·원장 리더, CLI 거부, 모의 행의 `level_plan_intent_replay` 드라이 재생이 의도 1건).

### 레벨 플랜 결과 회고 (hk 7963)

- 후보 점수 읽기 게이트와 동일한 토큰으로
  `GET /trading/api/candidate-scoring/plan-outcomes?market=kr|kr_nxt|us|upbit[&from=YYYY-MM-DD&to=YYYY-MM-DD]`
  를 조회한다. CLI는 `uv run python -m scripts.level_plan_outcomes --market M [--from D --to D] [--run-id UUID]`다.
  날짜 경계는 배치의 세션 날짜를 양끝 포함해 거른다. 필터를 생략하면 시장의 최신 배치 하나를 읽고,
  300개 플랜을 넘는 조회는 날짜 또는 `run_id`로 범위를 좁히도록 거부한다. API의 `limit`(기본 50, 최대 100)과
  `offset`(기본 0)은 플랜 ID 순서로 행을 나눈다. `total`과 집계는 필터에 맞는 전체 플랜을 반영하며
  `next_offset`은 다음 페이지가 있을 때 반환한다. CLI는 해당 범위의 행을 모두 반환한다.
  두 경로 모두 READ ONLY 스냅샷과 8초 문장 제한을 쓰고 분봉은 한 플랜씩 모아 평가한다.
- 분봉 시작이 배치의 입력 컷오프 이상이고 종료가 만료·평가 시각 중 이른 시각 이하여야 한다.
  입력 컷오프부터의 가상 레벨 터치를 평가한다.
  KR은 research 1분봉의 KRX 정규 또는 NTX 프리·애프터, US는 research 1분봉의 상장 거래소 정규장을 쓴다.
  US 상장 거래소는 컷오프까지 존재하고 마지막 갱신까지 확인된 거래소를 쓴다. 증명이 없으면
  `no_minute_bars`와 `listing_venue_unproven`을 반환한다.
  Upbit은 spot의 닫힌 1분봉을 쓴다. 양의 거래량과 평가 시각까지의 최초 수신이 필수다.
  Upbit의 최초 수신은 `greatest(ingested_at, coalesce(source_event_at, ingested_at))`이다
  (`ingested_at`은 쓰기 트랜잭션 시작 시각이라 페이지 수신보다 이를 수 있다; hk 7974).
  최초 수신을 증명하지 못하는 research backfill·promotion 배치는 제외한다.
  KR 경매 개정도 `revised_at`이 평가 시각 이하여야 한다. 적격 봉이 없으면 `no_minute_bars`다.
  워치는 `not_evaluated`와 원래 사유를 반환한다. KR은 입력에 저장된 마지막 종가의 세션에서
  평가 시각까지 수신된 KRX 공식 종가가 다르면 `excluded_unreconciled_close`다.
- 저가가 매수 지정가 이하인 첫 봉을 `touch, not a fill`로 표시한다. 이후 첫 사건은
  손절(저가), 목표(고가), 동시 충족(`ambiguous_same_bar`), 무효화(종가 미만)로 판정한다.
  진입 봉은 봉내 순서를 증명할 수 없어 청산·MFE·MAE에서 제외한다. 만료까지 사건이 없고
  수집 연속성이 만료까지 증명되면 터치한 계획은 `expired_open`과 만료 전 마지막 적격 종가,
  미터치 계획은 `not_touched`다. 창이 열려 있고 종결 사건이 없으면 `pending`이다.
- **수집 연속성 증거 (hk 7974)**: 종결 결과(첫 사건과 만료)는 계획의 첫 분봉부터 그 사건 또는 만료까지
  수집이 끊기지 않았다는 증거가 있을 때만 낸다. 증거가 닿는 시각(`covered_until`)보다 늦게 닫히는 봉은
  첫 사건이 될 수 없다 — 그 앞의 미수집 구간에 더 이른 사건이 있었을 수 있기 때문이다.
  사건이 없는 결과(열린 `pending`, `not_touched`, `expired_open`)는 증거가 평가 시각(만료가 먼저면
  만료)까지 닿을 때만 낸다. 증거가 모자라면(끝쪽 미수집 분 포함) `pending`과 닫힌 사유를 낸다:
  `collection_coverage_unproven`(시작 시점의 증거가 없음), `collection_gap`(증거가 중간에 끊김).
  어느 쪽도 미체결·미도달(miss)이 아니며 이 행은 집계의 비율·평균에서 빠지고 `counts`에만 남는다.
  Upbit의 증거는 수집기가 게시하는 `public.upbit_minute_collection_coverage`(평가 시각까지 완료된
  범위의 합집합 중 첫 분을 담은 구간의 끝)다. 이 범위는 고정 마켓(KRW-BTC·ETH·XRP)만 게시하므로
  그 밖의 Upbit 종목은 항상 `collection_coverage_unproven`이다. KR·US에는 수집 영수증이 없어
  행 자체가 증거다: 연속매매 구간(KRX 09:00–15:20 — 15:20–15:30 종가 단일가 제외, NXT 프리 08:00–08:50·
  애프터 15:40–20:00, US 정규장 달력 개폐장)의 모든 분 시작에 저장된 행(거래량 0 포함)이 있어야
  연속이다. 빠진 분은 공급자의 무체결 생략과 수집 누락을 구분할 수 없어 공백으로 본다(얇은 종목은
  잠정 상태로 남을 수 있다). 달력이 분류하지 못하는 날짜도 공백이다. 창 상수는 `session_segment_of`의
  복사본이며 `tests/services/level_plans/test_outcomes.py`가 일치를 고정한다.
- **페이지 고정 (hk 7974)**: 응답의 `evaluated_at`을 다음 페이지 요청의 `evaluated_at` 쿼리로 보내면
  평가 시각이 고정되어, 그 시각 뒤에 관측·수신된 배치·분봉이 `total`, 행, 집계를 바꾸지 못한다.
  코호트가 한 배치이면 응답에 `batch_id`가 있고(여러 배치이면 null), 이를 `batch_id` 쿼리로 함께 보내면
  기본 코호트(최신 배치)는 완전히 고정된다. `batch_id`는 `evaluated_at` 없이 보낼 수 없다(422). 고정하지
  않은 요청은 매번 최신 배치와 현재 시각으로 읽는다. 날짜·`run_id` 필터 코호트는 `evaluated_at`만으로
  고정하며, 평가 시각 이전의 관측 시각으로 늦게 커밋된 배치는 그 코호트에 끼어들 수 있다. CLI는
  `--evaluated-at`(과 `--batch-id`)로 같은 코호트를 다시 읽는다.
- 수익률은 매수 지정가 대비 비율이며 순수익률은 왕복 10/25bp를 뺀 값이다.
  손절·목표는 해당 레벨, 무효화는 봉 종가를 쓴다. 동시 충족은 청산 가격을 확정할 수 없어
  수익률이 비어 있다. MFE와 MAE는 진입 이후 청산 사건 봉까지의 고가·저가를 매수 지정가 대비
  부호 있는 백분율로 표시한다. 유리한 방향은 0 이상, 불리한 방향은 0 이하이며,
  진입 이후 봉이 없으면 두 값 모두 비어 있다. 숫자는 10진 문자열이다.
- **진입 전 목표 도달 (hk 8914)**: 매수 플랜에서 첫 진입 터치 전에 고가가 목표가 이상이고 저가가
  매수 지정가보다 높은 적격 봉이 연속성 증명 구간에 있으면 `target_before_touch`로 판정하고 첫 봉의
  시작을 `target_first_at`에 남긴다. 목표와 첫 터치를 함께 충족한 봉은 진입으로 처리한다.
  `if_not_cancelled`는 같은 분봉 순회에서 기존 진입·청산 규칙으로 계산한 판정, 사유, 터치·청산 시각,
  총수익률 및 왕복 10/25bp 순수익률이다. 목표 도달 이후에 수집이 끊기면 취소 가정은 확정이고
  미취소 가정은 기존 연속성 규칙을 적용한다. 이 플랜은 별도 판정 건수에 들어가며 터치율과 실패율
  분모에서 제외한다. `target_first_comparison`은 해당 건이 있는 시장·보드별 전체 코호트의 건수,
  뒤늦게 터치한 건수와 그 판정 분포, 알려진 순수익률의 평균·중앙값(왕복 10/25bp), 취소 가정 순수익률
  `"0"`을 반환한다. 보드가 없는 행은 null 보드로 모은다. CLI는 `--compare-target-first`로 비교 블록을
  포함한다.
- 시장·보드·순위 구간(1–5, 6–10, 11–20, 21+)별로 판정 건수를 반환한다.
  보드나 순위가 없는 플랜도 개별 행에는 남는다. 터치율 분모는 적격 봉이 있는 평가 대상,
  목표 우선율 분모는 터치한 플랜이다. 평균은 값이 있는 행만 사용한다. 잠정(`pending`과
  `collection_*` 사유) 행은 `counts`에만 들어가고 비율과 평균에는 들어가지 않는다.

### 후보별 결과 분류와 체결 기준 수익 (hk 8468)

운영자 결정 `decision/2026-12-05/at-dots-board-order-flow` 항목 5. 위 `plan-outcomes` 조회와
`scripts.level_plan_outcomes` 에 **추가 필드만** 더한다(`rows`·`aggregate`·게이트·토큰은 그대로).
코드는 `app/services/candidate_outcomes/`(레벨 플랜 패키지는 주문·체결 원장에 닿을 수 없어 밖에 둔다)이고
읽기 전용이다: 플랜 코호트와 같은 `REPEATABLE READ READ ONLY` 스냅샷에서 SELECT 만 하며 주문·점수·보드
화면을 바꾸지 않는다.

- **응답**: `candidates`, `candidate_total`, `candidate_next_offset`, `candidate_counts`(결과가 null 인
  후보는 `undetermined`), `candidate_unavailable_reason`(`cohort_too_large`: 회차 300개 또는 후보
  2,000개 초과 / `scoring_runs_unavailable`), `candidate_sources`(원천별 `ok|unavailable`).
  `candidate_offset`(기본 0)과 `limit` 이 후보 페이지를 나눈다. CLI 는 후보 전부를 낸다. 다음 후보 페이지는
  처음의 `from`·`to`·`run_id` 와 `evaluated_at` 을 그대로 보낸다. 날짜 필터가 있으면 `batch_id` 를 함께
  보내도 날짜가 후보 회차를 고른다.
- **후보 단위**: 점수 회차의 `buy`·`sell` 보드 한 행(회차, 보드, 종목, `row_kind`). 회차는 선택된 플랜
  배치가 가리키는 회차이고, 날짜 필터는 그 날짜의 변경 트리거가 아닌 회차도 넣는다(플랜이 없는 회차도
  보인다). 그 회차의 live 배치와 `kis_mock` 계정 배치의 플랜을 모두 읽는다. `sell` 행은 감축(`reduce`)
  플랜, `buy` 행은 감축이 아니고 `scoring_row_kind`(없으면 `new_entry`)가 같은 플랜과 맞는다.
- **주문 증거는 플랜 id 로만 결속한다**: 같은 (market, symbol, plan_version)을 다시 말한 플랜 행의 id 를
  포함하되, 후보 플랜의 배치 컷오프 이후에 기록된 주문만 센다. 종목·날짜 추측 매칭은 없다. 같은 버전을
  다시 말한 여러 후보에는 같은 주문이 함께 보인다(`evidence.ref` 가 같다). 원천: 레벨 플랜 모의 실행기
  journal 의 진입 leg, E1 intent 의 submit child(`kis_mock`·`kis_live`·`toss_live`)와 각 주문 원장 및
  `execution_ledger`(`execution_ledger_in_effect()`), Upbit P1 파일럿 저널(`upbit`), KIS P2 NXT
  저널(`kr_nxt`). KIS 체결 수량은 합산하지 않는 하한(권위 누적 행 또는 가장 큰 단일 websocket 통지)이다.
  모의 실행기 leg 는 같은 주문의 `execution_ledger` 가 저널보다 많은 수량을 증명하면 그 수량·가격·수수료를
  쓴다(저널과 합산하지 않는다. 주문 수량을 넘으면 수량 미증명). E1 `broker_rejected` 와 Upbit P1
  `rejected` 종결은 `rejected_by_venue` 이고, Upbit `submitted` 만 있는 주문은 접수되어 작업 중이다.
  🔴 **봉이 가격에 닿은 것은 체결이 아니다.**
- **결과(`outcome`, 후보마다 하나)**:

| 값 | 판정 | `reason` |
|---|---|---|
| `no_plan` | 이 행으로 만든 플랜이 없거나 watch 플랜 | `no_plan_batch`·`scoring_row_unranked`·`not_selected_for_plan`·`plan_built_from_other_row`·`plan_watch` |
| `held` | 감축 보드의 보류 행(`long_horizon_hold`) | `hold_decision` |
| `condition_not_met` | active 플랜, 주문 없음, 수집 연속성이 증명된 구간에서 트리거 미도달(매수 = 지정가, 감축 = 목표 고가·손절 저가; hk 7963/7974 규칙) 또는 매수 진입 전 목표 도달(`final=true`) | `window_open`·`window_expired`·`target_reached_before_entry` |
| `unfilled` | 송신했으나 체결 증거 없음, 또는 가격은 닿았으나 주문 없음(`touch_label`="touch, not a fill") | `order_working`·`order_closed_unfilled`·`send_unresolved`·`touched_without_order` |
| `order_refused` | 송신 전 거부 또는 접수 거절 | `refused_before_send`·`rejected_by_venue` |
| `partially_filled` | 증명된 체결 < 그 경로의 주문 수량(경로의 가장 큰 주문) | `order_working`·`order_closed` |
| `filled` | 증명된 체결 ≥ 그 수량 | `full_quantity` |
| null | 저장 증거로 정할 수 없음 — 미체결·미도달로 읽지 않는다 | `collection_coverage_unproven`·`collection_gap`·`no_minute_bars`·`unreconciled_close`·`order_evidence_unavailable`·`fill_quantity_unproven` |

  live 증거가 mock 보다 우선하고, 같은 등급 안에서는 `filled` > `partially_filled` > 미증명 > `unfilled` >
  `order_refused`(동률은 기본 arm — `price_only` 와 진입 A/B arm `recovery_cross`·`bar_retest` 는 밀린다).
  결속된 모든 행은 `order_rows` 에 남고 `evidence` 는 판정한 행이다.
  주문 원천 하나라도 읽지 못하면 증명된 전량 체결 외의 주문 판정은 null(`order_evidence_unavailable`)이다.
  `final=false` 는 이후 증거가 바꿀 수 있다는 뜻이다. 주문 저널·원장 행은 현재 상태를 읽는다 —
  `evaluated_at` 은 시각 필터이며 과거의 저널 상태를 재생하지 않는다.
- **체결(`fill`)**: 수량, 체결 평균가, 계획가(매수 = 매수 지정가, 감축 = 첫 체결 다리의 목표 또는 손절),
  `fill_vs_plan_bps` = (체결가 − 계획가) / 계획가 × 10000(부호 그대로). 비용은 모든 체결에 브로커가 준
  수수료·세금이 있으면 `recorded`, 아니면 후보 점수 왕복 bp 의 절반을 체결 금액에 곱한
  `estimated`(`model_bps`)다. `order_quantity` 는 판정에 쓴 경로의 가장 큰 주문 수량이다.
- **수익(`horizons`: `15m`·`1h`·`close`)**: 첫 체결 시각부터이며 체결 이후에 시작하는 온전한 1분봉만
  쓴다. `return_pct` 는 매수 (가격−체결)/체결×100, 매도는 부호 반대. `mae_pct` 는 0 이하의 최대 불리
  움직임이다. 체결 시각은 브로커 체결 시각, 없으면 최초 관측(모의 leg 는 `opened_at`)이다.
  `broker_order_time` 만 있으면 시각은 남기되 수익은 `fill_time_unknown` 이다. 종가: `kr` 정규장 단일가
  봉(보통 15:30, 수능일 16:30; 단일가 앞 10분은 요구하지 않음), `kr_nxt` 체결 세션의 끝, `us`
  정규·프리 체결은 정규장 마감(조기 폐장 반영)·애프터 체결은 20:00 ET(조기 폐장일 17:00), `upbit` 다음
  UTC 자정. 아직 끝나지 않으면 `pending`(`horizon_not_closed`), 분이 빠지거나 증명되지 않으면
  `unavailable` + 사유(`missing_bars`·`collection_coverage_unproven`·`closing_auction_bar_missing`·
  `no_trades_in_window`·`window_crosses_session_end`·`fill_outside_session`·`fill_time_unknown`·
  `fill_price_unknown`·`listing_venue_unproven`·`session_calendar_unknown`·`bars_unavailable`)이며 값은
  null 이다.
- **시각 5개는 서로 다른 필드다**: `market_event_at`(점수 행이 사용한 요인 관측 중 가장 늦은
  `event_at`), `first_received_at`(그 관측의 최초 수신), `decided_at`(E1 intent 생성 — 송신한 주문이 없는
  발급 intent 도 포함, 없으면 플랜 배치 관측 시각 — `decision_basis`), `order_sent_at`(`order_sent_basis`: child 저널·모의 송신 claim·모의 저널
  기록·파일럿 송신 진입·파일럿 claim), `filled_at`(`fill_time_basis`: `broker_fill_time`·
  `broker_order_time`·`observed_at`). null 은 `timestamps.missing` 에 사유가 있다.
- **못 돌린 경로(`not_run`, 송신한 주문이 없는 후보)**: `reason`·`next_condition`(다음 장에 돌 조건)·
  `basis`·`detail`. `no_plan` 사유들, `plan_watch`, `hold_decision`, `order_refused`, `session_closed`
  (컷오프 이후 장이 열린 적 없음), `watchlist_missing`(워치리스트에 없어 모의 전용인 플랜이고 모의
  경로가 없음), `no_live_path`, `gate_off`, `condition_not_reached`, `no_order_recorded`. 만료한 플랜의
  다음 조건은 `new_plan_needed` 다. 🔴 `gate_off` 의 `basis=evaluator_environment` 는 **평가한 프로세스의
  설정**이며 그날 실행기 설정의 이력이 아니다(스위치 이름만 내고 값은 내지 않는다).
  경로: `kr` live → E1 `kis_live`(전략 레지스트리 `live` 포함), `kr` 모의 → E1 `kis_mock`(모의 계정 매수는
  모의 실행기도), `kr_nxt` live 고정 종목 → P2(레벨 플랜 intent 는 NXT 로 발급되지 않는다), `us` 모의 →
  Alpaca paper 실행기, `us` live 매수 → E1 `toss_live`(hk 8463, 전략 레지스트리 `live` 포함), `us` 감축 →
  없음, `upbit` live KRW-BTC·KRW-ETH 매수 → P1.
- **읽지 않는 것**: Kiwoom 모의 원장(레벨 플랜 결속 없음), `us_day`·P6(이 조회의 플랜 시장 아님),
  `level_plan_funding_decisions` 의 현금 부족 결정(주문 원천이 아니다).
- **테스트**: `tests/services/candidate_outcomes/`(결과별 fixture, 터치≠체결, 손 계산 수익·MAE, pending,
  결손 분봉, 시각 5개, 못 돌린 사유, 조립·CLI; `test_readers_db.py` 는 CI),
  `tests/contracts/test_candidate_scoring_v1_contract.py`.

### KRX 종가 결정 입력 (hk 7624)

- 레벨 플랜(`kr`·`kr_nxt`), KR 후보 점수, KR 세션 재생은 15:31 KST부터 해당 세션의
  15:30 KRX 단일가를 `auction_bar_provisional`로 사용할 수 있다. 저장 분봉의 최초 수신
  (`retrieved_at`)은 결정 시각 이하여야 한다. backfill·promote 행은 제외한다. hk 6757 정정도
  `revised_at`이 결정 시각 이하일 때만 적용한다. OHLCV는 알려진 KRX 정규장 분봉으로 구성한다.
- 해당 세션의 `public.krx_official_daily` OHLC가 유효하고 `first_received_at` 이후에 결정했다면
  공식 봉이 우선하며 근거는 `official_daily`다. 다음 세션의 15:31 전까지 레벨 플랜·점수는
  직전 완료 세션의 같은 기준을 적용한다. 이미 저장한 계획과 점수 회차는 추가 전용이다.
- 레벨 플랜의 입력 JSON과 해시, 점수의 가격 요인 출처, 재생의 `data_readiness.close_basis`에
  근거를 남긴다. 분봉으로 하루 거래대금을 증명할 수 없으므로 provisional 봉의 점수는
  직전 일봉 거래대금이 있으면 그 관측 시각·출처와 함께 쓴다. 나머지 가격 요인은 provisional
  종가까지 계산한다. 단일가 최초 수신 및 정정에는 컷오프와 같을 때도 허용하며, 일반 점수
  입력과 공식 일봉의 엄격한 컷오프는 유지한다.

### 후보 순위 및 평가 (hk 7457)

`scripts.candidate_scoring`의 `build`는 시장별 시점 기준 순위를
`review.candidate_scoring_runs`에 추가한다. 관측 및 사건 시각은 컷오프보다
엄격히 앞서야 한다. 현재 값이 컷오프 이후에 갱신된 소스는 그 값을 사용하지
않는다. 가격 요인은 마감된 일봉, 국내·미국 매수 후보는 저장된 모멘텀 관측,
암호화폐 매수 후보는 저장 일봉 거래대금과 운영자 워치리스트를 사용한다.
Binance의 일봉 범위는 USDT USD-M이다. 이 계좌 스냅샷은
Binance 실보유를 제공하지 않으며 해당 범위는 `snapshot_unavailable`로 표시한다.

**변경 감지 (hk 7911)**: `scripts.candidate_scoring_follower`는 최신 회차의
보드 또는 운영자 워치리스트 종목에 한해 저장 입력의 수신·기록 시각을 확인한다.
국내(KRX·NXT)와 미국(프리·정규·애프터)은 거래 시간 중 시장별 최소 5분,
암호화폐는 최소 15분 간격으로만 다시 계산한다. 각 회차는 기존 빌더로
현재 컷오프의 시점 기준 전체 스냅샷을 추가한다. 변경 회차의 `trigger`는
`kind="change"`, `sources`(변경 저장소 목록), `symbols`(고유 종목 수),
`base_run_id`를 담는다. CLI `build`는 `kind="schedule"`을 저장하며
기존 회차의 payload에는 `trigger`가 없다. 커밋 뒤
`scoring:runs:<market>` Redis 스트림에 `run_id`, `market`, `cutoff_at`,
`trigger_kind`를 발행한다(약 1,000개 보존). 발행 실패는 로그에 남기며
커밋된 스냅샷은 조회할 수 있다. 변경 회차는 발행 뒤 같은 회차 ID로 레벨 플랜을
생성해 커밋한다(`kr` → `kr`·`kr_nxt`, `us` → `us`, `upbit` → `upbit`,
`binance`는 `plan_product_unsupported`). 플랜 실패는 회차 ID와 함께 기록하며
다음 변경 회차에서 다시 시도한다. 스케줄·변경 회차는 빌드와 동일한 PostgreSQL
스냅샷에서 직전 30분 수신 기록의 종목별 해시를 내부에 저장한다. 다음 감지는
지난 컷오프 이전에 수신됐지만 커밋이 늦어 당시 보이지 않았던 기록도 이 구간에서
확인한다. 해시가 없는 이전 회차에는 기존 컷오프 경계를 적용한다. 이전 컷오프보다
30분 넘게 앞선 수신 시각은 이 재확인 범위 밖이다.

**팔로워 연결 복구 (hk 12513)**: `follow()`는 전용 연결 하나와 advisory 잠금 하나로 모든
읽기·쓰기를 하고, 그 연결을 잃으면 끝난다. 바깥 루프 `follow_reconnecting`이 새 연결로 다시
부르며, 같은 잠금을 얻기 전에는 tick을 돌리지 않는다. 다시 시도할 손실은 `is_connection_lost`
한 곳에서 판정한다: `connection_invalidated`, asyncpg `ConnectionDoesNotExistError`와 닫힌 연결
`InterfaceError`, SQLSTATE 08 계열과 57P01–57P03, 연결 중의 `OSError`·`TimeoutError`, 잠금 연결
상실(`LockConnectionLost`). 그 밖의 오류(57014 포함)는 프로세스를 끝낸다. 대기는
30·60·120·300초(이후 300초)이고 전 시장 한 바퀴를 마치면 처음으로 돌아간다. 대기 중 정지
신호는 0으로 끝낸다. 첫 시도의 잠금 실패는 75, 손실 뒤의 잠금 실패는 다시 시도한다. 마지막 한
바퀴(없으면 시작) 뒤 60분 동안 새 바퀴 없이 실패하면 SQL 없는 `FollowerGaveUp`으로 끝나
Dagu 실행이 실패로 보인다.

**보드 분리 (hk 7551, 정책 v4)**: 한 회차는 다섯 보드를 저장한다.
- `buy`: 진입 후보. 주차 종목(`is_parking_instrument`, 459580·357870·SGOV·BIL)은
  워치리스트·모멘텀에 있어도 이 보드에 오르지 않는다.
- `sell`(감축): 컷오프 이전에 확인된 계좌 스냅샷의 보유 종목 중 주차 종목이
  아닌 것만이다. 워치리스트는 감축 후보를 만들지 않는다. 국내·미국·Upbit만 해당한다.
- `cash_raising`: 국내·미국의 주차 보유 종목만이다. 추세 약화 매도로 평가하지
  않고 순위가 매겨진 매수를 위한 자금원으로만 평가한다. 정책
  `cash_raising.order_factor`(v4는 `turnover`)의 컷오프 시점 값이 큰 순서로
  순위를 매기고 그 값을 `funding_priority`에 기록한다. 값이 없거나 컷오프 뒤에
  확정되면 `required_factor_missing:<factor>`로 순위가 없다. 순위가 매겨진 매수
  행이 없으면 보드 전체가 `no_ranked_buy_to_fund`로 보류된다.
- `futures_close`: Binance USD-M에서 확인된 기존 포지션 청산. hk 7850부터
  P4 live pilot 계좌(`BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT`)의
  positionRisk 전수 읽기를 `review.candidate_scoring_holdings`
  (broker `binance-usdm`, market `binance`)에 저장하고, 0이 아닌 포지션의
  종목만 후보로 읽는다. 후보 행은 심볼만 싣는다(방향·수량은 싣지 않는다) —
  청산 방향(롱 청산=매도, 숏 청산=매수)과 수량은 해당 스냅샷 행의 holdings
  JSON에서 읽어야 한다. 전수 읽기가 확인한 빈 스냅샷일 때만 `no_positions`이며,
  그 밖에는 `position_snapshot_unavailable`·stale로 보류한다(불완전·실패 읽기로
  비어 있음을 증명하지 않는다).
- `futures_short`: Binance USD-M 신규 숏. 매수와 같은 선물 후보와
  `allowed_side`가 `sell`·`both`인 워치리스트 종목이며, 매도 방향 요인 규칙과
  `required_buy_factors`(진입 필수 요인)를 적용해 `short_strength`를 기록한다.

보유 스냅샷이 없으면 감축·자금 보드는 `holdings_snapshot_unavailable`,
범위 정보가 없으면 `holdings_coverage_unknown`, 가장 오래된 관측 시각이 없으면
`holdings_snapshot_age_unknown`, 그 관측이 정책 `holdings_stale_after_days`보다
오래됐으면 `holdings_snapshot_stale`로 보류한다. 보류된 행은 요인과 준비도를
기록하지만 점수와 순위가 없고 그 사유를 `score_unavailable_reason`에 남긴다.
`board_states`는 보드마다 `ranked`·`held`·`empty`·`unavailable`·`not_applicable`
상태와 사유를, `cash_raising`에는 `ranked_buy_candidates`를 기록한다. 시장에
해당하지 않는 보드에 후보를 넣으면 저장 전에 거부한다. `evaluate`는 `buy`,
`sell`, `futures_short`(숏 방향 수익률)만 평가하고 자금 순서는 평가하지 않는다.

hk 7786부터 `scripts.account_value_snapshot --scoring-market`가 시장별 보유 관측을
`review.candidate_scoring_holdings`에 추가한다. 기존 일별 가치 스냅샷과 합쳐
관측 시각과 저장 증명 시각이 컷오프보다 엄격히 앞선 행만 읽는다. 새 관측은
커밋 후 별도 publication 시각을 남긴다. 일별 가치 관측은 PostgreSQL에 커밋 시각이
남아 있어야 사용하며, 일별 빈 보유는 완전한 읽기로 인정하지 않는다. 브로커별
최신 식별 계좌는 시장을 가로질러 고르고, 대상 시장 관측이 없는 활성 계좌 또는
브로커는 `missing_holdings_accounts`에 기록한다. 이전·미식별 시리즈는 후보와
freshness에서 제외한다.
`sell`·`cash_raising`의 `board_states`는 계좌별 `holdings_accounts`에
`ok | partial | stale | confirmed_empty | read_failed`와
`last_good_snapshot_at`을 기록하고, `excluded_holdings_accounts`에 제외 사유를
기록한다. `confirmed_empty`는 신선하고 완전한 읽기가 확인된 0 포지션만 의미한다.
읽기 실패와 stale은 후보가 0개인 경우에도 사유를 유지한다. 오래된 저장 회차의
계좌 상태 필드는 null이다. Dagu 적용 명령과 컷오프는
[계좌 가치 스냅샷 런북](../runbooks/account-value-snapshot-daily.md)에 있다.

hk 7850부터 `scripts.account_value_snapshot --account binance-usdm
--scoring-market binance`가 P4 live pilot 계좌의 USD-M 포지션을 같은
writer(`review.candidate_scoring_holdings`, broker `binance-usdm`, market
`binance`)에 추가한다. 읽기는 P4 readiness 클라이언트의 서명 GET
`/fapi/v3/positionRisk`(계좌 증명은 `/fapi/v3/balance`)만 사용하며 주문·
레버리지·마진·listenKey 호출이 없다. 서명 GET 어댑터는 브로커 패키지의
`app/services/brokers/binance/usdm_position_snapshot.py` 하나뿐이다
(ROB-285). 전수 읽기의 0이 아닌 포지션(심볼·방향·수량을 스냅샷 행에 저장)
중 종목만 `futures_close` 후보가 되고, 0 포지션 전수 읽기만
`confirmed_empty`다. 부분·실패 읽기는 `holdings_read_failed`로 저장해
비어 있음을 증명하지 않으며, publication 시각 규칙은 hk 7786과 같다.
Dagu 사본은 `deploy/dagu/at-candidate-scoring/
at-candidate-scoring-binance-usdm.yaml`(미등록)이다.

**점수 회차 → 레벨 플랜 (hk 7906)**: 회차는 레벨 플랜 생산자의 후보 원천이기도 하다.
`deploy/dagu/at-candidate-scoring/at-candidate-scoring-{kr,us,crypto}.yaml`은 등록된
OCI 일정(KR 평일 07:52·09:33·11:33·14:33·15:47·19:33 KST, US 평일 07:13·09:43·12:43·15:43 ET,
crypto 매 2시간 :17)을 그대로 옮긴 미등록 사본으로, 보유 캡처(`account_value_snapshot
--scoring-market … --commit`) → 점수 `build` → `scripts.build_level_plans --commit
--from-scoring-run latest` 순서의 체인이다. 생산자는 회차의 매수·매도 보드를 후보로 쓰고
계획 `inputs`에 `scoring_run_id`·`scoring_board`·`scoring_rank`·`scoring_score`를 남기며,
읽기 API는 그 키로 `derived_level_plan`을 붙인다(레벨 플랜 절·`derived_level_plan` 항목).
회차가 없거나 6시간보다 오래되면 생산자는 기존 스크리너 후보로 폴백한다. 점수·계획 규칙과
주문 경로는 바뀌지 않는다.

일일 계획과 같은 동점 평균 백분위 공식을 적용한다. 미관측 값과 표본이 1개인 요인은
가중평균에서 제외하고 사유를 저장한다. 확인된 시장 경보는 후보를 순위에서
제외한다. 정책 버전, 실제 가중치, 원시 요인 값과 시각, 점수와 동점 순위를
보존한다. 회차는 시장, 일봉 출처 거래소, 컷오프 당시 정규 세션 상태,
`as_of`를 기록한다. 초기 국내 보드는 KRX 일봉만 사용한다. 매수와 매도는
각각 `buy_strength`와 `reduce_basis`를 기록한다. `data_readiness`는 시장에
해당하는 정책 요인 수를 분모로 삼고 관측 가능한 요인 수를 분자로 삼는다
(정책 v6, hk 8014). 확인 대기(미판정) 뉴스 링크는 분자와 분모 어디에도 넣지
않고 `pending_news`에 별도 개수로만 기록하며 채점에서도 제외한다. 이전에는
대기 뉴스가 분모에 들어가 최상위 급등 종목이 준비도 하한 미만으로 순위에서
빠졌다. 컷오프 이후 링크가 갱신되어 당시 대기 상태를 입증할 수 없으면
`pending_news`만 null이고 `data_readiness`는 요인 수로 계산된다. v6 이전에
저장된 회차는 다시 쓰지 않는다.
정책은 관측 준비도가 0.5 미만이거나 미상인 행을 순위 없이 저장한다.
v3 매수 보드는 정책에 지정한 필수 가격 요인이 하나라도 없으면
`required_factor_missing:<name>`을 기록한다. 시장별 첫 누락 요인은 정책 목록
순서로 정한다. 비가격 요인은 선택이며 준비도 계산에 반영한다.
미국 매수의 레버리지·인버스 ETF와 Upbit 매수의 스테이블코인은
`exclusion_reason`을 붙여 저장한다. 미국 분류에는 컷오프 전에 알려진
종목 마스터만 사용한다. 점수가 없는 감축 행은 `reduce_basis_unknown_reason`을
기록한다. 감축·자금 행에는 회차의 보유 스냅샷 범위 상태와 가장 오래된 관측 시각을
표시하며, 이 관측이 `holdings_stale_after_days`(v4는 7일)보다 오래됐으면 stale로
표시하고 보드를 보류한다.
Binance 매수 후보는 계좌 스냅샷과 별개로 75일 가격 조회 범위의 저장 USDT USD-M
일봉을 컷오프 시점으로 복원해 최신 유효 일봉 거래대금으로 최대 200종목을 뽑는다.
`evaluate`는 컷오프 이후 첫 종가를 기준으로 고정 거래일 또는 UTC
일봉 간격의 비용 차감 수익률을 붙인다. 국내 일봉은 20:00 KST에 정산된다.
후속 정정이 있으면 연결된 일봉 이력으로 기준 시각 이전 버전을 복원한다.
미국 수익률에는 같은 수집 배치의 분할조정 Alpaca 종가 쌍만 사용하며,
비교 가능한 목표 종가가 없으면 수익률은 미상이다.
평가는 한 회차·방향·기간별 요인과 합성 점수에 대해 Spearman 순위 상관과
상하위 10% 평균 수익률 차이를 반환한다.

`list`, DEFAULT MCP `get_candidate_scoring`, GET
`/trading/api/candidate-scoring`은 저장 회차를 읽는다.
`CANDIDATE_SCORING_ENABLED`는 기본 false이며 HTTP에는
`X-Candidate-Scoring-Read-Token` 전용 헤더가 필요하다. 스코어러는 주문이나
워치리스트를 변경하지 않는다. Dagu 파일은 수동 실행용 복사본이다.
DEFAULT MCP `get_candidate_scoring`의 각 보드 행은 그 행에 맞는 `level_plan`과
`level_plan_reason`도 싣는다. `level_plan`의 키는 `plan_id`·`plan_version`·`side`·
`row_kind`·`state`·`reason_code`·`account_type`·`mock_only`·`trigger`(`kind`·`params`)·
`order_price`(`method`·`lower_bound`·`upper_bound`)·`quantity`·`notional`·`stop_price`·
`sell_target_price`·`invalidation_price`·`support_price`·`resistance_price`·`valid_until`·
`data_cutoff`·`derived_after_cutoff=true`다. 감축 행에는 `judgement`·`thesis_state`·
`next_review_date`와 `held`(`decision`·`reason`)도 포함한다. 수치 값은 정확한 십진 문자열을
유지한다. HTTP v1의 상세 응답은 기존 `derived_level_plan` 모양을 유지한다.

**Binance USD-M 일봉 입력과 보드 사유 (hk 7584, hk 8976).** `crypto_candles_1d`의
`venue=binance`·`product=usdm_futures` 행은 2026-12-09부터 Dagu
`at-binance-usdm-daily`가 실행하는 Fillwire `daily-candles -market binance-usdm`가
쓴다. hk 7584의 AT 수집기(`scripts/collect_binance_usdm_daily.py`와 fetch/store
glue)는 hk 8976에서 제거됐고, candidate scoring은 저장된 일봉만 읽는다. 보드 응답
`board_states`는 보드마다 `state`와 `reason`을 낸다. 행이 없는 빈 보드는 `state=empty`와 사유다(`no_stored_usdm_daily_bars`·`no_sell_candidates`·`no_candidate_source_rows`·`no_ranked_candidates`). 순위가 없는 행만 있는 보드도 `ranked`가 아니다. 보유 증거가 없으면 `unavailable`이다(`holdings_snapshot_unavailable`). 행마다 `exclusion_details`가 적용된 모든 제외를 `{reason, detail}`로 나열한다.
Upbit 시장 경보 제외의 `detail`은 관측 상태(`upbit:warning`·`upbit:caution:…`)이고, 자산
분류 제외(스테이블코인·레버리지 ETF)는 `detail=asset_classification`이다.
`exclusion_reason`은 이전 값을 유지한다.

#### 정책 v5 — 잠정 요인과 반쪽 가중치 (hk 7856)

운영자 결정(2026-12-01)으로 검증 전용이던 데이터가 매수·매도 판단과 순위에
들어간다. 정책 파일 `config/candidate_scoring_v1.toml`의 현재 버전은 `v7`이며, 요인 표는 세
항목(`weight`, `buy`, `sell`)에 선택 키 `validation_state`(`provisional` |
`validated`)를 더한 형태를 받는다. 원래의 세 항목 배열은 `validated`다.
`provisional` 요인의 저장 가중치는 설정 가중치 × `provisional_weight`(기본
`"0.5"`)이고 회차 `rules`의 `weight`가 그 값이다. 승인·자동승인·상한·레벨 플랜
규칙은 바뀌지 않는다.

- 🔴 **준비도 게이트에 들어가지 않는다**: 잠정 요인은 백분위와 가중 점수에만
  참여하고 `data_readiness`의 분모에서 빠진다. 검증되지 않은 요인이 보드를 통째로
  순위 없이 만들면 "게이트 추가"가 되기 때문이다.
- **`rsi_5m`** (KR 전용, 가중치 1 → 0.5, buy −1·sell +1 — 일봉 `rsi`와 같은 방향):
  hk 8713부터 **읽을 때 계산한다** — 저장된 RSI 행(hk 7790 표)은 읽지 않는다.
  입력은 컷오프의 KST 세션 날짜의 `public.kr_candles_1m_evidence`(첫 수신 분봉만:
  `backfill`·`promote-` 배치 제외, venue `KRX`·`NTX`, 분봉 시작이 컷오프 이전)이고,
  RSI는 `technical_math.calculate_rsi_series`(Wilder, 이전 기록기와 같은 산식)를
  `research_candles.rsi_5m.observe_day`로 컷오프 시점에 평가한 것이다.
  **가장 늦은 닫힌** 5분 봉(`bucket_start + 5분`이 컷오프보다 엄격히 앞섬)이 결정
  봉이고, 결정 봉은 수신이 컷오프 뒤인 분봉까지 포함한 모든 저장 분봉으로 정한다.
  🔴 **그 봉 하나만 판단한다**: 결정 봉의 분봉 중 하나라도 `retrieved_at`(첫 수신)이
  컷오프 이상이거나, 컷오프 시점에 확정되지 않았거나(다섯 분이 다 모이지 않았고
  마감+180초 유예도 끝나지 않음), 확정 시각이 컷오프 이전이 아니면(유예로 확정된
  봉은 마감+180초) 요인은 쓰이지 않고 사유가 `time_unproven`이며 **더 이른 봉으로
  대체하지 않는다**. 값에 쓴 분봉은 모두 수신이 컷오프보다 엄격히 앞선다(이전 봉의
  늦게 수신된 분봉도 값에 들어가지 않는다). 관측 가용 시각(`first_observed_at`)은
  Wilder 입력 접두사의 최대 수신 시각이고, 유예로 확정된 짧은 봉은 마감+180초와의
  늦은 쪽이다. 같은 봉에서는 받아들일 수 있는 venue 중 KRX를 NTX보다 먼저 쓴다.
  결정 봉이 컷오프의 KST 세션 날짜가 아니면 `stale`이다(그날 닫힌 봉이 없고 최근
  14일 안에 분봉이 있는 종목도 `stale`). 먼저 쓸 venue의 결정 봉에 RSI가 없으면
  (Wilder 준비 봉 14개 미만, 또는 정의되지 않은 RSI) `not_collected`이며 더 오래된
  봉이나 다른 venue로 대체하지 않는다. 닫힌 봉도 최근 분봉도 없는 종목은
  `not_collected`다. 🔴 **이전 기록기와 같은 값**: 정상 수신 분봉에서 이 값은
  `observe_day`가 컷오프 직전에 저장했을 값과 같다(골든 테스트
  `tests/services/candidate_scoring/test_rsi_5m_on_read.py`). 달라지는 경우는 둘이다 —
  기록기가 늦게 돌아 저장하지 못한 봉은 이전에는 이른 봉으로 대체됐지만 지금은
  `time_unproven`이고, 확정 뒤 늦게 도착한 분봉은 저장 행에는 없었지만 컷오프 전에
  수신됐다면 지금 값에 들어간다. `loaded`는 읽은 종목(오늘 분봉이 있거나 이전 날
  분봉이 있는 종목) 수다. 요인 증거의 `source`는 `candidate_scoring.rsi_5m`, 행의
  출처 표지는 `rsi_5m:<venue>`다. 변경 감지(hk 7911)는 `public.kr_candles_1m`의 분봉
  수신을 이미 보므로 별도 소스가 없다.
- **`sector_strength`** (KR·US, 가중치 1 → 0.5, buy +1·sell −1): hk 7325 뷰
  (`app/services/invest_sector_strength.py`)의 정산 스냅샷을 읽는다
  (`sector_strength_at`, hk 8736). `public.sector_strength_daily`는 시장·정산 세션일·전체
  입력 지문별 한 행을 추가 전용으로 저장한다. `market_view`는 정렬된 섹터 키·이름·기간별
  지표·구성 종목 수를 담고, `scoring_snapshot`은 종목별 점수·관측 시각·커버리지 근거를 담는다.
  기존 일봉 동기화 CLI와 KRX 공식 일봉 대사 CLI가 커밋 후 시장별로 빌더를 직렬 실행한다.
  지문은 실제 계산에 쓰는 일봉 쿼리 전체에서 구한다. 현재 지문과 같으면 계산·게시를 생략하고,
  이전 지문이 돌아오면 기존 결과를 `sector_strength_daily_publications`에 다시 게시한다.
  PIT 조회는 `published_at < cutoff`와 `session_date <= settled_through`를 함께 만족하는
  게시 중 세션일·게시 시각·게시 ID 내림차순 첫 행을 사용한다. 보드는 시장별 최신 게시를 읽는다.
  해당 행이 없으면 로그를 남기고 라이브 계산으로 돌아간다. 라이브 계산에서 각 일봉은 **정산 시각**(KR 20:00 KST, US 그 UTC 날짜의
  XNYS 정규장 마감)과 저장 시각(`ingested_at`)이 모두 컷오프보다 엄격히 앞서야
  쓰인다. 정산 경계는 SQL에서 먼저 적용한다 — 컷오프보다 엄격히 앞서 정산된 마지막
  세션일(`settled_through`)을 바인딩해 그보다 늦은 세션 행이 조정 종가 판정
  (`bool_and(adj_close ...)`)과 300행 상한에 닿지 않게 하고, 파이썬 후처리가 봉별
  수신 시각까지 다시 확인한다. 정산일을 해석할 수 없으면(달력 미상) 읽지 않고
  `source_state="unavailable"`·`source_reason="session_calendar_unavailable"`이다.
  값은 `symbol_sectors.source_key` 매핑으로 종목에 붙고, 시장이 커버리지
  게이트(국내 60%, 미국 75% 매핑과 3개 이상 섹터)를 통과하지 못하면 값이 없다
  (추측하지 않는다). 그때 `factor_validation`의 `source_state`는 `unavailable`이고
  `source_reason`에 게이트 사유가 남는다. 저장 스냅샷은 계산 시점의 섹터 매핑을
  보존하고, 라이브 폴백은 현재 매핑을 쓴다. 뷰의 마지막 정산 시각이 컷오프보다 7일 넘게 앞서면 값을 붙이지 않고
  모든 행이 `stale`이다(hk 7900). 달력 미상(`session_calendar_unavailable`)은
  `time_unproven`, 그 밖의 게이트와 매핑 없는 종목은 `not_collected`다.
  (hk 8687) 저장 행이 없을 때 PIT 라이브 폴백은 정산 세션·최근 7일 봉의 최대 `ingested_at`·개정 로그 최대 id·섹터 매핑 지문이 직전 계산과 같으면 직전 스냅샷을 프로세스 내에서 최대 1시간 재사용하고(시장별 1건, 직전보다 이른 컷오프는 직접 계산) 메인 쿼리는 외부 `ORDER BY` 없이 읽지만 값·사유·`source_state`는 달라지지 않는다.
- **`event_direction`** (KR·US, 가중치 1 → 0.5, buy +1·sell −1; hk 7900에서
  `toss_ai_direction` 슬롯 이름을 바꾸고 배선): 아래 hk 7859 절의
  `event_direction(session, symbols, market, cutoff)`를 그대로 읽는다. 값은 +1·−1,
  명시적 중립은 **쓰이는 값 0**이고, 결측(`MISSING`)은 `not_collected`이며 0으로
  채우지 않는다. 행의 `provisional_factors.event_direction.source`는 닫힌 라벨
  `toss_ai`·`analyst_action`(Benzinga 등급·Naver 목표가)·`earnings_result`이고,
  관측의 `source`는 원 소스와 사건 참조(`benzinga:analyst_rating:evt-…`)다. 회차
  증거의 `first_stored_session_reason`은 여러 저장소의 합성이라 `not_tracked`다.
- **`intraday_move`** (KR·US·upbit, 가중치 1 → 0.5, buy +1·sell −1, hk 7912): 값은
  `(P_now / P_ref) − 1`의 정확한 Decimal이고, `P_now`는 컷오프까지 **닫힌** 1분 봉의
  최신 체결 종가, `P_ref`는 직전 정산 종가다. 일봉만 쓰던 점수가 세션 안에서 새
  분봉이 들어올 때 움직이게 하는 요인이다(hk 7911의 분봉 추종 재구성).
  - **읽는 표**: `public.kr_candles_1m`·`public.us_candles_1m`·
    `public.crypto_candles_1m`뿐이다. `batch_id`가 backfill/promote 인 행은 최초
    수신이 아니므로 버린다.
  - **닫힘·수용**: `bar_start + 1분 + 10초 <= cutoff`이고 최초 수신
    (`retrieved_at`, 크립토는 `coalesce(source_event_at, ingested_at)`, KRX 단일가
    정정은 `revised_at`)이 컷오프보다 엄격히 앞서야 한다. 정정이 컷오프 뒤에
    저장됐으면 원본 값을 쓴다(hk 7624의 `known_at` 규칙). 거래량 0 봉은 체결이
    아니라 carry 라서 건너뛰고, 15분보다 오래된 봉은 읽지 않는다.
  - **venue (KR)**: 컷오프가 든 세션의 venue다 — `session_segment_of`가 KRX
    창(정규 09:00–15:30, 애프터 16:00–20:00)을 먼저 보므로 겹치는 09:00–15:20은
    KRX, 15:40–20:00·08:00–08:50은 NXT다. 세션 밖(08:50–09:00·15:30–15:40 등)이거나
    비거래일이면 행을 읽지 않고 전 종목 `stale`이다.
  - **venue (US)**: 저장 표지는 KIS 창(`us_pre`/`us_regular`/`us_post`)에서 정하고,
    그 창 안에서는 `US_DAY` 표지도 함께 받는다(데이마켓 봉은 달력이 있으면 US_DAY로
    저장된다 — hk 6322). KIS 창 밖에서는 `US_DAY` 표지만 읽는다. 🔴 상장 거래소는
    컷오프 시점에 증명된 행(`us_symbol_universe`가 `is_active`이고
    `created_at < cutoff`·`updated_at < cutoff`)에서만 온다: 증명된 거래소의 행이
    먼저이고, 같은 심볼의 다른 거래소 행이나 자동 등록 행은 섞지 않는다. 증명된
    상장이 없으면 데이마켓 venue(`TOSS_INTEGRATED`·`KIS_DAY`)만 답할 수 있다. 한
    시작 시각에 허용 venue가 여럿이면 상장 거래소 → `TOSS_INTEGRATED` → `KIS_DAY`
    순서이고 `source`는 `intraday_move:<venue>`다.
  - **P_ref (KR)**: 기준 세션은 **달력이 정한다** — 컷오프의 KST 날짜보다 엄격히
    앞선 마지막 XKRX 세션이고, 달력이 답하지 못하면 기준이 없다(`not_collected`).
    보이는 행에서 세션을 추론하지 않으므로 목요일 봉 하나만 있을 때 금요일 기준을
    목요일로 늘리지 않는다. 그 세션의 `krx_official_daily` 행이 컷오프 이전에
    수신됐으면 그 종가, 아니면 같은 세션의 정산된 `public.kr_candles_1d` KRX 봉이다
    (정산 = `event_at`·최초 관측이 모두 컷오프 이전; 컷오프 뒤 재작성은 기존 일봉
    PIT 재생으로 revision 이전 판본을 복원한다). 🔴 컷오프 당일 세션의 봉은 어떤
    경우에도 P_ref가 아니다(hk 6245/hk 7624). US는 컷오프 아래 마지막 정산 정규장
    종가, upbit는 마지막으로 끝난 UTC 일봉 종가다. P_ref가 없으면 `not_collected`다.
  - **upbit 가용성**: `greatest(retrieved_at, coalesce(source_event_at,
    ingested_at)) < cutoff`다 — 페이지를 나중에 받아 쓴 봉은 컷오프 시점에 없었으므로
    `time_unproven`이고, 15분 stale 판정도 그 값을 쓴다(늦게 쓴 봉을 stale로 오인하지
    않는다).
  - **사유**: 세션 안에서 닫힌 체결 봉이 오늘 없으면 `not_collected`, 닫힌 봉이
    있지만 어느 것도 컷오프 이전에 수용되지 않았으면 `time_unproven`, 15분 창 밖의
    체결 봉이 **컷오프 이전에 수신되어** 있으면 `stale`이다. 그래서 컷오프 뒤에
    처음 저장된 봉은 수집 증거가 아니다 — 과거 컷오프를 다시 계산할 때 첫 봉을
    늦게 받은 종목이 `stale`(수집은 되는데 창 안에 없음)로 오인되지 않고
    `not_collected`다. Binance는 이 레포에 분봉 표가 없어 `not_applicable`이다.
  - `first_stored_session`은 그 시장 분봉 표가 컷오프 이전 수신으로 저장한 첫
    세션이다 — **시장 전체** 기준이고 같은 최초 수신 규칙을 쓴다. 보드 후보가
    바뀌어도 움직이지 않으며 `backfill`·`promote-` 행은 시작이 아니다(hk 7858의
    검증 기준).
- **장중 투자자 수급 (hk 8116)**: KR의 `intraday_investor_flow`는
  `research.toss_investor_ranking_snapshots`와 순위 행을 읽는다. 컷오프 KST
  날짜에 속하며 `ranked_at`과 `first_received_at`이 둘 다 컷오프보다 이른
  최신 스냅샷을 외국인·기관의 매수·매도별로 각각 고른다. 네 목록이 모두 있고
  각 투자자의 한 방향에만 종목이 한 번 나온 경우, 매수는 양수, 매도는 음수로
  두 순거래대금을 합한다. Toss 금액은 총거래대금이 아닌 방향별 순액이다.
  한 투자자가 양쪽 목록에 없거나 중복·상충하면 그 순액은 미상이다. 컷오프에
  늦은 결정 후보는 `time_unproven`, 당일 목록이 불완전하고 과거 적격 목록에만
  근거가 있으면 `stale`, 그 밖의 누락은 `not_collected`다. KR 밖은
  `not_applicable`이다. 사용 행의 `provisional`은 기여한 순위 행의 스냅샷
  플래그 중 하나라도 참이면 참이다. 요인 자체는 정책 가중치 0.5를 적용하며
  준비도 분모는 검증된 요인으로 계산한다. 첫 저장 세션은 후보와 무관하게
  두 시각이 컷오프보다 이른 외국인·기관 스냅샷 중 가장 이른 KST 날짜다.
- **`chart_pattern` (hk 9081)**: KR·US·Upbit·Binance에서 잠정 가중치 1 → 0.5,
  buy +1·sell −1을 적용한다. 종목별로 `first_captured_at`과 barlab 실행의
  `computed_at`이 모두 컷오프보다 이른 최신 이벤트를 고른다. 실행 나이는 KR·US는
  거래 달력 기준 세 세션, 암호화폐는 72시간 이내다. 같은 시장·종류·방향·시간봉의
  컷오프 이전 최신 통계에서 표본이 100건 이상이고 넓은 손절 기준 기대 R이 양수일 때,
  상향은 기대 R 그대로, 하향은 음수로 반영한다. 기준 미달이거나 돌파 전 사각형·대칭
  삼각형의 방향 근거가 없으면 `not_collected`로 남긴다.
  행의 요인 출처는 `chart_pattern:<kind>`다. 같은 판정을 통과한 상향 종목은 매수 후보,
  하향 종목은 Binance 신규 숏 후보에 추가하며 `candidate_sources`에 출처를 기록한다.
  보유 종목의 후보 자격은 기존 소스로 결정한다. `factor_validation.first_stored_session`은
  컷오프 이전 첫 barlab 실행의 시장 현지 날짜(KR KST, US ET, 암호화폐 UTC)다.
- **원천별 회차 개수 (hk 8116)**: `factor_source_counts`는 `rsi_5m`,
  `sector_strength`, `event_direction`(Toss AI만), `intraday_investor_flow`별
  고유 후보 종목 수를 저장한다. `loaded`는 읽기 범위에 입력 행이 있는 후보,
  `usable_before_cutoff`는 원천 판정 후 값을 제공한 후보, `used`는 하나 이상의
  저장 보드 행에서 해당 값을 점수에 반영한 종목이다. 섹터는 기존 일봉 정착·저장
  필터가 적용된 읽기 범위로 센다. 수급은 선택된 당일 적격·시각 미증명 및 이전
  세션 목록으로 센다. 기존 회차는 다시 쓰지 않는다.
- **행별 판정 `provisional_factors` (hk 7900)**: 새 회차의 모든 보드 행은 정책의
  잠정 요인마다 하나의 판정을 저장한다 — `used`(값이 순위 검사를 통과해 잠정
  가중치로 들어감: `value`, `weight`(예: `"0.5"`), `source`, 라벨
  `"점수 반영 · 미검증"`) 또는 `unused`와 닫힌 사유 하나: `not_collected`(그 종목의
  소스 행이 없음, 소스 표 없음, 결정 행에 값 없음), `time_unproven`(결정 행의
  제공자·사건 시각이나 우리 최초 수신·저장 시각이 컷오프보다 앞섬을 증명할 수 없음,
  컷오프 이후 수신·개정 포함), `stale`(받아들일 수 있는 최신 값이 요인의 허용 나이보다
  오래됨), `not_applicable`(시장이나 보드가 그 요인을 쓰지 않음 — `cash_raising`
  보드는 모든 잠정 요인이 `not_applicable`). 사유는 읽기 경로가 종목별로 정한
  판정이 우선이고, 없으면 순위 계산의 사유를 닫힌 집합으로 옮긴다(오래된 값 →
  `stale`, 시각 미증명 → `time_unproven`, 그 밖 → `not_collected`). 과거 회차는
  다시 쓰지 않는다.
- **회차 기록**: `factor_validation`이 요인마다 `validation_state`, `source`,
  `source_state`(`wired`·`unavailable`·`not_collected`·`not_applicable`·
  `not_tracked`), `first_stored_session`(그 소스가 컷오프까지 저장한 첫 세션,
  없으면 null), `first_stored_session_reason`(`no_stored_session`·
  `source_not_collected`·`not_applicable`·`not_tracked`)과 **모든 항목에 있는**
  `source_reason`(사유가 없으면 null)을 남긴다. 적용 가능 여부는 **요인과 회차
  시장**이 정한다(`FACTOR_MARKETS`): 시장 범위 밖이면 `not_applicable`,
  소스가 있는데 증거가 없으면 `unavailable`·`source_reason="evidence_missing"`,
  `not_tracked`는 소스 자체가 없는 요인에만 쓴다. 후보가 0건인 회차도 읽기를
  건너뛰고 증거를 남기지 않는 대신 `wired`(또는 `not_collected`)와 그 소스의 첫
  저장 세션을 기록한다. `rsi_5m`의 첫 세션은
  컷오프 이전에 첫 수신된 KR 분봉의 최소 KST 날짜(`intraday_move`와 같은 시장 전체
  값, hk 8713)이고, `sector_strength`는 뷰가
  실제로 쓴 봉 중 가장 이른 세션이다. 기존 요인은 `not_tracked`다. 이 값을
  hk 7858이 20세션 검증의 기준으로 쓴다. 과거 회차는 소급하지 않는다.
- **계약**: `contracts/candidate-scoring/v1/openapi.yaml`의 `Factor`에 선택 필드
  `validation_state`가 있고, 이 필드가 없던 시절 회차는 null이다. `BoardRow`에는
  선택 필드 `provisional_factors`(요인 이름 → `ProvisionalFactor`: `state`·`reason`·
  `value`·`weight`·`source`·`label`)가 있고, hk 7900 전에 저장된 행은 null이다.
  HTTP v1의 기존 필드·의미는 그대로다(호환 확장).

#### 후보 순위 HTTP v1 읽기 계약 (hk 7567)

`contracts/candidate-scoring/v1/openapi.yaml`과 합성 예제가 서버 간 응답 계약이다.
세 GET 경로의 공통 접두사는 `/trading/api/candidate-scoring/runs`다.
`CANDIDATE_SCORING_ENABLED`가 꺼져 있으면 DB 접근 전에 404를 반환한다.
`X-Candidate-Scoring-Read-Token` 헤더가 없거나 서버 토큰이 미설정이면 403,
헤더 값이 설정된 토큰과 다르면 401이다. 세션 쿠키는 권한을 부여하지 않는다.
성공 응답은 `Cache-Control: no-store`를 붙인다. 각 요청은 8초 statement
timeout을 적용한 `REPEATABLE READ READ ONLY` 트랜잭션에서 조회한다.
DB 읽기 오류는 세부 내용 없이 503으로 반환한다.

- `/runs?market=kr&limit=20&offset=0`은 시장별 회차를 컷오프, 저장 시각, ID
  내림차순으로 조회한다. 한 페이지는 최대 100건이다. 마지막 페이지에서
  `next_offset`은 null이다. 다음 페이지를 요청하기 전에 새 회차가 저장되면
  오프셋은 새 목록의 위치를 가리킨다. 회차마다 `run_id`, `market`, `venue`,
  `session`, `cutoff_at`, `stored_at`, `policy_version`, `board_counts`를 낸다.
  보드 개수에는 순위가 없는 저장 행도 포함한다.
- `/runs/{run_id}`는 회차 메타데이터와 `boards.buy`, `boards.sell`의 저장 행
  전부를 보드의 원래 순서로 낸다. `/runs/{run_id}/symbols/{symbol}`은 저장된
  표기와 정확히 일치하는 종목 행만 보드별로 낸다. 회차나 종목이 없으면 404다.
- hk 7551 호환 확장: `boards`에 `cash_raising`·`futures_close`·`futures_short`,
  `board_counts`에 같은 이름의 개수, 응답에 `board_states`, 행에
  `funding_priority`·`short_strength`를 더한다. 새 필드는 필수가 아니며 정책 v4
  이전에 저장된 회차에서는 null이다(빈 목록이나 0이 아니다). 기존 필드의
  의미는 v4에서 `sell`이 확인된 비주차 보유 종목만 담는다는 점 외에 바뀌지 않는다.
- 종목 상세는 같은 종목·상품의 hk 7464 저장 계획 중 관측, 커밋, 배치 컷오프와
  데이터 컷오프가 회차 컷오프 이하인 최신 행을 관측 시각, 플랜 버전 내림차순으로
  고른다. 커밋 시각은 PostgreSQL의 `pg_xact_commit_timestamp(level_plans.xmin)`
  으로 확인한다. 추적이 꺼져 있거나 시각이 보존되지 않은 행은 컷오프까지 저장된
  것으로 인정하지 않는다. 증명된 계획이 없으면
  `level_plan=null`, `level_plan_reason=no_plan_proven_at_cutoff`이다.
  플랜 테이블이 없으면 `source_unavailable`이다. NXT 회차는 `kr_nxt`를 읽는다.
  Binance USD-M 회차의 사유는 `plan_product_unsupported`다. hk 7464의
  Binance 계획은 현물이다. 역사적 계획의 `valid_until`을 보존한다.
- **`derived_level_plan` (hk 7906·8541, 호환 확장)**: 회차 상세와 종목 상세의 **모든 보드 행**에
  추가 필드가 붙는다. `derived_level_plan`은 그 **행에 대한** 계획이다: `inputs.scoring_run_id`가
  이 회차인 계획 중 같은 종목·같은 편(`side`)의 계획을 관측 시각·플랜 버전 내림차순으로 고른다.
  - `buy` 행은 매수 측 계획(`side=buy`; v2 이전 행은 `side`가 없어 `buy`로 본다)을 받는다. 계획이
    `inputs.scoring_row_kind`를 저장했고 행에 `row_kind`가 있으면 둘이 같아야 한다(hk 8079).
    **(hk 8594)** 계획은 자신이 만들어진 행을 `scoring_board`·`scoring_row_kind`로 싣고, 그 (보드, 행 종류)와
    맞는 행에만 붙는다: 계획의 `scoring_board`가 있으면 행의 보드와 같아야 하고, `scoring_row_kind`가 없는
    계획은 `new_entry` 계획으로 보아 `new_entry` 행에만 붙는다. 행에 `row_kind`가 없으면(행 종류 이전에
    저장된 회차, 매도 보드) 같은 편의 어느 계획이든 받는다.
  - `sell` 행은 `side='reduce'` 계획(감축 또는 장기 보유 행, hk 8024)만 받는다. 없으면 `null` +
    `no_reduce_plan`이다. **매수 계획을 대신 붙이지 않는다** — 감축 보유 종목의 매도 행에 매수
    계획의 목표가·수량을 매도 계획처럼 보여 주던 버그(hk 8541)가 이것이다.
  - `cash_raising`·`futures_close`·`futures_short` 행은 계획 생산자가 없으므로 항상 `null` +
    `not_applicable_board`다.
  - 종목·편의 계획은 있지만 어느 것도 이 행(보드·행 종류)에서 만들어지지 않았으면 `null` +
    `no_plan_for_row`다(hk 8594; 예: `add_on` 행에 `new_entry` 계획뿐). `row_kind_mismatch`는 enum에
    남지만 더 이상 내지 않는다. 기존 사유(`no_plan_for_run`·`no_reduce_plan`·`not_applicable_board`·
    `plan_product_unsupported`·`source_unavailable`)는 그대로다.

  계획은 `scoring_run_id`·`derived_after_cutoff: true`에 더해 v2 읽기 투영(hk 8002/8003/8024)을
  싣는다: `plan_id`, `plan_version`, `batch_id`, `side`, `horizon`, `row_kind`
  (`inputs.scoring_row_kind`, 없으면 null), `account_type`(저장된 v2 열 `live|mock|demo|shadow`,
  v2 이전 행은 null), `scoring_board`(`inputs.scoring_board`)·`scoring_row_kind`(`inputs.scoring_row_kind`,
  `row_kind`와 같은 값)(둘 다 기록이 없으면 null, hk 8594), `trigger`(`kind`·`params`), `order_price`(`method`·
  `lower_bound`·`upper_bound`·`params`), 감축·보유 행의 `held`(`HeldBasis`)와 `long_horizon`
  (`judgement`·`thesis_state`·`next_review_date`). 기존 v1 필드와 그 값은 그대로이고(십진 문자열
  포함) 새 키만 더해진다. 회차 **뒤에** 만든 계획이므로 시점 증거가 아니다. 계획 표가 없으면
  `source_unavailable`, Binance 회차는 `plan_product_unsupported`가 모든 행의 사유다. 위의 점시점
  `level_plan`과 그 규칙은 바뀌지 않는다(컷오프 뒤 계획은 계속 `no_plan_proven_at_cutoff`).
  `/runs/{id}`와 `/runs/{id}/symbols/{symbol}`은 같은 (보드, 행)에 같은 계획을 낸다.
  계약 `contracts/candidate-scoring/v1/openapi.yaml`의 `BoardRow`·`DerivedLevelPlan`과 예제가
  같은 모양이고, 사유 enum에 `no_reduce_plan`·`not_applicable_board`·`row_kind_mismatch`가 더해졌다.
- **매수 보드 행 종류 `row_kind` (hk 8079, 호환 확장)**: 매수 보드 행은 선택 필드 `row_kind`(`new_entry` | `add_on`)를 싣는다(신규 회차의 신규 진입 행은 `new_entry`). `new_entry`는 신규 진입 순위 행, `add_on`은 이미 보유한 종목의 추가 매수 행이다(`add_on_evidence` 동반). 이 키가 없던 시절에 저장된 회차와 매도 보드 행에는 키가 없다(`null`과 같다, `add_on_evidence`와 같은 규칙). 기존 필드와 의미는 바뀌지 않았다.
  같은 종목이 매수 보드에 신규 진입 행과 추가 매수 행을 모두 가지면 레벨 플랜은 그 종목에 **한 개**만 만든다. 순위가 있는 신규 진입 행이 우선이며, 순위 있는 신규 진입 행이 없을 때만 추가 매수 행을 쓴다. 선택된 행의 종류는 플랜 `inputs.scoring_row_kind`에 기록된다(이 키는 행 종류가 저장된 회차에서만 생긴다). 이 선택 규칙은 `level-plan-v1` 규칙 자체를 바꾸지 않는다.
- 가격·금액·수량·관측 값은 정확한 십진 문자열이다. 점수와 백분위는 십진수로
  정확히 표현할 수 있으면 십진 문자열로, 순환소수는 저장된 정확한 분수 문자열로
  낸다. 준비도는 저장된 수치의 문자열 표현이다. 미상 점수·준비도·대기 뉴스·요인은
  null과 해당 사유를 보존한다. 구형 회차에 사유가 없으면 `not_recorded`를 쓴다.
  보드에 해당하지 않는 반대 방향 점수는 null이다.

**보드 표시 메타데이터 (hk 7673)**. HTTP v1 보드 행과 종목 상세의
`name`은 읽기 트랜잭션에서 현재 종목 마스터를 조회한다. 국내·Upbit는 한국어,
미국은 영문 우선, Binance USD-M은 상품의 기초 자산이다. 과거 회차에도 제공하며
이름을 찾을 수 없으면 `name_reason=name_unknown`이다.
회차의 `price_basis_at`은 모든 보드에서 채택된 가격 요인의 가장 늦은 봉 시각이고
`price_basis=latest_price_factor_bar`를 붙인다. 해당 값이 없으면 새 회차는
`no_used_price_factors`, 이전 회차는 `not_recorded`를 표시한다.
요인의 `usage`는 관측이 채택되면 `used`, 기존 유효 기간을 벗어난 관측이
확인되면 `present_but_stale`, 그 밖의 미채택은 `missing`이다. 시장 적용 요인은
채택된 경우 준비도 분자에 포함된다. 기존 요인 사유와 점수 규칙은 유지한다.
사용 상태를 저장하기 전 회차는 `usage=null`, `usage_reason=not_recorded`이다.
Binance 청산 보드는 완전한 빈 포지션 스냅샷이 확인된 경우에만
`no_positions`다. hk 7850의 USD-M 포지션 원천(P4 live pilot 계좌의
positionRisk 전수 읽기)이 그 빈 스냅샷을 제공한다. 읽기가 없거나
불완전·stale이면 `position_snapshot_unavailable`·stale로 보류한다.

### 후보 최초 감지 기록 (hk 7545)

수동 CLI `python -m scripts.candidate_early_detection detect --market kr`는
hk 7457의 비어 있지 않은 매수·매도 점수를 각각 `scored_buy_v1`,
`scored_sell_v1` 규칙으로 기록할 수 있는지 미리 보여 준다. 주식은 정규장,
암호화폐는 UTC 일자에 한정한다. `--apply`에서만 시장별 실행을 직렬화하고
현재 컷오프를 잡은 뒤 시장·세션일·종목·규칙당 최초 한 건을 추가한다.
감지 행에는 점수, 정책 요인·가중치, 점수 산정에 쓴 입력, 분봉 요인과
가격 증거가 들어간다. 기존 점수 정책의 가중치는 유지된다. 새 버전의 설정에
`common_preferred_comovement` 또는 `traded_value_acceleration`을 추가하면
기존 scorer의 `build`와 감지 CLI 둘 다 이 요인을 채점할 수 있다.

동반 움직임은 감지 컷오프 전에 관측된 `kr_symbol_universe`의 동일 거래소
보통주·우선주를 이름 규칙으로 연결하여 기본 5분의 종가 변화 방향을 비교한다.
거래대금 가속은 최근 마감 1분 거래대금을 그 봉을 제외한 당일 누적 분당
평균으로 나눈다. 필요한 분봉·거래대금 또는 페어의 관측이 없으면 미상으로
남긴다. 국내 연구 분봉의 거래대금은 검증된 봉 단위 값만 쓴다.

주식 가격은 감지 전 30초 이내 동일 정규 세션의 `quotes:toss` 체결·호가
스트림을 읽는다. 서버가 발급한 Redis 스트림 ID의 밀리초가 수신 시각이며
각 가격의 프레임 시각도 저장한다. 매수 수익률 기준은 매도호가, 매도 기준은
매수호가이며 해당 호가가 없으면 최근 체결가를 쓴다. 입증된 가격이 없으면
값을 비우고 사유를 남긴다. Upbit은 감지 전에 저장된 30초 이내
hk 7356 매수·매도 호가와 각 호가의 수신 시각 및 Upbit 조회 시각, 최초 요청 수신 시각을
가진 REST 분봉을 사용한다. Binance USD-M의 호가·체결·분봉은 이 경로에서
미상이다.

`label --market kr --day YYYY-MM-DD`는 30분·60분·세션 라벨을 독립적으로
미리 보고 `--apply`에서만 추가한다. 정규장 경계에서 자른다.
감지 또는 종료 시각이 분 중간이면 경계 봉이 모두 마감될 때까지 기다린다.
부분 봉의 고가·저가가 구간 안에 있었는지 입증할 수 없으면 정확한 수익률은
비우고 완전한 봉과 부분 봉이 정하는 상·하한을 남긴다. 원본 최초 수신과
적용한 정정 시각이 라벨 시각 이하여야 한다. KRX 종가는 확인된 15:30 단일가 정정 봉을 사용한다. 해당 단일가를 포함하는
라벨은 정정 수집 창이 끝나는 세션 종료 30분 뒤부터 추가할 수 있다.
전일 종가 대비 +5%의 첫 도달은 세션 시작부터 빠짐없이 확인된 첫 고가
조건 충족 봉으로 계산한다. 분봉 시작부터 종료까지를 도달 시각 범위로
보존하고 리드타임의 범위와 봉 종료 기준 추정치를 함께 표시한다. KRX 종가 단일가 시각은
세션 종료 시각이다. 필요한 분봉이 빠지면 라벨은 수집 가능 시각부터 5일간
대기한다. 그때까지 자료가 들어오지 않으면 라벨에 누락 사유를 남긴다.

`report --market kr --day YYYY-MM-DD`는 일별 감지와 라벨, +5% 도달까지의
부호 있는 초 단위 리드타임 범위를 읽기 전용으로 반환한다. Dagu 파일은
등록하지 않은 수동 실행용 복사본이다.

### 후보 점수 가격·이벤트 팔 비교 (hk 7590)

수동 CLI `python -m scripts.candidate_arm_comparison --market kr --from <ISO+offset> --to <ISO+offset> --out <파일> [--source runs|detections|both] [--include-trades]`는
저장된 hk 7457 점수 회차와 hk 7545 최초 감지 기록을 읽어 hk 7360과 같은 세 팔을 비교하고 JSON 보고서 파일 하나를 쓴다.
규칙 정본은 순수 모듈 `app/services/candidate_scoring/arm_rules.py`이며 `RULE_SHA256`이 숫자를 고정하고 보고서에 함께 남는다.
읽기는 `app/services/candidate_scoring/arm_comparison.py`이며 하나의 `REPEATABLE READ READ ONLY` 트랜잭션(60초 statement timeout)
안의 SELECT와 `quotes:toss` XRANGE뿐이다. 🔴 저장된 점수·감지·라벨 행을 쓰거나 고치지 않고, 주문·승인·원장 모듈을 import하지 않으며,
스케줄 등록은 없다.

- **팔**: 저장된 행의 가격 요인 백분위(momentum·distance_to_support·rsi·volatility·turnover 필수, 장중 가격 요인은 있으면 포함)를
  저장된 규칙 가중치로 평균한 가격 점수를 이 보고서에서만 만든다. A = 가격 점수 ≥ 4/5, B = A 이면서 결정 시각에 쓸 수 있는
  비가격 입력(공시·뉴스·실적·거래소 공지)이 하나 이상, C = 같은 결정 묶음(점수 회차의 한 방향, 또는 같은 감지 시각의 한 방향)에서
  가격 점수 상위 k개(k = 그 묶음의 B 진입 수, 동점은 종목 코드 순). 저장된 제외 사유가 있는 행은 어느 팔에도 들어가지 않는다.
- **비가격 입력**: 매번 원천 표(`market_events`+`market_event_revisions`, `symbol_news_relevance`+`news_articles`)를 다시 읽어 입력마다
  원천 ID, 발행 시각, 최초 수신 시각, 개정 시각을 남긴다. 시장 이벤트는 결정 시각에 알 수 있던 판본만 쓴다: retro/v1
  `symbol_event_versions.resolve_version`(개정 로그가 있는 원천은 결정 시각 이전 마지막 판본, DART는 마지막 행 쓰기가 결정 뒤면
  `rewritten_after_cutoff`로 접수 시각을 쓰지 않고, 나중에 심볼이 채워진 행은 연결이 증명되지 않는다). Benzinga 실적은 결정 시각의 판본이
  `released`일 때만 입력이며 예정·잠정 일정은 입력이 아니다. 창은 (직전 정규장 종가, 결정 시각], 암호화폐는 24시간이다. 입력 상태는
  `usable`·`received_after_decision`·`receipt_unknown`·`release_time_unknown`·`revised_after_decision`·`version_unproven`·
  `relevance_unknown`(대기 또는 결정 뒤 판정)·`not_relevant`이며, `--include-trades` 보고는 창 안의 모든 입력을 상태와 함께 싣는다.
  종목 상태는 `found`·`late`·`relevance_unknown`·`revised_after_decision`·`version_unproven`·`release_time_unknown`·`not_collected`·
  `checked_none_found`이며 🔴 `checked_none_found`는 시장의 모든 계열이 수집 파티션으로
  증명될 때만이다(KR 공시 = `dart` 파티션, US 실적 = `benzinga` 파티션, 결정일 파티션은 결정 전 30분 안에 끝나야 한다).
  뉴스·Upbit 공지·SEC는 파티션 증명이 없어 아무 행도 없으면 `not_collected`다. 결정 뒤에 받거나 고친 입력은 B를 열지 않는다.
- **매도 후보**: 결정 시각 이전에 관측·저장된 계좌 스냅샷(`review.account_value_snapshots`)에서 확인된 보유만 대상이다.
  불완전 사유가 있거나 7일보다 오래되면 `holdings_unconfirmed`/`holdings_stale`, 보유에 없으면 `not_held`로 진입하지 않는다.
  매도 수량은 고정 명목 수량과 확인된 보유 수량 중 작은 값이다.
- **체결**: 봉이 가격에 닿은 것은 체결이 아니다. 매수는 결정 뒤 다음 매도호가, 매도·청산은 다음 매수호가이며, 60초 안의 호가가
  고정 명목(KR·Upbit 1,000,000 KRW, US 1,000 USD, Binance 1,000 USDT; 주식은 정수 주)을 덮는 크기를 보여야 한다.
  KR·US는 `quotes:toss`의 정규장 호가 틱(프레임 시각과 스트림 수신 시각 모두 기준 시각 이후, 스트림 머리와 창을 한 MULTI/EXEC로 읽어
  머리가 기준 시각 뒤면 `quote_history_unavailable`), Upbit는 저장된 hk 7356 호가를 10·25bp 대역 끝 가격과 수량 하한(매도호가 깊이/대역 상한,
  매수호가 깊이/최우선 매수호가)으로 쓰며 필요한 수량을 덮는 가장 좁은 대역에서 체결한다. Binance는 호가 원천이 없다. 호가가 없거나 스트림이 그 시각까지 남아 있지 않거나 크기가
  없으면 `fill_unknown`, 크기가 모자라면 `unfilled`다. 진입 결과는 `filled`·`unsupported_session`(정규장·연속 외 회차)·
  `permission_refused`(저장된 권한 사실이 없어 CLI는 아직 `not_recorded`로 두고 내지 않는다)·`zero_funds`(결정 시각 스냅샷 현금이 0)·`fill_unknown`·`unfilled`로 따로 센다. 현금을 모르면 zero가 아니다.
- **청산·비용**: 모든 팔이 같은 일정이다. 감지는 30분·60분·세션(장 마감 15분 전), 점수 회차는 KR·US 1·5세션 뒤 마감 15분 전,
  암호화폐 1·3일 뒤. 세션 끝을 넘는 지평은 `window_crosses_session_end`, 아직 오지 않은 지평은 `pending`이다. 비용은 왕복
  KR 25·US 10·Upbit 15·Binance 25bp이며 체결마다 절반을 낸다. 매도 거래의 손익은 확인된 보유를 지금 매수호가에 판 것과 지평까지
  들고 있다가 판 것의 차이다.
- **보고**: (원천, 시장, 세션, 방향, 지평, 팔)마다 시도 수, 진입·지평 결과 수, 표본 수(측정된 거래), 비용 뒤 순손익, 최대 낙폭
  (실제 청산 호가 시각 순 누적 손익), 승률, 그리고 B·C의 `losses_avoided`·`gains_missed`(A가 측정한 거래 중 그 팔이 건너뛴 거래의
  손실·이익). 어느 팔이든 거래한 층에는 세 팔 모두 행이 있고, 거래가 없는 팔은 시도 0으로 나온다. `--limit`은 결정 묶음(한 회차 또는
  한 감지 시각)을 자르지 않으며, 잘리면 `truncated`와 소스별 `coverage.effective_end`(제외 경계)를 남긴다.
  금액은 시장 통화의 정확한 십진 문자열이다. 측정되지 않은 거래는 손익이 없으며 0으로 세지 않는다.
- **한계**: `quotes:toss`는 MAXLEN으로 잘리는 Redis 스트림이라 오래된 결정은 `quote_history_unavailable`로 체결을 알 수 없다.
  호가 장기 저장은 별도 결정이다. 같은 종목의 여러 회차는 겹치는 거래로 따로 센다.
- **테스트**: `tests/services/candidate_scoring/test_arm_rules.py`, `test_arm_comparison.py`(DB 없음), `test_arm_comparison_db.py`(CI).

### KIS 실시간 예상체결 관측 (hk 7543)

`research.kr_auction_observations`는 KRX 개장·마감 동시호가의 예상체결가가
언제 관측 가능했는지 재현하는 추가 전용 시세 표다. `at_app`은 SELECT,
`at_marketdata_writer`는 SELECT·INSERT 권한을 갖는다. 문장 단위 ALWAYS
트리거는 UPDATE·DELETE·TRUNCATE를 거부한다. 데이터가 있으면 downgrade를
거부한다. 열·키 정본은 [market-data v1 snapshot](../../contracts/market-data/v1/tables.json)이다.

KIS [공식 WebSocket 고정 샘플](https://github.com/koreainvestment/open-trading-api/blob/f098dc73cd418042d74f3c09c8dc6b80ee50f6a0/examples_user/domestic_stock/domestic_stock_functions_ws.py#L616-L892)의
`exp_ccnl_krx` (H0STANC0), `exp_ccnl_nxt` (H0NXANC0),
`exp_ccnl_total` (H0UNANC0) 응답 필드를 기준으로 한다. 필드 이름은 세 TR이
같지만 저장 가능한 것은 검증된 두 쌍(H0STANC0/KRX, H0NXANC0/NXT)뿐이다.
아래 이름은 대문자로 표기했으며 KRX 샘플의 식별자는 소문자다.

| 저장 필드 | 세 TR의 필드 또는 출처 |
| --- | --- |
| `symbol` | `MKSC_SHRN_ISCD`, 6자리 단축코드 |
| `provider_time_raw` | `STCK_CNTG_HOUR` 원문 |
| `provider_time_utc` | 유효하고 같은 메시지의 `BSOP_DATE`와 `STCK_CNTG_HOUR`로 KST 시점을 확정할 수 있을 때 UTC |
| `expected_price` | `STCK_PRPR` |
| `expected_qty` | 후보 `CNTG_VOL`. 예상수량 의미는 샘플만으로 미검증. `ACML_VOL`은 누적 수량 |
| `expected_change_pct` | `PRDY_CTRT`, 전일 종가 대비 등락률. 해당 TR의 부호 인코딩이 불명확하면 NULL |
| `best_bid_price`, `best_ask_price` | `BIDP1`, `ASKP1` |
| `best_bid_qty`, `best_ask_qty` | `BIDP_RSQN1`, `ASKP_RSQN1` |
| `venue`, `tr_id` | H0STANC0 → KRX, H0NXANC0 → NXT. H0UNANC0의 거래소 판별은 미검증이므로 별도 근거가 생길 때까지 보류하며, 테이블 CHECK가 그 두 쌍만 허용한다(추측 venue를 영구히 쓸 수 없게 한다) |

숫자는 문자열에서 exact decimal로 읽는다. 값이 빠졌거나 형식·필드 의미가
검증되지 않으면 해당 열은 NULL, `field_reasons`에 열 이름과 사유를 둔다
(예: `provider_date_missing`, `invalid_provider_time`, `unverified_semantics`).
실제 0의 의미가 확인된 값은 0으로 보존한다. 날짜 없는 시각에는 수신 날짜를
붙여 provider timestamp를 만들지 않는다.

`session_date`는 원 수집 이벤트의 KST 거래 날짜다. 유효한 거래 날짜가 없으면
원 수신 시점의 KST 날짜를 사용한다. `phase`는 검증된 개장·마감 동시호가
(`open_auction`, `close_auction`) 또는 `other`다. 재생 시 원 거래 날짜와
phase를 유지한다. `frame_sha256`은 여러 레코드가 묶인 WebSocket 메시지에서
분리한 개별 레코드의 KIS 원문 바이트 SHA-256 소문자 hex다. 전송 헤더나 배치·수신
메타데이터는 해시에 넣지 않는다. INSERT는
`ON CONFLICT (symbol, session_date, phase, venue, tr_id, frame_sha256) DO NOTHING`을
사용한다. 같은 초의 다른 레코드는 보존한다. 같은 재생 키는 0행을 추가하며
최초 커밋의 `first_received_at`(수집기 UTC 시계), `batch_id`, 값을 유지한다.
`source`는 KIS로 고정한다.

`read_auction_observations(session, symbol, session_date, phase)`는 최초 수신
순의 시계열을 반환한다. `last_before_end`는 확인된 XKRX 정규장 개장 전
30분 또는 마감 전 10분 중 수신된 마지막 **`tr_id = 'H0STANC0'`인 KRX 행**이다 —
venue만으로는 자격이 서지 않는다(통합 피드의 거래소는 미검증이다). 시작 시각을 포함하고
종료 시각을 제외한다. provider UTC가 있으면 같은 창 안에 있어야 한다.
동일 수신 시각은 provider UTC와 레코드 키 정렬로 결정한다. `other`와 달력 미확인
날짜에는 시계열만 반환한다. [KRX 정규 동시호가 시간 안내](https://global.krx.co.kr/contents/GLB/06/0604/0604010100/GLB0604010100T3.jsp)

`at_marketdata_writer`가 없으면 마이그레이션은 hk 7488과 같은
`Market-data grants skipped: at_marketdata_writer is absent` 경고를 낸다. 그
replay는 hk 7488의 grant 집합에서 이 표를 제외하므로, 복구는
[docs/contracts/market-data-writer.md](../contracts/market-data-writer.md)의 절차대로
이 revision의 grant DO 블록까지 재생해야 한다.

수집기(hk 7544), NXT 시간외 연속 호가, 스케줄과 주문 연결은 별도 범위다.

### KR 세션 재생 — 정규장 종가·15:40 창·NXT 애프터와 호가 기준 체결 판정 (hk 7589, NXT 호가 테이프 hk 7639)

수동 CLI `uv run python -m scripts.kr_session_replay --date D [--symbols 000660,005930,000270]
[--decision-time 16:30] [--book-tape-dir DIR] [--out FILE] [--database-url-env DATABASE_URL]`는 저장된 데이터만 읽어 한 KR 세션
날짜를 종목별로 재구성하고 레벨 플랜 하나를 평가한다. 🔴 주문·원장·승인·브로커 모듈을 import 하지 않고
(정적 테스트) 모든 조회는 `REPEATABLE READ READ ONLY` 트랜잭션 하나(30초 제한)의 SELECT다. 기본은 드라이런으로
JSON 보고서를 표준 출력에만 쓰고, `--out` 은 새 파일 하나만 쓴다(기존 파일은 덮어쓰지 않고 종료 코드 2).
결정 시각이 미래면 거부한다. 스케줄러 등록 없음. 코드는 `app/services/kr_session_replay/`(`segments`·`evaluator`·
`fill_check`·`report` 순수, `reader` SELECT 전용, `book_tape` 파일 읽기 전용). 보고서 스키마는 `kr-session-replay/v2`다(hk 7639).

- **세션 재구성**(KST 봉 시작, 저장 venue `KRX`=KIS J, `NTX`=NX): ① `krx_regular_close` — KRX 15:30 단일가 봉,
  hk 6757 정정이 있으면 정정 종가, `krx_official_daily` 종가와 대조(`agree`/`disagree`/`one_source`). 정정 없는
  원래 봉만 있으면 `unrevised_auction_bar` 이고 확정이 아니다. ② `window_1540_1600` — 저장 표지가 `UNKNOWN` 인
  15:40–16:00 봉(두 venue 모두 15:40 부터)을 venue 와 KRX 공식 종가로 나눈다. 기준 종가는 `krx_official_daily`
  가 있으면 그것(정정과 달라도), 없으면 정정 종가, 둘 다 없으면 없다(`close_reference_basis`): KRX 봉은
  종가매매(`krx_closing_price_trade`), NTX 봉 중 기준과 다른 가격이 하나라도 있으면 종가매매일 수 없어
  `nxt_continuous`, 전부 기준과 같으면 `ambiguous_at_close_price`, 기준이 없으면 `unclassified_no_official_close`.
  저장 행의 표지는 바꾸지 않는다. ③ `nxt_after` — NTX 16:00–20:00 요약과 결정 시각 이후 요약. 행이 없는 분은
  `minutes_without_row` 로만 센다(무체결과 미수집을 구분하지 못한다).
- **결정 시각의 입력**(기본 16:30 KST): 일봉은 `public.kr_candles_1d` KRX 행의 결정 시각 값이다. 현재 값이
  결정 시각까지 쓰였으면(`ingested_at <= 결정`) 그대로, 뒤에 다시 쓰였으면 결정 이후 첫 `kr_candles_1d_revisions`
  행의 `prev_*` 값을 그 행의 `prev_ingested_at <= 결정`일 때만 쓴다(정산 확인처럼 같은 값이면 같은 값이 복원된다).
  증명하지 못하는 행과 쓰인 시각을 모르는 행은 빼고 센다. 복원 뒤 최근 80개를 쓴다. 오늘 KRX 정규장 봉은
  결정 시각까지 최초 수신(`retrieved_at`)된 분봉과, 결정 시각까지 저장된 경우에만 정정을 적용한 15:30 봉으로
  다시 만든다(hk 7624). 결정 전에 공식 일봉이 수신됐으면 공식 봉을 우선한다. 둘 다 모르면
  전일까지로 계획한다. 결정 이후 수신한 공식 봉·정정은 해당 결정의 입력을 바꾸지 않는다.
- **계획**: hk 7464 `build_plan`(`level-plan-v1`, 시장 `kr_nxt`)을 그대로 쓰고 만기는 재생일 20:00 KST 다.
  `nxt_eligible` 은 현재 값이다(결정 시점 값 아님, 보고서 `not_evaluated` 에 명시). 미상이면 `undeterminable`.
- **주문 창**: 계획 입력은 결정 시각에서 멈추고, 주문·호가·봉 닿음 증거는 NXT 애프터 창(결정 시각과 16:00 중
  늦은 쪽 ~ 20:00)에만 있다.
- **NXT 호가 테이프 (hk 7639)**: 2026-12-01부터 fillwire KIS 호가 테이프가 NXT 적격 대상의 NXT 호가(KIS TR
  `H0NXASP0`, venue `NXT`)를 08:00–08:50·15:40–20:00 KST에 파일로 기록한다(pi `/var/lib/fillwire-serve/kis-tape/kis-book/<UTC
  날짜>/kr.jsonl`, 지난 날은 `kr.jsonl.gz`, 한 줄 한 JSON). `--book-tape-dir` 를 주면 `book_tape` 가 그 파일을 읽기
  전용으로 읽는다. 한 KST 세션은 UTC 날짜 폴더 둘에 걸치므로 두 폴더를 읽고 `received_at` 의 KST 날짜로 거른다(같은
  폴더에 둘 다 있으면 `kr.jsonl` 을 읽는다). `raw` 필드 위치는 공식 샘플(open-trading-api f098dc73
  `examples_llm/domestic_stock/asking_price_nxt`)의 65열 그대로다 — 0 종목, 1 `BSOP_HOUR`(KST `HHMMSS`, 문자열로 보존),
  2 `HOUR_CLS_CODE`, 3–12 매도호가, 13–22 매수호가, 23–32 매도잔량, 33–42 매수잔량. 실제 피드는 레코드당 62열이고
  앞 45열(43·44 총매도·총매수잔량 포함)이 같다(2026-12-01 관측; 총잔량이 10단계 잔량 합과 일치). 열 수가 `건수×65` 도
  `건수×62` 도 아니거나 암호화 프레임·TR 불일치·종목 불일치·숫자 아닌 값인 줄은 닫힌 사유로 세고 버린다(위치를
  추측해 맞추지 않는다). fillwire hk 7646 이전에는 실제 NXT 프레임이 `kind: "frame_error"` 줄(raw 는 완전)로
  기록됐으므로 그 줄도 호가로 읽는다. 가격이 모두 0인 프레임(개장 전)은 호가가 아니다.
  KRX 줄은 테이프가 끝난 시각(`covered_until`, 모든 줄의 마지막 수신)을 정하는 데만 쓴다. `resync` 줄은 그 종목에
  적용되는 재연결 표지다(`symbol` 이 없으면 모든 종목).
  `--book-tape-dir` 가 없으면 테이프를 읽지 않고 모든 체결이 `undeterminable`(`book_tape_not_read`), 폴더에 파일이
  없으면 `no_book_tape_file` 이다. 결정 시각 이후에 받은 호가는 결정에 쓰지 않는다: 보고서의
  `nxt_book_at_decision` 은 결정 시각까지 받은 마지막 NXT 호가이고, 이후 호가는 체결 판정에만 쓴다.
- **호가의 유효 구간**: 한 호가는 받은 시각부터 같은 종목의 다음 호가까지 유효하다. 주문이 살아나는 시각의 호가는
  15:40 KST 이후 그 시각까지 받은 마지막 호가(standing)다. 다음 구간은 호가를 모른다: standing 이 없을 때 첫 호가
  전(`no_book_at_window_start`), 재연결 표지 앞 마지막 호가와 뒤 첫 호가 사이(`resync_gap_in_window`), 테이프 마지막 줄
  60초 뒤부터(`tape_ends_before_window_end`).
- **체결 판정 — 닫힌 세 결과**: 매수 지정가는 최우선 매도호가가 지정가 이하이고 지정가 이하 매도잔량 합이 주문 수량
  이상인 호가 하나에서만 `fillable` 이며 그 호가 시각(`book_time`, `book_received_at`)을 남긴다(매도 지정가는 매수호가로
  대칭). 창 전체에 모르는 구간 없이 호가가 있는데 한 번도 충분하지 않았으면 `not_fillable` 이고 가장 가까운 호가
  (`closest_book`, 사유 `price_never_within_limit` 또는 `size_short_within_limit`)를 남긴다. 창 안에 그 종목 NXT 호가가
  없거나(`no_nxt_book_in_window`) 모르는 구간이 있거나 실행 시각이 20:00 전(`session_not_closed`)이면
  `undeterminable` 이다. 🔴 `undeterminable` 은 미체결로 보고하지 않는다. 모르는 구간 뒤에야 충분한 호가가 나오면
  `fillable` 이되 `unobserved_before_fill=true`(그 전에 체결됐을 수 있어 체결 시각은 상한)이고 청산은
  `undeterminable`(`entry_time_unproven`)이다.
- **청산**: 진입 뒤 목표는 매도 지정가(목표 이상 매수잔량 합이 수량 이상인 호가 하나), 손절은 최우선 매수호가가
  손절 이하가 되면 표시 매수호가로 판다(잔량 부족이면 `partial`). 둘 다 없으면 20:00에 유효한 호가의 매수호가로
  판다(만기). 청산 전에 모르는 구간이 있으면 `undeterminable` 이다. 비용은 P2 비율(편당 수수료 0.015%, 매도 세금·
  수수료 0.20%, 편마다 1원 올림)이다. 🔴 봉이 가격에 닿은 것은 `bar_touch_not_fill` 증거일 뿐 체결이 아니다.
- **결과 어휘**: `unsupported_session`(거래일 아님·NXT 비적격) · `no_signal`(계획 watch) · `undeterminable` ·
  `not_fillable` · `partial`(손절·만기 청산의 표시 잔량 부족) · `executable`. 계좌를 읽지
  않으므로 `zero_funds`·`permission_refused` 는 추론하지 않으며, 결정 시각 보유를 읽지 않으므로 매도 후보는
  평가하지 않는다(재생 자신의 진입만 청산).
- **테스트**: `tests/services/kr_session_replay/`(2026-11-30 000660 합성 픽스처 — 16:31 NXT 봉 시가 1,238,000,
  19:39 1,245,000 도달, 19:58 종가 1,249,000 — 와 호가 기반 체결·비용·PIT·CLI·정적 경계), `test_book_tape.py`
  (문서화된 테이프 형식으로 만든 합성 줄: 체결 가능·가격 부족·잔량 부족·행 없음·재연결 공백·결정 뒤 수신 행). 실데이터 값은
  운영 리더로 CLI 를 돌려 확인한다.

### 후보 점수 빌드 시도 기록과 신선도 블록 (hk 8012)

2026-12-02 07:52 KST KR 점수 빌드가 실패했지만(hk 8010) 보드는 12-01 회차를 그대로 보였다. 실패한 빌드는
롤백되어 아무 흔적도 남기지 않았기 때문이다. 이제 모든 빌드 시도가 추가 전용 행을 남기고, 읽기가 그것을
회차 옆에 보여 준다. 🔴 기록은 증거이지 권한이 아니다: 기록 쓰기가 실패하거나 표가 없어도 빌드·커밋은 막히지 않고
막히면 안 된다(경고 로그만).

- **표** `review.candidate_scoring_attempts`(마이그레이션 `20261202_hk8012_attempts`, 추가형): `id`, `market`,
  `trigger_kind`(`schedule`|`change`), `cutoff_at`, `started_at`, `finished_at`, `outcome`(`stored`|`failed`),
  `failure_reason`(닫힌 `database_error`|`timeout`|`build_error`), `exception_class`(예외 클래스 이름만, 메시지 없음, 100자 이하),
  `run_id`(저장된 회차 FK). CHECK 가 `stored` ⇒ `run_id` 있음·실패 열 없음, `failed` ⇒ `run_id` 없음·사유와 클래스 있음을 강제한다.
  UPDATE·DELETE·TRUNCATE 는 모든 역할에 거부, `at_app` 은 조건부 SELECT·INSERT 만(하드룰 18), downgrade 는 행이 있으면 거부한다.
  어휘의 두 사본(코드 `attempts.py` 와 마이그레이션)은 테스트가 같은 값임을 고정한다.
- **쓰기** `app/services/candidate_scoring/attempts.py::build_and_commit`: `scripts.candidate_scoring build`(`schedule`)와
  팔로워(`change`)가 `build_run`+`commit` 대신 이것을 부른다. `stored` 행은 회차와 같은 트랜잭션(savepoint)에서 커밋되고,
  실패하면 롤백 뒤 새 트랜잭션에서 `failed` 행을 쓰고 원래 예외를 그대로 다시 올린다(팔로워 종료 동작 불변).
  🔴 한계: SIGKILL·OOM·프로세스 시간 초과로 죽은 빌드는 아무것도 남기지 않는다(시작 행을 먼저 쓰면 UPDATE 가 필요한데
  추가 전용이다). 스냅샷 고정·`detect_changes` 의 실패는 빌드 시도가 아니라서 기록하지 않는다.
- **입력 수신 시각** 회차 payload 의 `_receipt_digests.last_received_at`(`receipt_digests` 가 쓴다): 기존 30분 수신 창
  (`RECEIPT_OVERLAP`) 안에서 추적 종목 전체·모든 수신 소스의 가장 늦은 수신 시각이다. 창 안에 수신이 없으면 null 이고
  이 필드가 없던 시절 회차는 키 자체가 없다. 읽을 때 사유는 `no_receipt_in_window`(기록됨, 창 안에 없음) /
  `not_recorded`(옛 회차)다. 변경 감지 로직은 이 값을 읽지 않는다.
- **읽기 블록** `scoring_status`(`read_scoring_status(db, market)` 하나): `latest_run`(`run_id`·`session`·`cutoff_at`·`stored_at`·
  `price_basis_at`·`price_basis_reason`·`last_input_received_at`·`last_input_received_reason`), `latest_attempt`(결과 불문 최신),
  `latest_failed_attempt`, `attempts_reason`. 🔴 `latest_failed_attempt` 는 **미해소 실패**일 때만 값이다: 최신 실패 시도가
  최신 회차의 `stored_at` 뒤에 끝났거나 회차가 없을 때. 실패 뒤 회차가 저장됐으면 이력일 뿐이라 null 이다.
  `attempts_reason` 은 `latest_attempt` 가 null 인 이유(`source_unavailable`: 표 없음, `none_recorded`: 기록 없음).
  같은 블록이 `GET /trading/api/candidate-scoring`(`scoring_status` 키), MCP `get_candidate_scoring`(같은 키),
  v1 `GET .../runs`(`RunPage.scoring_status`, 선택 필드)에 실린다. 요청한 `run_id` 가 옛 회차여도 블록은 시장의 최신 상태다.
  기존 v1 필드·의미는 그대로다(추가만). 회차가 하나도 없으면 기존대로 404 / `candidate_scoring_run_not_found` 이며
  그 경우 실패 시도는 보이지 않는다(첫 회차 이전의 한계).
- **후속(이 PR 밖)** Factortrail 보드 머리말은 이 블록을 읽어 "마지막 성공 회차 시각 + 그 뒤 실패" 를 보여야 한다.
  보드가 PostgreSQL 을 직접 읽는 경로를 쓰려면 위 hk 7788 의 명시 표 목록에 이 표를 넣는 별도 추가형 마이그레이션이 필요하다.
- **테스트** `tests/services/candidate_scoring/test_attempts.py`(실패 행·사유·회차 없음, HTTP 와 MCP 동일 블록, 수신 시각),
  `test_attempts_db.py`(CI), `tests/test_hk8012_scoring_attempts_migration.py`, v1 계약 `test_candidate_scoring_v1_contract.py`.

### Factortrail live board PostgreSQL reader (hk 7788)

Factortrail's live board may read AT PostgreSQL through the dedicated
`at_factortrail_reader` role. The additive migration grants schema `USAGE`
only on `public`, `research`, and `review`, and table `SELECT` only on this
explicit list:

- `review.candidate_scoring_runs` (its JSONB payload contains the scored rows)
- `research.kr_candles_1m`, `research.us_candles_1m`, `public.crypto_candles_1m` (연구 주식 분봉은 hk 7788의 초기 대상이다. hk 8720은 보드 조회를 public으로 전환하고, hk 8865는 public 조회 권한을 부여한다.)
- `public.market_events`, `public.market_event_values`
- `public.kr_symbol_universe`, `public.us_symbol_universe`,
  `public.upbit_symbol_universe`
- `public.crypto_instruments` columns `id`, `venue`, and `venue_symbol`, so a
  crypto minute's `instrument_id` can resolve to the board's symbol and venue

**hk 8865 — 공개 주식 분봉.** 추가형 마이그레이션은 `public.kr_candles_1m`,
`public.us_candles_1m`, `public.kr_candles_1m_evidence`,
`public.us_candles_1m_evidence`와 두 원본을 기반으로 하는 기존 연속 집계
`public.kr_candles_5m`, `public.kr_candles_15m`, `public.kr_candles_30m`,
`public.kr_candles_1h`, `public.us_candles_5m`, `public.us_candles_15m`,
`public.us_candles_30m`, `public.us_candles_1h`에만 `SELECT`를 부여한다.
`at_factortrail_reader`와 `factortrail_board_login`이 모두 있을 때만 적용하고,
하나라도 없으면 경고 후 건너뛴다. 다운그레이드는 같은 목록의 권한만 회수한다.

The group role is `NOLOGIN NOINHERIT`. If it is absent and the migration runner
cannot create roles, or the dedicated login is absent, the migration warns and
skips the grants so the Alembic upgrade can continue. Before migration, a database administrator must
provision the group and the dedicated `factortrail_board_login`, and grant that
login `CONNECT` on the database. After the migration grants the reader ACL, the
administrator grants the group to the login with `INHERIT TRUE`, `SET FALSE`,
and `ADMIN FALSE`, then verifies the login's effective permissions before
enabling the board. The role receives no write or sequence grants. If the
migration already ran while the group or login was absent, an authorized object
owner replays only its generated grant DO block; see the
[Factortrail reader provisioning runbook](../runbooks/factortrail-postgres-reader.md).
Adding a table to the board's PostgreSQL reads requires an explicit table-list
change in a new additive migration; do not broaden the role to schema-wide or
future-table grants. Redis access for the board is governed separately by the
Factortrail direct-read decision.

**hk 9590 — direct reads for strategy research.** The additive migration grants
`at_factortrail_reader` table-level `SELECT` on exactly
`public.kr_swing_entries`, `public.kr_swing_sessions`,
`public.level_plan_batches`, `public.level_plans`,
`public.operator_watchlist_history`, `public.strategy_stage_events`,
`review.candidate_scoring_attempts`, and `review.strategy_approvals`. The
grant runs only when both `at_factortrail_reader` and
`factortrail_board_login` exist; otherwise it warns and skips. Downgrade
revokes exactly this list. It adds no schema, write, sequence, schema-wide, or
future-table privileges. If the migration ran while either role was absent,
provision both first, then render only this revision and have an authorized
object owner apply its two reader-grant `DO` blocks, leaving the Alembic version
record intact:

```sh
uv run alembic upgrade --sql 20261221_hk8989_draft_source_val:20261221_hk9590_reader_grants > /tmp/hk9590-factortrail-reader-grants.sql
```

The `review` schema `USAGE` required for `review.candidate_scoring_attempts`
and `review.strategy_approvals` was granted to this group by hk 7788. Connect as
`factortrail_board_login` and verify the eight table SELECT privileges, zero
write privileges, and `review` schema `USAGE` before enabling direct reads:

```sql
WITH approved(table_name) AS (VALUES
    ('public.kr_swing_entries'), ('public.kr_swing_sessions'),
    ('public.level_plan_batches'), ('public.level_plans'),
    ('public.operator_watchlist_history'), ('public.strategy_stage_events'),
    ('review.candidate_scoring_attempts'), ('review.strategy_approvals')
)
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select,
       has_table_privilege(session_user, table_name, 'INSERT') AS can_insert,
       has_table_privilege(session_user, table_name, 'UPDATE') AS can_update,
       has_table_privilege(session_user, table_name, 'DELETE') AS can_delete,
       has_table_privilege(session_user, table_name, 'TRUNCATE') AS can_truncate
FROM approved ORDER BY table_name;
SELECT has_schema_privilege(session_user, 'review', 'USAGE') AS can_use_review;
```

### 한국어 번역 — hk 9590

추가형 마이그레이션은 `at_factortrail_reader`에 다음 표만 table-level
`SELECT`로 허용한다: `public.kr_swing_entries`,
`public.kr_swing_sessions`, `public.level_plan_batches`, `public.level_plans`,
`public.operator_watchlist_history`, `public.strategy_stage_events`,
`review.candidate_scoring_attempts`, `review.strategy_approvals`.
`at_factortrail_reader`와 `factortrail_board_login`이 모두 있을 때만
권한을 부여하고, 하나라도 없으면 경고 후 건너뛴다. 다운그레이드는 같은
목록의 권한만 회수한다. schema, 쓰기, sequence, schema-wide 또는 향후
표 권한은 추가하지 않는다. 두 역할 중 하나라도 없어 migration이 건너뛴
경우 먼저 역할을 준비한 뒤 아래 범위로 SQL을 렌더링하고, 권한이 있는
객체 소유자가 두 reader-grant `DO` 블록만 적용한다. Alembic 버전 기록은
그대로 둔다.

```sh
uv run alembic upgrade --sql 20261221_hk8989_draft_source_val:20261221_hk9590_reader_grants > /tmp/hk9590-factortrail-reader-grants.sql
```

`review.candidate_scoring_attempts`와 `review.strategy_approvals`에 필요한
`review` schema `USAGE`는 hk 7788이 이 그룹에 이미 부여했다. 직접 읽기를
켜기 전에 `factortrail_board_login`으로 접속해 여덟 표의 SELECT, 쓰기
권한 0개, `review` schema `USAGE`를 `has_table_privilege`와
`has_schema_privilege`로 확인한다.

```sql
WITH approved(table_name) AS (VALUES
    ('public.kr_swing_entries'), ('public.kr_swing_sessions'),
    ('public.level_plan_batches'), ('public.level_plans'),
    ('public.operator_watchlist_history'), ('public.strategy_stage_events'),
    ('review.candidate_scoring_attempts'), ('review.strategy_approvals')
)
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select,
       has_table_privilege(session_user, table_name, 'INSERT') AS can_insert,
       has_table_privilege(session_user, table_name, 'UPDATE') AS can_update,
       has_table_privilege(session_user, table_name, 'DELETE') AS can_delete,
       has_table_privilege(session_user, table_name, 'TRUNCATE') AS can_truncate
FROM approved ORDER BY table_name;
SELECT has_schema_privilege(session_user, 'review', 'USAGE') AS can_use_review;
```

**hk 9610 — 모의 증거 및 KRX freshness 직접 읽기.**
`20261221_hk9610_mock_grants` 추가형 마이그레이션은
`review.mock_strategy_orders`, `review.zone_ladder_mock_candidates`,
`public.krx_official_daily_market_completions`에만 `at_factortrail_reader`의 표 단위
`SELECT` 권한을 부여한다. 마지막 표는 factortrail hk 9591 freshness 조회에
사용한다. `at_factortrail_reader`와
`factortrail_board_login`이 모두 있을 때만 적용하며, 하나라도 없으면 경고 후
건너뛴다. 다운그레이드는 같은 세 표의 권한만 회수한다. 이 migration의 세 표
목록을 hk 7788 reader guard test가 원래 허용 목록에 합쳐 검증한다. 스키마 전체,
기본 권한, 쓰기 또는 시퀀스 권한은 추가하지 않는다.

두 역할 중 하나라도 없어 hk 7788이 grant를 건너뛰었다면, 역할을 먼저 준비하고
hk 7788의 grant 블록부터 다시 적용해 schema `USAGE`를 복구한다. 이어 hk 9610
grant 블록을 적용한다. 각 범위는 다음처럼 별도로 렌더링하며, 권한이 있는 객체
소유자가 출력된 reader ACL `DO` 블록만 적용하고 Alembic 버전 기록은 그대로 둔다.
hk 7788 grant는 `review` schema `USAGE`도 복구한다. hk 9610만 건너뛴 경우에는
두 번째 범위만 적용한다. 보드 활성화 전에는 `factortrail_board_login`으로 접속해
`review` schema `USAGE`와 아래 세 표의 SELECT가 모두 참인지 확인한다.

```sh
uv run alembic upgrade --sql 20261201_hk7786_scoring_holdings:20261201_hk7788_ft_reader > /tmp/hk7788-factortrail-reader-grants.sql
uv run alembic upgrade --sql 20261221_hk9607_notice_grants:20261221_hk9610_mock_grants > /tmp/hk9610-factortrail-reader-grants.sql
```

```sql
SELECT has_schema_privilege(session_user, 'review', 'USAGE') AS can_use_review;
SELECT table_name,
       has_table_privilege(session_user, table_name, 'SELECT') AS can_select
FROM (VALUES
    ('review.mock_strategy_orders'),
    ('review.zone_ladder_mock_candidates'),
    ('public.krx_official_daily_market_completions')
) AS approved(table_name)
ORDER BY table_name;
```

작업 순서와 hk 7788 grants의 복구 범위는
[Factortrail reader provisioning runbook](../runbooks/factortrail-postgres-reader.md#hk-9610-모의-증거-및-freshness-권한-복구)을 따른다.

**hk 8203 — movers and daily closes.** The additive migration
`20261202_hk8203_mover_grants` adds table `SELECT` only (no write, sequence,
schema or future-table grant) to the same role, applied only when both the
group and `factortrail_board_login` exist (otherwise a warning and no grant).
Its explicit list is:

- `public.invest_momentum_event_snapshots` and `public.invest_momentum_event_runs`
  (intraday movers, hk 6154 / 6510 / 6758)
- `public.kr_candles_1d`, `public.krx_official_daily`, `public.us_candles_1d`
  (daily reference closes)
- `public.symbol_sectors` (sector map)

It inherits schema `USAGE` from hk 7788. The KR mover rows now store the
receipt time in `first_received_at` (the time the surface was read, stamped
right after the fetch); rows written before this change stay NULL and are not
backfilled. `first_captures` does not expose the receipt, so its output is
unchanged.

**hk 8910 — 보드 차트 봉.** 추가형 마이그레이션
`20261213_hk8910_ft_chart_grants`는 차트 봉 조회에 필요한
`public.crypto_candles_1d`(Upbit 일봉),
`public.upbit_minute_collection_coverage`(무체결 분을 판별하는 수집 범위 증거),
`research.kr_auction_minute_revisions`(KRX 종가 단일가 정정)에만 같은 역할의
테이블 `SELECT`를 부여한다. `at_factortrail_reader` 그룹과
`factortrail_board_login`이 모두 있을 때만 적용하고, 하나라도 없으면 경고 후
건너뛴다. 다운그레이드는 같은 세 표의 권한만 회수한다.

**hk 8847 — market context (funding/OI, investor flow, program trading, short/credit).**
The additive migration `20261213_hk8847_ft_market_grants` adds table `SELECT` only
(no write, sequence, schema or future-table grant) to the same role, applied only
when both the group and `factortrail_board_login` exist (otherwise a warning and no
grant); downgrade revokes exactly the same list. Its explicit list is:

- `public.crypto_insight_snapshots` (crypto insight, ROB-227; gate-input providers hk 5889)
- `public.kr_market_investor_net`, `public.kr_market_investor_net_revisions`,
  `public.kr_market_investor_intraday` (KR market investor flow, hk 6786/8034)
- `public.kr_program_trading_observations` (KR program trading, hk 8035)
- `public.kr_short_selling_daily`, `public.kr_securities_lending_daily`,
  `public.kr_credit_trades_daily` (KR short/credit daily, hk 7288)
- `public.investor_flow_snapshots` (investor flow snapshots)
- `public.kofia_market_funds_daily`, `public.kofia_credit_balance_daily`,
  `public.kofia_securities_lending_daily` (KOFIA FreeSIS daily, hk 8200)

Each name was checked against `app/models` and the alembic history before listing;
all twelve exist in the default `public` schema, so none was dropped. The reader
keeps no other SELECT: a later table needs its own additive migration with an
explicit list.

### barlab research reader (hk 8897)

barlab (a public research repository on the desktop) reads the stored market data
from pi PostgreSQL instead of copying it and never writes it
(`decision/2026-12-13/barlab-direction` item 7). The additive migration
`20261213_hk8897_barlab_reader` gives the `NOLOGIN NOINHERIT` group
`at_barlab_reader` schema `USAGE` on `public`, `research` and `review` and table
`SELECT` only on the explicit list below. It applies only when both the group and
`barlab_reader_login` exist (otherwise a warning and no grant), and creates no
role. Downgrade revokes exactly the same set.

- `public.kr_candles_1d`, `public.us_candles_1d`, `public.crypto_candles_1d` and
  their `_revisions` tables, `public.krx_official_daily`,
  `public.krx_official_daily_market_completions`
- `public.kr_candles_1m`, `public.us_candles_1m`, `public.crypto_candles_1m`,
  `public.crypto_instruments`, and the views `public.kr_candles_1m_evidence`,
  `public.us_candles_1m_evidence` (first-received values for point-in-time
  research)
- `public.kr_symbol_universe`, `public.us_symbol_universe`,
  `public.upbit_symbol_universe`, `public.symbol_sectors`
- `public.market_events`, `public.market_event_values`,
  `public.market_event_revisions`
- `public.kr_market_investor_net`, `public.kr_market_investor_net_revisions`,
  `public.kr_market_investor_intraday`, `public.investor_flow_snapshots`,
  `public.kr_short_selling_daily`, `public.kr_securities_lending_daily`,
  `public.kr_credit_trades_daily`, `public.kr_program_trading_observations`
- `public.invest_momentum_event_snapshots`, `public.daily_indicators`,
  `public.kr_market_temperature`, `public.technical_rating`
- `review.candidate_scoring_runs`, `public.level_plan_batches`,
  `public.level_plans`
- `research.kr_rsi_5m`, `research.toss_investor_ranking_snapshots`,
  `research.toss_investor_ranking_rows`,
  `research.toss_sector_ranking_snapshots`,
  `research.toss_sector_ranking_rows`

hk 9005 (`20261214_hk9005_barlab_pub`) adds `SELECT` only, under the same
conditional rule, on seven public base relations. The research ranking views are
security-invoker, so reading them also needs these base grants:
`public.toss_investor_ranking_snapshots`, `public.toss_investor_ranking_rows`,
`public.toss_sector_ranking_snapshots`, `public.toss_sector_ranking_rows`,
`public.kr_signal_definitions`, `public.kr_signal_runs` and
`public.kr_signal_events`. Downgrade revokes exactly these seven.

hk 9039 (`20261214_hk9039_barlab_swingread`) adds `SELECT` only, under the same
conditional rule, on the four KR swing tables barlab reads for `--compare` and
label (hk 8971): `public.kr_swing_signals`, `public.kr_swing_outcomes`,
`public.kr_swing_entries` and `public.kr_swing_sessions`. Downgrade revokes
exactly these four. hk 9044 (`20261215_hk9044_barlab_grants`) adds `SELECT`
only, under the same group-and-login condition, on the four KR screener and
grade tables: `public.kr_screener_runs`, `public.kr_screener_rows`,
`public.kr_grade_runs` and `public.kr_grade_rows`. It already has `SELECT` on
`public.daily_indicators` from hk 8897. Downgrade revokes exactly the four new
grants. The reader holds 56 relations in total (54 tables and the two minute
evidence views).

hk 9044(`20261215_hk9044_barlab_grants`)는 같은 그룹·로그인 조건으로 KR
screener 및 grade 네 표에 `SELECT`만 추가한다: `public.kr_screener_runs`,
`public.kr_screener_rows`, `public.kr_grade_runs`, `public.kr_grade_rows`.
`public.daily_indicators`는 hk 8897에서 이미 reader `SELECT`를 받았다.
downgrade는 새로 추가한 네 권한만 취소한다. reader 권한 관계는 모두
56개(표 54개와 분봉 evidence view 2개)다.

hk 9050 (`20261215_hk9050_barlab_input`) adds `SELECT` only, under the same
group-and-login condition, on the five KR screener input tables barlab reads for
the KR preset screener and sector grades (hk 8974):
`public.market_valuation_snapshots`,
`public.financial_fundamentals_snapshots`,
`public.financial_statement_confirmations`, `public.collection_observations` and
`public.financial_statement_values`. Downgrade revokes exactly these five grants.
The reader holds `SELECT` on 61 relations (59 tables and two minute evidence
views).

hk 9050 (`20261215_hk9050_barlab_input`)은 같은 그룹·로그인 조건으로 KR preset
screener와 sector grades(hk 8974)가 읽는 다섯 입력 표에 `SELECT`만 추가한다:
`public.market_valuation_snapshots`,
`public.financial_fundamentals_snapshots`,
`public.financial_statement_confirmations`, `public.collection_observations`,
`public.financial_statement_values`. downgrade는 이 다섯 권한만 취소한다.
reader 권한 관계는 모두 61개(표 59개와 분봉 evidence view 2개)다.

No ledger, order, proposal, account, journal, secret-bearing or user table is
granted. Two listed tables still carry account-level data inside their JSON:
`review.candidate_scoring_runs.payload` and `public.level_plans.inputs` hold
account reference digests, held quantities and cash fields. barlab's public
reports and commits must not include them (barlab's hygiene check blocks them).
Adding a table needs a new additive migration with an explicit list; do
not grant on a whole schema or set default privileges. Login creation, `pg_hba`
and verification are in the
[barlab reader provisioning runbook](../runbooks/barlab-postgres-reader.md).
### Toss investor flow and sector snapshots (hk 7826)

`research.toss_investor_ranking_snapshots` and `research.toss_investor_ranking_rows`
store the latest-business-day investor rankings from Toss OpenAPI as immutable
snapshots. A snapshot is one `(investor, side, ranked_at)` view for market KR;
`ranked_at` is the provider's `rankedAt`, and a null provider time or failed
request creates no snapshot. Rows keep rank, the provider symbol, exact KRW
`amount_krw`, and currency. The endpoint reports positive net traded value,
not quantity, so the schema has no quantity field. `first_received_at` is our
receipt time, `source` is `toss_openapi`, and `provisional` marks intraday
foreign/institution data; the writer records a new snapshot only when that
investor/side's provider time changes. It does not fill an unavailable result
with zero rows or zero amounts.

`research.toss_sector_tree_versions`, `research.toss_sectors`, and
`research.toss_sector_members` preserve daily versions of the Toss sector tree
and its symbol memberships. The version's SHA-256 identifies normalized tree
content and is globally unique, so a tree seen before is not stored again.
Sector IDs and
symbols remain provider strings (current member collection is KR). A sector may
have multiple member symbols, and a symbol may occur under multiple sectors.

`research.toss_sector_ranking_snapshots` and `research.toss_sector_ranking_rows`
store Toss rankings by market (`KR` or `US`), type (`TOP_GAINERS` or
`MARKET_TRADING_AMOUNT`), and duration (`1d`, `1w`, `1mo`, `3mo`, `6mo`, or
`1y`). Current collection is the KR `1d` pair of types. The endpoint does not
return a provider timestamp, so `provider_time` is null with
`provider_time_reason='not_provided'`; `first_received_at` is the local receipt
time. The writer compares a normalized content hash with the latest snapshot
for the same market/type/duration and appends only on change; the hash is not
unique across history, so a previously seen state can be recorded again after
the ranking changes away and returns. Ranking amounts, market caps, and change
rates are exact numeric values; nullable provider amounts remain null, and
currency is retained from each row. The endpoint shapes and provider timing
rules follow the [Toss OpenAPI specification](https://openapi.tossinvest.com/openapi-docs/latest/openapi.json).

All seven tables reject UPDATE, DELETE, and TRUNCATE with ALWAYS triggers.
`at_marketdata_writer` receives INSERT on all seven tables, plus column SELECT
on `id` only for `toss_investor_ranking_snapshots`,
`toss_sector_tree_versions`, and `toss_sector_ranking_snapshots` so INSERT
`RETURNING id` works. On `toss_sector_ranking_snapshots` it also receives
column SELECT on `market`, `ranking_type`, `duration`, `content_sha256`, and
`first_received_at` to recover the latest series state after restart. It gets
It gets no other SELECT columns.
`at_factortrail_reader` and `at_app` receive SELECT
only, with the Factortrail grant conditional on both `at_factortrail_reader`
and `factortrail_board_login` existing. The writer also receives `USAGE` on
the three identity sequences so inserts can allocate IDs. Sector tree hashes
remain globally unique. Sector ranking content hashes are not globally unique:
the writer serializes each
`(market, ranking_type, duration)` series within a transaction (advisory lock
or equivalent), compares against that
series' latest snapshot, and appends only when content changes. Thus A→B→A
records the return to A. Downgrade
locks the tables and refuses if any contains rows. These tables are storage only: the
design-session decision `decision/2026-12-01/live-board-flows-sectors-transport`
assigns scheduled collection to Fillwire, sets investor polling to 60 seconds
in the 08:00–20:00 KST sessions and sector-tree polling to daily, and leaves
factor scores unchanged until a same-symbol/same-time comparison justifies a
new factor.

### 후보 이벤트 방향 입력 `event_direction` (hk 7859)

운영자 지시(2026-12-01, `decision/2026-12-01/at-provisional-inputs-for-trading`): Toss AI 신호는
m1 aside 세션만 Toss 에 로그인하는 holdings/favorites 대상이라 다른 호스트가 넓힐 수 없으므로,
같은 종류의 "왜 움직였나 + 방향" 입력을 우리 소스로 최대한 채워 지금은 임시 입력으로 쓴다.
정본은 `app/services/candidate_scoring/event_direction.py` 이며 읽기 전용 SELECT 만 한다.
쓰기·스케줄러·주문 경로는 없다.

```python
event_direction(db, symbols, market, cutoff) -> dict[str, EventDirection]
# EventDirection(direction: 1 | -1 | 0 | None, source, event_ref, observed_at, received_at)
```

방향 어휘는 `1`(상승), `-1`(하락), `0`(명시적 중립 — 제공자가 변화 없음/유지만 기록),
`None`(missing — 컷오프에 쓸 수 있는 기록 없음)이다. 🔴 missing 을 0 으로 바꾸지 않는다.
요청한 심볼마다 항목이 하나 있고, 답이 없으면 `MISSING` 이다. `upbit`·`binance` 는 소스가 없어
전부 missing 이다(DB 접근 없음). 헤드라인 키워드로 방향을 추론하지 않는다(하드룰 1 — LLM 판정은
out-of-process 전용).

**우선순위(첫 일치가 이김)와 창**

|#|source|대상|규칙|
|---|---|---|---|
|1|`toss_ai`|kr|hk 7857 저장소의 `signalDirection`. 실제 페이로드(`body.result.signalDirection`, hk 8202)는 정수 `1`=+1, `-1`=-1이고 저장소 열에는 텍스트 `"1"`/`"-1"`로 남는다(숫자 문자열도 같은 값). `0`·그 밖의 숫자·불리언은 missing이다. 기존 텍스트 토큰은 그대로다(닫힌 매핑 `BUY/STRONG_BUY/UP/POSITIVE`=+1, `SELL/STRONG_SELL/DOWN/NEGATIVE`=-1, `NEUTRAL/HOLD/NONE/FLAT`=0, 그 밖=무시). 캡처 줄의 본문은 `{"result": {...}}`로 감싸져 있고 로더가 이를 푼다. `baseDate` = 컷오프의 KST 세션 날짜|
|2|`benzinga:analyst_rating`|us|`category='analyst_rating'`, `source='benzinga'` 행의 action/target. 하향 조정(`Downgrades`)·목표가 인하 또는 `pt_current < pt_prior` 면 -1(혼재 행은 하락이 이긴다), 상향 조정·목표가 인상이면 +1, 방향 근거 없이 평점/목표가만 있으면 0. 컷오프 세션을 포함한 최근 3세션(2026-11-30 US 컷오프면 11-30·11-27·11-25 이고 11-24 는 창 밖)|
|2|`naver_research:goal_price`|kr|`research_reports`(source `naver_research`)의 `symbol_candidates[].goal_price` 를 같은 broker(`broker_code`→`analyst`)의 직전 보고서 목표가와 비교: 인상 +1·인하 -1·동일 0. 직전 보고서가 없으면 missing(중립 아님). 현재 보고서는 컷오프 세션을 포함한 최근 3세션이고 직전 보고서는 창 밖일 수 있다(목표가 비교용)|
|3|`benzinga:analyst_insight`|us|위 2번(`analyst_rating`)이 답하지 못한 심볼에만. `category='analyst_insight'`, `source='benzinga'` 행(캘린더는 대형주 약 29종만 덮고 insight 는 전 US 심볼을 덮는다). 같은 최근 3세션 창에서 최신 행부터(`event_date` 내림 → `first_received_at` 내림 → `id` 내림) 읽고, 답하지 못하는 행은 건너뛰어 다음 오래된 행을 본다. 닫힌 표 `insight_direction(action, rating)`(대소문자 무시·앞뒤 공백 제거): action `upgrade…`로 시작=+1, `downgrade…`로 시작=-1, `maintains`·`reiterates`=0, `initiate…`로 시작·`assumes`·`resumes`·`reinstates`=rating 으로 판정, 그 밖·빈 값=missing. rating(위 initiate/assume 계열에만): +1 `buy`·`strong buy`·`overweight`·`outperform`·`market outperform`·`sector outperform`·`accumulate`·`positive`·`top pick`·`conviction buy`, -1 `sell`·`strong sell`·`underweight`·`underperform`·`market underperform`·`sector underperform`·`reduce`·`negative`, 0 `hold`·`neutral`·`equal-weight`·`equal weight`·`market perform`·`sector perform`·`sector weight`·`peer perform`·`in-line`·`perform`·`market weight`, 그 밖·빈 값=missing. 필드 출처는 필드별로 hk 7917 값 행(`metric_name` `action`/`rating`, `value_details.value`)이 있고 그 값 행의 `created_at`·`updated_at` 이 컷오프보다 앞서면 그것, 아니면 `raw_payload_json` 의 `action`/`rating`. 제공자 시각 = `provider_updated_at` → `provider_created_at` → raw `updated`(unix 초), 없으면 최초 수신. `analyst_insights` 서술 텍스트는 읽지 않는다(하드룰 1). 행 라벨은 `analyst_action`|
|4|`benzinga:earnings`·`finnhub:earnings`|us|`status='released'` 실적 행의 `eps`(없으면 `revenue`) `actual` vs `forecast`: 초과 +1·미달 -1·동일 0. 공시 후 2세션 이내|

🔴 **XKRX 명시 휴장 보정 (hk 8289)**: `trading_session_status("kr", day)`는 2026-06-03(지방선거일)과 2026-07-17(제헌절)을 폐장으로 분류하며 `next/previous_trading_session`, `regular_session_bounds`, `trading_sessions_in_range`도 이를 따른다.

**시점 규칙(non_price.py 와 같다)**: 제공자 시각과 우리 최초 수신(`first_received_at`)이 **둘 다**
컷오프보다 엄격히 앞서야 하고, 행과 값 행이 컷오프 이전에 쓰였고(`created_at < cutoff`,
`updated_at < cutoff`) 컷오프 이후 개정(`revised_at`)이 없어야 한다. 제공자 시각은
`published_at` → Benzinga 행의 원문 `time`(hk 7300 매핑, America/New_York) → `provider_created_at`
→ 수신 시각 순으로 정하고, 날짜만 있는 시장 이벤트(Naver 보고서, 실적 일정)는 그 로컬 날짜의
자정을 하한으로 쓴다. 증명할 수 없는 값은 쓰지 않는다. 세션 창은 `market_events.session_calendar`
의 XKRX/XNYS 세션으로 세며, 달력이 날짜를 분류하지 못하면 fail-closed 로 창 밖이다.

**event_ref**: `market_events` 행은 `MarketEvent.event_ref` 와 같은 `evt-<sha256(uuid)[:20]>`,
Naver 보고서는 `rr-<sha256(dedup_key)[:20]>`, Toss 신호는 `toss-ai:<baseDate>:<symbol>` 이다.
`source` 는 위 표의 닫힌 라벨이고 `observed_at` 은 제공자 시각, `received_at` 은 우리 최초 수신
시각이다.

🔴 **Toss 저장소는 잠정 의존이다**: hk 7857 이 아직 머지되지 않았으므로 이 모듈은
`TOSS_AI_SIGNALS_TABLE`(`public.toss_ai_signals`, 열 `symbol`·`base_date`·`signal_direction`·
`observed_at`·`first_received_at`)이 `to_regclass` 로 없으면 조용히 건너뛴다. 프로브와 질의는
호출자 트랜잭션 안의 **savepoint**(`db.begin_nested()`)에서 돌고, 예외는 그 밖에서 잡는다 —
그래야 실패한 시도가 호출자 트랜잭션을 abort 시키지 않는다. 저장소 모양이 아직 맞지 않아 나는
`ProgrammingError` 중 **sqlstate `42P01`(정의되지 않은 테이블)·`42703`(정의되지 않은 열)·
`42501`(SELECT 권한 없음)** 만 missing 으로 처리하고, 그 밖의 `ProgrammingError` 는 숨기지 않고
그대로 올린다. hk 7857 저장소가 머지되면서 이 상수·질의는 그 표의 `observed_at`·`DATE` `base_date`·`ingested_at` 과 일치하며(`ingested_at < :cutoff` 도 요구한다), 그 형태는 `tests/services/toss_ai_signals/test_migration_shape.py` 가 고정한다(아래 「Toss AI signal store」 절).

**배선 (hk 7900)**: 정책 v5 의 잠정 요인 `event_direction` 이 이 함수를 읽는다(`provisional.py`
`_add_event_direction`, 위 「정책 v5」 절). 점수 회차·후보 순위만 읽고 주문·승인 경로는 이 값을
읽지 않는다.

**테스트**: `tests/services/candidate_scoring/test_event_direction.py`(소스별·우선순위·세션 창·
수신 지연 제외·missing vs neutral·KR/US·Toss 부재/모양 불일치), `..._db.py`(CI DB 왕복).
### Toss AI signal store (hk 7857)

`public.toss_ai_signals` and `public.toss_ai_signal_news` preserve the
`at-toss-ai-signals-capture` DAG's `signals.jsonl[.gz]` lines as an
append-only store. One signal row per capture `trace_id`: Toss `signalId`,
product code, mapped `symbol` (KR 6-digit, or US DB dot symbol via
`app/core/symbol.py`; unmapped codes stay stored with `symbol_reason`),
`asset_type`, raw `signal_direction`, feed `category_type`/`investment_type`,
provider time, `base_date`, `profit_loss_rate` as an exact decimal,
reasoning/related-reasoning payloads. News rows are keyed `(trace_id, news_id)`
with the provider id, source, agency, title and provider time. Detail lines
carry the trace; feed entries join by explicit trace id, or by signal id to a
detail trace proved in the same commit window — unmatched feed entries are
counted, never guessed into traces, and the Toss signalId is never stored as a
trace id. A numeric `profitLossRate` 0 is a value, not absence; a JSON float is
kept exactly (`Decimal(repr(...))`) and `NaN`/`Infinity` are missing; a bare number
keeps the provider's ratio scale and a percent string is divided by 100 once.

**Column contract (shared with the hk 7856/7859 scoring path).**
`app/services/candidate_scoring/event_direction.py` (hk 7859, wired into the
hk 7856 provisional factor) reads `symbol`, `base_date`, `signal_direction`,
`observed_at`, `first_received_at`, `ingested_at` from this table with
`base_date = :day` (a Python `date`) and calls `base_date.isoformat()`, so:

|column|meaning|
|---|---|
|`observed_at`|provider `createdAt` (UTC); raw kept in `observed_at_raw`|
|`base_date`|provider `baseDate` as a SQL `DATE`; raw kept in `base_date_raw`|
|`first_received_at`|receipt of the **detail line that supplied the signal**; later feed metadata can join before insertion|
|`ingested_at`|when the loader committed the row (server `now()`)|

`tests/services/toss_ai_signals/test_migration_shape.py` pins the names and the
`DATE` type against `event_direction._TOSS_AI`.

**Loader.** `scripts/load_toss_ai_signals.py --from-date --to-date [--commit]`
is the manual lever (dry-run default, no DB session; `--commit` writes through
`app/services/toss_ai_signals/store.py`, `ON CONFLICT DO NOTHING`, so a rerun
inserts zero rows). Capture health (hk 8384): the summary reports
`http_status_counts` (every window line by HTTP status), `http_200_lines`,
`last_ok_received_at` (newest usable 200 line, window or context day),
`skipped`, `inserted` and `already_present` per table, and `capture_health`.
Exit 3 (`capture_unhealthy`) when the window has lines but none is HTTP 200
(`no_http_200_lines`), when 200 lines exist but none is usable
(`no_usable_http_200_lines`), or, only during KST 08:00–20:00, when the
newest usable 200 line is older than `--max-ok-age` (default `2h`,
`last_ok_stale`). Good lines are still inserted before exit 3 is returned.
Exit 1 keeps its meaning (read or write failure). Rules:

Capture files are read incrementally using a JSON state file. `--state-file`
overrides its path; by default it is
`<capture-dir parent>/<capture-dir name>-state/load_toss_ai_signals.json`
(with the default capture directory, `/var/lib/at-capture/toss-ai-state/`
`load_toss_ai_signals.json`). The state is outside the capture tree and repo.
It stores each file's inode, size, last complete JSONL byte offset, cumulative
health counts, and deferred trace parts. Appended plain JSONL starts at its last
complete line; a new inode, a shortened file, or changed `.gz` contents are read
in full. An unchanged `.gz` file is fingerprinted to skip decompression and line
parsing.
The state also retains uncommitted rows across dry-runs so a later `--commit`
does not skip them. State advances only after a successful read; commit mode
advances it after the store transaction succeeds.
The unregistered loader DAG mounts `/var/lib/at-capture/toss-ai-state` as its
persistent writable state directory and passes that file with `--state-file`;
its capture mount remains read-only.

- Any line whose `status` is not `200`/`ok`/absent, or that carries an `error`
  key, is skipped before parsing — an error response with an object body is
  never read as a detail.
- Only complete, provable traces are committed. Feed-only traces are reported
  as `feed_only_deferred`; a detail-only trace is held for
  `DETAIL_FEED_GRACE` (60 min), so a feed line captured in a later tick can
  still join it before the insert-only row is frozen.
- The preceding KST day is read as join context, so a feed at 23:50 on D and
  its detail at 00:05 on D+1 (or the reverse) still join. An absent context
  file is allowed. Context read errors are reported in `summary.context` and
  prevent the whole run from committing.
- A run whose file read failed partway commits nothing
  (`commit_skipped="read_failed"`); the next run retries the whole window.

Residual limit: a feed line first captured after the grace window cannot
complete an already committed detail-only row (the store is insert-only), so
that row keeps `category_type`/`investment_type` NULL — the fields the feed
would have supplied stay unknown rather than being back-filled.

`deploy/dagu/at-toss-ai-signals/` is the unregistered copy running every 15
minutes after the capture; the container mounts the host capture dir
read-only. Both tables reject UPDATE/DELETE/TRUNCATE for every role; `at_app`
gets conditional SELECT+INSERT; downgrade refuses on any row. Read-path
indexes: `(first_received_at)`, `(symbol, first_received_at)`,
`(symbol, observed_at)`.

`get_toss_ai_signals(symbol=None, since=None, limit)` (DEFAULT only,
`config/mcp_lane_allowlists/{kr,us}.txt` as `spec:toss-ai-signals`, advisory
on the DEFAULT route) reads stored rows newest-receipt-first (ties break on
`trace_id`) with nested news and labels every row as an external AI reference:
source Toss, provider `createdAt`, our first receipt, `base_date`, direction,
category, news. `since` filters our first receipt and must carry a timezone.

`read_latest_signal_before(session, symbol, cutoff)` is the same rule as a
reusable reader for callers that take one symbol: the latest row whose
`observed_at`, `first_received_at` **and** `ingested_at` are at or before
`cutoff`, mapped to +1 (`buy`-family) or -1 (`sell`-family); anything else is
missing with a reason (`no_signal_before_cutoff`, `direction_unknown`). The
`ingested_at` predicate is what makes a historical cutoff reproducible when the
loader commits up to 15 minutes after the capture; `event_direction` applies the
same predicate in its SQL. Rows without a parsable provider time never qualify
(the MCP read still shows them). Missing is never zero.

🔴 **Provisional reference input (hk 7858)**: a Toss AI signal is an external
AI summary. It is reference evidence for scoring, never a verified fact and
never an order basis: the MCP response carries `provisional=true`, and no
policy, gate, approval or order path reads these tables.

### KR 종목 퍼널 추적 — "왜 안 샀나"를 저장 데이터로 (hk 8013)

KR 종목 하나를 세션별로 저장된 데이터만으로 추적해 단계마다 닫힌 사유 하나를 낸다. 🔴 읽기 전용이다: 모든 문장이 SELECT 이고
`REPEATABLE READ READ ONLY` 스냅샷 하나(`retro_v1.envelope.read_snapshot`) 안에서만 돈다. 브로커·주문·승인·원장 쓰기·스케줄러·라이브 조회는 없다
(`tests/services/kr_symbol_funnel/test_static_guard.py` 가 import 폐쇄와 SELECT 전용을 고정). 마이그레이션 없음.

- **표면**: `app/services/kr_symbol_funnel/`(`vocabulary`·`rules`(순수)·`reader`(SELECT 전용)·`service.trace`·`render`), CLI
  `scripts/kr_symbol_funnel.py`, DEFAULT 프로필 MCP 도구 `get_kr_symbol_funnel(symbols, date=None, sessions=None)`(무게이트, KR 레인 allowlist
  `spec:kr-symbol-funnel`). CLI 와 MCP 는 같은 `service.trace` 의 같은 행을 낸다(`render.payload`: `rows`·`summary`).
- **세션**: `nxt_pre`(NTX 08:00–08:50), `regular`(KRX 09:00–15:30), `nxt_after`(NTX 15:40–20:00), KST. 한 호출 최대 30종목.
- **단계(순서)와 행**: `nxt_eligibility`, `collection_target`, `first_minute`, `candidate_scoring`, `level_plan`, `trigger_order`, 그리고 `verdict`.
  행 키는 `symbol, date, session, stage, state, reason, known_at, missing_source, detail`. `state` ∈ `passed`·`blocked`·`unknown`·`not_reached`.
  `blocked` 의 `reason` 은 닫힌 다섯 — `not_targeted | delayed | condition_not_met | policy_hold | order_unfilled`. `unknown` 은 `reason="unknown"` 이고
  `missing_source` 가 답을 줄 소스를 이름으로 댄다(비면 거부). `verdict` 는 `passed` 가 아닌 첫 단계(`detail.blocking_stage`)이고 전부 통과하면 `passed`(= 샀다).
- **단계 규칙**: ① `nxt_eligibility` — NXT 세션만 `kr_symbol_universe.nxt_eligible`(false=`not_targeted`, NULL·행 없음=`unknown`). ② `collection_target` — 저장된
  분봉 행(`public.kr_candles_1m`, backfill·promote 배치 제외)이 있으면 통과, 같은 venue·세그먼트에 다른 종목 행이 있는데 이 종목에 행도 저장된 출처
  (pick log·최초 포착·보유 스냅샷·고정 목록)도 없으면 `not_targeted`, 출처는 있는데 행이 없으면 `unknown`(수집기 `targets_report` 는 저장되지 않는다), 그 구간에 어떤 종목 행도 없으면 `unknown`.
  ③ `first_minute` — 첫 닫힌 분의 수신 지연(`first_receipt − (first_bar+1분)`) > 600초면 `delayed`, 행 없음은 `unknown`; 첫 호가 시각은 `--book-tape-dir`(CLI, NXT 세션만)를 줄 때만 `detail` 에 붙는다.
  ④ `candidate_scoring` — 세션 종료 전에 저장된 KR 점수 회차: 당일 회차에서 순위가 있으면 통과, 최신 회차 매수판에 없으면 `not_targeted`, 제외·시장위험이면 `policy_hold`,
  `below_minimum_readiness` + 대기 뉴스면 `delayed`(hk 8014), 필수 요인 결측 등은 `unknown`(요인 이름을 소스에 적는다), 회차가 없으면 `unknown`(실패한 시도는 저장되지 않는다, hk 8012).
  ⑤ `level_plan` — 세션 종료 전에 관측된 해당 시장(`kr`/`kr_nxt`)의 유효 계획: `active` 통과, `watch` 는 `vocabulary.PLAN_WATCH_REASON` 로 정책성(`policy_hold`)·지연(`delayed`)·데이터 결측(`unknown`)으로 접고,
  배치는 있는데 계획이 없으면 `not_targeted`, 배치가 없으면 `unknown`. ⑥ `trigger_order` — `active` 계획만: hk 7974 `evaluate_plan_ids`(수집 연속성 규칙 그대로, 평가 시각 = min(지금, 세션 종료 + 30분))의 결과로
  미접촉·연속 증명 → `condition_not_met`, 연속 미증명 → `delayed`, 접촉은 체결이 아니다(`touch, not a fill`). 세션 구간의 매수 주문 기록(kis/kiwoom 모의·kis/toss 실계좌 원장의 `filled_qty`·상태, E1 child)이 있으면 — `review.execution_ledger` 는 읽지 않는다(원장 raw SQL 금지 가드, #1175; 체결 증거는 주문 원장의 `filled_qty` 뿐이라 원장 부킹 전의 체결은 보이지 않는다):
  체결 → 통과, 열림·부분·거절(브로커)·취소 → `order_unfilled`, E1 거부 → `policy_hold`; 접촉했는데 주문 기록이 없으면 `unknown`.
- **원칙**: 저장된 근거로 증명되지 않는 것은 `unknown` + 소스 이름이며 0·미체결·미접촉으로 채우지 않는다. `known_at` 은 우리가 처음 받은 시각(수신·저장)이다.
- **실행(운영 데이터)**: `DATABASE_URL=<reader> uv run python -m scripts.kr_symbol_funnel --date YYYY-MM-DD --symbols 005930,000660 [--sessions nxt_pre,regular] [--format md|json] [--out NEW_FILE] [--book-tape-dir DIR]`.
  로컬·CI 테스트는 DB 에 닿지 않고(`tests/services/kr_symbol_funnel/`, `tests/scripts/test_kr_symbol_funnel_cli.py`, `tests/mcp_server/test_kr_symbol_funnel_tool.py`), 실데이터 표는 배포된 이미지로 설계 세션이 pi 에서 돌린다.
- `level_plans.outcomes.evaluate_plan_ids` 는 `read_outcomes` 에서 꺼낸 함수다(동작 불변, 호출자가 스냅샷을 소유).

### KR 사례 회고 스크립트 (hk 7995)

`scripts/kr_case_retro.py`는 종목·거래일별 KR 사례 회고 표(각 입력이 우리에게 알려진 시각, 후보 점수 회차 행, 분봉 수집 범위,
일봉, 레벨 플랜 존재 여부, hk 7589 세션 재생 요약)를 저장된 데이터에서 다시 만드는 읽기 전용 도구다. 모든 질의는
`REPEATABLE READ READ ONLY` 트랜잭션 하나의 SELECT뿐이며(`tests/scripts/test_kr_case_retro.py`가 질의 집합·트랜잭션 순서·
주문/브로커 import 부재를 고정), 쓰기·스케줄러·MCP 연결이 없다. 저장된 데이터가 답하지 못하는 값은 0이 아니라 `unknown`과 그 출처로
표시한다. 첫 보고서: `docs/research/kr-case-retro-2026-12-01.md`.

### Scored add-on sizing (hk 8080)

The scoring run records sizing under `add_on_comparison.accounts[account_ref].add_ons[symbol]`.
The KR-only `daily_plan.no_add_floor_pct` verdict and the ranking against new buys and
cash take precedence. A rejected row retains its closed reason and zero amount.
Only the winning add-on gets a sizing record.

The scoring rule budgets estimated loss at `daily_plan.add_on_estimated_loss_budget_pct`
of the account's net assets in the plan's quote currency (0.5% under
`decision/2026-12-02/at-addon-loss-budget-0p5`). It deducts reserved loss for the
same plan, then divides the remainder by the loss per unit at the first entry
ceiling. The estimate uses the higher of the plan's stop and close invalidation,
the existing level-plan slippage bound, and the scoring round-trip cost. Both
tranches share the resulting quantity ceiling, which also respects confirmed
orderable cash and the existing remaining symbol and sector notional caps. The
quantity rounds down to the market step. The second condition requires the first
fill and an unchanged thesis.

The account comparison reports marked holdings, open buy and sell notional, and
aggregate estimated loss where supported by the scoring inputs. A pending sell
leaves current exposure intact. Cash from a fill enters sizing when the next run
has confirmed orderable cash. Aggregate risk is informational. Under the rule-only
scope, the
existing live valuation snapshot supplies net assets and valuation cash, but
does not prove orderable cash or open orders. Unknown inputs remain null and
size the add-on at zero with a reason. Sizing is scoring evidence.

### Upbit add-on account plan (hk 8467)

**Storage label only (저장 라벨 전용).** `add_on_plan` places, approves, sizes and
blocks no order, changes no score, rank, weight or cap, and no order, proposal or
reserve-net path reads it. Upbit runs store it on buy-board `add_on` rows; KR, US,
Binance and new-entry rows carry none. The candidate-scoring v1 read API serves
`add_on_plan` on every board row, null where none was stored, including older runs.

- **Add-on quantity.** The latest live Upbit buy level plan proven before the
  cutoff (active, unexpired, `limit_at_plan` or `limit_zone`): its quantity, its
  price ceiling `price_upper` as the entry price and its invalidation price. The
  hk 8080 sizing stays as it is and is not the quantity here. A missing plan is
  `no_add_on_plan`; unusable levels are `plan_levels_unknown`.
- **Account effect**, per account holding the coin. The mark is the run's daily
  close. KRW cash (balance plus locked) comes from the same holdings observation.
  Cash locked by open buy orders is therefore counted and open orders are not
  subtracted. It is null as `cash_unknown` (missing, invalid or duplicated) or `cash_stale`
  (older than two days). One unpriced holding makes both weights null as
  `holding_price_missing`, listed in `unpriced_holdings`. Cost is the Upbit
  round-trip 15 bp, applied in full. `cash_after = cash - qty*entry*(1+cost)`; a
  negative value is shown with `insufficient_cash` and no weight after.
  `weight_after = (held+qty)*mark / (cash_after + holdings at mark + qty*mark)`.
  `invalidation_loss = (held+qty)*(mark-invalidation) + (held+qty)*mark*cost`,
  with no slippage added; it is null as `mark_at_or_below_invalidation` when the
  mark is already there. Unknown is null with a closed reason, never 0.
- **Weight cap.** The policy has no per-coin cap. The design lane's decision for
  hk 8467 reuses `portfolio.sector_cluster_cap_pct` (10%) with one coin counting
  as one cluster. The value is unchanged, the key stays advisory for its other
  consumers, and each row records it as `weight_cap.source`.
- **Quote check.** The latest stored hk 7356 order book received within 30 seconds
  before the cutoff verifies the quote only when that row is executable. No fill
  evidence of any kind is read, so order tests and virtual, mock or shadow fills
  never count as real fills.
- **Conflict, with no winner.** `conflict` keeps the add side (`add_on_ranked`,
  `level_plan_buy`) beside the exit side: `sell_board_reduce` (the same run's
  ranked sell row with `reduce_basis` above 1/2; every holding is on that board,
  so membership alone is no signal), `mechanical_loss_cut` (the latest recorded
  shadow or live decision before the cutoff whose stop is above the run price;
  the lot it was recorded for is not matched) and
  `plan_stop_breached` (the stored best bid at or below the live buy plan's higher
  of stop and invalidation, or the live reduce plan's level; a stale or
  unavailable book gives no bid). A run price already at or below a plan level
  creates no add-on row at all (hk 8080 `below_invalidation`).
- **Status**, first match: `blocked_by_conflict`; `held_by_weight` (the existing
  weight in any account is above the cap); null with `status_reason` when the plan,
  cash, a weight, the cap or the loss is unknown or cash is short;
  `wait_quote_check`; `ready`.
- **Limit.** Nothing schedules an hk 7356 book capture at the scoring cutoff, so a
  row without a stored book in the window reads `wait_quote_check`.

### Upbit 추가매수 세 방식 회고 (hk 8495)

`scripts/upbit_addon_arm_retro.py --from … --to … --conditions F [--out 새 파일]`는 KRW-BTC·ETH·XRP·SOL·LINK의
고정 조건표(`docs/research/8495-upbit-addon-conditions-2026-12-05.json`)로 가격 접촉 매수(A), 확정 15분봉 회복 뒤
재시험 매수(B), 현금 유지(C)를 같은 금액·비용(편도 0.05%, 편마다 1틱)으로 비교하는 읽기 전용 도구다.
`REPEATABLE READ READ ONLY` 스냅샷의 SELECT뿐이며 주문·스케줄·MCP 연결이 없고 레벨 플랜·점수를 바꾸지 않는다.

- 입력은 `public.crypto_candles_1m`(Upbit spot)의 1분봉이다. 신호 판단은 `봉 마감 + decision_lag_seconds`까지
  최초 수신(`greatest(ingested_at, coalesce(source_event_at, ingested_at))`)한 봉만 쓰고, 수익·추가 하락은 평가 시각까지
  수신한 봉을 쓴다. 15분봉은 UTC 정렬 15분 전부가 있고 닫혀야 하며, B의 재시험 봉은 회복을 알게 된 시각 뒤에 시작해야 한다.
- B의 취소: `decided_at`부터 해당 코인의 `day_low`·`hold_off_line` 하회, 알트는 BTC `day_low` 하회. 같은 분이면 취소가 이긴다.
- 첫 사건 앞의 빈 분(무체결 생략과 수집 누락을 구분하지 못한다)은 `data_missing`이다. 1h·24h·추가 하락은 아직 닫히지
  않았으면 `window_open`, 빈 분이면 `data_missing`이고 0으로 채우지 않는다.
- 봉이 가격에 닿은 것은 `virtual_fill`이지 체결이 아니다. 실체결은 `execution_ledger_in_effect()`의 Upbit 실계좌 행을 따로
  나열하며 어느 방식에도 귀속하지 않는다. 거절 기록을 읽지 않으므로 `policy_blocked`는 내지 않는다.

### KOFIA FreeSIS 일별 통계 — 증시자금·신용공여·대차거래 (hk 8200)

`scripts/collect_kofia_freesis.py`는 금융투자협회 FreeSIS(`https://freesis.kofia.or.kr`)의 공개 JSON 서비스에서 세 시계열을 읽어 추가형 표에 쌓는 수동 수집기다. 요청·응답 형태와 serviceId 별 실측은 `docs/research/7290-kofia-freesis-services.md` 가 정본이다. 기본은 드라이런이며 드라이런은 DB 세션도 애플리케이션 설정도 열지 않는다(`--series`, `--from/--to`, `--backfill`, `--sample`, `--commit`). 종료 코드 0 모두 성공, 1 어느 시리즈든 실패, 2 입력 오류. 스케줄 등록·점수 입력·주문 경로 연결은 없다.

- **HTTP 클라이언트 규칙**: `httpx` + 일반 데스크톱 Chrome `User-Agent` + 사이트 앱이 보내는 `Referer`, 쿠키·JavaScript 없음, 리다이렉트를 따르지 않음, 요청 사이 1.1초 이상. 닫힌 URL 하나(`POST /meta/getMetaDataList.do`)만 부른다. 리다이렉트·`X-BotManager-Location`·빈 본문·비 JSON 은 닫힌 실패 종류(`redirect_refused`·`bot_denied`·`empty_body`·`not_json`·`bad_shape`·`http_status`·`transport`·`timeout`)로 보고하고 다른 방식으로 다시 시도하지 않는다. 🔴 BotManager 도전 해결, 봇 탐지 스크립트 실행, 브라우저 쿠키 수집, TLS 핑거프린트 위장, 로그인은 하지 않는다. 이 규칙은 `tests/services/test_kofia_freesis_client.py` 가 고정한다.
- **시리즈(닫힌 목록 `series.ALL_SERIES`)**: `market_funds` = 증시자금추이 `STATSCU0100000060`(1998-06-18부터), `credit_balance` = 신용공여 잔고 추이 `STATSCU0100000070`(1998-07-01부터, 유가증권/코스닥 구분 있음, 결제일 기준), `securities_lending` = 대차거래추이 `STATSCU0100000140`(2008-10-20부터, 시장 전체 `전체` 행만). 공매도 통계는 FreeSIS 메뉴에 없다. 증분 실행의 기본 창은 최근 14일이고 `--backfill` 은 시리즈마다 문서화된 시작일부터 366일 창으로 나눠 읽는다.
- **단위**: 금액 열은 요청에 `tmpV40=1`(단위 나눗수)을 보내 원 단위 정수로 받는다. 이 값을 빼면 공급자가 금액 열을 `null` 로 준다. 주수는 `tmpV41=1`. 비율 열은 퍼센트이며 공급자가 소수 첫째 자리로 반올림한다. 모든 숫자는 `Decimal` 로 읽는다(JSON 부동소수 경유 없음).
- **저장(`kofia_market_funds_daily`·`kofia_credit_balance_daily`·`kofia_securities_lending_daily`, 마이그레이션 `20261203_hk8200_kofia_freesis`, 추가형)**: 키 `trade_date` = 공급자 날짜 그대로, 값 열은 nullable `Numeric`, `null_reasons` JSONB, `source='kofia_freesis'`, `first_received_at`. 유일한 writer 는 `app/services/kofia_freesis/store.py` 이고 `ON CONFLICT DO NOTHING` 이라 재실행은 0행이며 최초 `first_received_at` 을 바꾸지 않는다. 한 시리즈는 모든 창을 읽은 뒤 한 번에 쓴다(어느 창이 실패하면 그 시리즈는 아무것도 쓰지 않고 다른 시리즈는 계속한다).
- **NULL 은 사유가 있다, 0 으로 채우지 않는다**: `provider_null`(공급자가 null), `not_provided`(키 없음), `unparsable`(숫자가 아님), `before_provider_coverage`(화면 각주가 집계 시작일을 밝힌 열 — 실제 반대매매금액·비중은 2006-04-14, 신용융자 코스닥은 2002-05-02 — 의 시작 전에 공급자가 보낸 0). 그 밖에 공급자가 보고한 0 은 0 이다(예: 청약자금 대출). 요약 행(`합계`·`평균`), 문서화된 시작일 이전 행, 날짜가 아닌 행, 같은 응답의 중복 날짜, 시장 전체가 아닌 대차 행은 저장하지 않고 보고서에 센다.
- 🔴 **빈 응답은 조용한 시장이 아니다**: 요청 창 하나가 10일 이상인데 그 창이 0행이면(다른 창에 행이 있어도) 그 시리즈는 `no_rows` 실패(종료 코드 1)이고 아무것도 쓰지 않는다. 요청 형태가 깨졌을 때 정상 빈 날로 읽히지 않게 한다.
- **PIT**: `trade_date` 는 공급자 날짜이고 우리 수신 시각이 아니다. 공급자 발표 시각은 응답에 없다. 신용공여는 결제일 기준이라 같은 실행에서 증시자금보다 하루 늦은 날짜까지만 온다. 🔴 한계: 이미 저장된 날짜를 공급자가 나중에 고쳐도 이 표는 최초 값을 유지한다(개정 이력 없음). 증시자금 6열·신용공여 8열·대차 4열의 열 번호(`TMPV<n>` = 헤더 `H00<n>`)는 화면 헤더 순서로 정했고 신용공여는 합계 일치(전체 = 유가증권 + 코스닥)로도 확인했다.
- **경계**: 패키지는 브로커·주문·원장·승인·MCP·라우터·태스크 모듈을 import 하지 않는다(`tests/services/test_kofia_freesis_parse.py` 의 import 폐쇄 검사). 마이그레이션은 UPDATE·DELETE·TRUNCATE 를 모든 역할에 거부하는 트리거를 두고 `at_app` 에 조건부 `SELECT, INSERT` 만 준다(하드룰 18, 역할이 없는 개발·CI DB 는 건너뜀). downgrade 는 행이 있으면 거부한다. hk 6786 의 네이버 예탁금·신용잔고 표(`kr_market_deposit_credit`, 단위 억원)는 건드리지 않았다. 두 소스의 정의가 같은지는 확인하지 않았다.
- **DAG 사본**: `deploy/dagu/at-kofia-freesis/`(평일 19:40 KST, 최근 14일 `--commit`)는 등록하지 않는 복사본이다. 등록은 설계 세션이 한다.
- **테스트**: `tests/services/test_kofia_freesis_parse.py`·`test_kofia_freesis_client.py`·`test_kofia_freesis_db.py`(CI), `tests/test_kofia_freesis_cli.py`·`test_hk8200_kofia_freesis_migration.py`, `tests/scripts/test_dagu_kofia_freesis.py`. 픽스처 `tests/fixtures/kofia_freesis/` 의 값은 모두 지어낸 것이다.

### KR 확정 신호 v1 — 52주 신고가·거래량 급증·상대강도 (hk 8600)

Quantus(https://www.quantus.kr/signal)류의 발견 기능 1단계다. 저장된 AT 데이터만으로 KR 확정 일봉 신호 셋을 계산해 버전이 붙은 추가 전용 표에 쌓는다. 나중에 같은 정의로 다시 돌리고 1·5세션 결과를 붙일 수 있게 하는 것이 목적이다. 🔴 관측 전용이다: 주문·점수 가중치·순위·정책·승인 경로에 연결하지 않는다. `decision/2026-12-14/at-signals-screeners-to-barlab`에 따라 확정 신호의 계산·기록은 barlab 데스크톱이 맡고(hk 8967·8968), AT에는 읽기 API와 장중 잠정 신호(hk 8601)만 남는다. 보드 화면(hk 8602)·섹터/수급 탭·US는 범위 밖이다. 코인 확정 신호(hk 8773)는 다음 단계까지 AT가 계산·기록한다. 비교 결과와 공개 정의 출처는 `docs/research/8600-kr-signals-vs-quantus.md`.

- **표면**: `app/services/kr_signals/`(`definitions` 정의 데이터, `rules` 순수 규칙, `pipeline` 확정 봉 조립·세션 창 등 공유 헬퍼(daily_indicators·코인 계획이 사용), `store` 코인 확정·정의·잠정 writer, `reader` 읽기), 라우터 `app/routers/kr_signals.py`, CLI `scripts/kr_signals.py`(`--market coin` 확정과 `--provisional` 잠정만; `--market kr` 확정은 barlab 이관으로 거부). AT의 확정 신호 Dagu 사본 `deploy/dagu/at-kr-signals/`은 hk 8968에서 제거했다 — 등록된 일간 작업은 barlab 쪽이다.
- **정의 v1 — 퀀터스 공개 정의 기반** (`DEFINITIONS_V1`, `basis='specified'`): `high52`는 최대 252세션의 고가를 쓰며 이력이 200세션 미만이면 판정하지 않는다. near는 종가가 고가의 95~100%, breakout은 신호일 포함 최근 3세션에 직전 최대 252세션의 고가를 넘었고 종가가 고가의 97~100%인 경우다. `vol` surge는 신호일 거래량이 직전 20세션 평균의 1.8배 이상, breakout은 surge와 함께 당일 고가가 직전 20세션 최고가를 넘고 종가가 당일 고가의 98% 이상인 경우다. `rs`는 2·R3개월 + R6개월 + R9개월 + R12개월을 판정 가능한 KR 종목 내 mid-rank 백분위(1~99)로 변환하며 leader는 90 이상이다. 달력 기준 수익률 기준일이 휴장이면 직전 KRX 세션을 쓰고 1년 이력 미만은 판정하지 않는다. 정의의 키는 `(name, version)`이며 params 내용 해시를 저장한다. 같은 버전의 값이 바뀌면 저장소가 `DefinitionDrift`로 거부한다. 정의를 바꿀 때 새 버전을 추가하며 이전 이벤트는 해당 정의와 함께 읽을 수 있다.
- **universe·입력**: `kr_symbol_universe`의 활성 KOSPI/KOSDAQ `security_type='STOCK'`(`universe_basis`에 기록; 과거 세션에 현재 목록을 소급해 쓴 값이다). 봉은 `public.kr_candles_1d` KRX venue의 **확정 봉**만 쓴다(hk 7647/8568/7095): 마지막 쓰기가 세션 다음 KST 날짜 이후이면 확정이고, 세션 당일에 쓴 봉은 세션 뒤에 받은 `krx_official_daily` 행이 같은 종가·거래량을 보일 때만 확정으로 인정한다. 신호일과 비교 창의 각 확정 봉에 같은 기준을 적용한다. 저장 시가가 공식 시가와 일치하고 유효한 공식 OHLC가 있으면 공식 고가·저가·종가를 함께 적용한다(치환 시 `close_source`에 기록). 시가가 일치하고 양수인 공식 종가가 저장 종가와 다른데 유효한 공식 OHLC가 없으면, 그 봉이 필요한 신호는 `official_close_conflict`로 판정 불가이며 실행 입력 계수에 충돌 봉 수를 기록한다. 오늘 이후·미확정 세션은 거부한다(`session_not_settled`).
- **판정 불가**: 모든 종목을 판정하거나 닫힌 사유로 판정 불가로 센다 — 신호 없음으로 세지 않는다. 사유: `insufficient_history`(창에 필요한 세션이 종목의 첫 저장 봉보다 앞섬), `missing_session_bar`(첫 저장 봉 뒤의 세션에 봉이 없음), `unsettled_bar`, `official_close_conflict`, `invalid_bar`, `halted_suspect`(`halt_detection.classify_bars` 재사용: 3세션 연속 죽은 봉), `trading_suspended`, `delisted`, `no_volume`. 필요한 세션 중 하나라도 봉이 없으면 판정하지 않는다(앞 값으로 채우지 않는다).
- **실행 거부**: 세션이 거래일이 아니면 `not_a_session`, 확정되지 않았으면 `session_not_settled`, 달력을 판독하지 못하면 `calendar_unknown`, 정지·상장폐지가 아닌 활성 종목 중 신호 세션의 확정 봉이 있는 비율이 95%(`MIN_SESSION_COVERAGE`) 미만이면 `collection_incomplete`. 거부된 실행은 아무것도 쓰지 않는다(rs 백분위가 일부 universe에서 틀리고, 최초 포착 시각은 다시 쓰지 않기 때문이다).
- **표(추가 전용, 마이그레이션 `20261209_hk8600_kr_signals`)**: `research.kr_signal_definitions`(이름·버전·params·params 해시·basis·출처 및 구현 기준, 유일 `(name, version)`), `research.kr_signal_runs`(세션 날짜·`computed_at`(DB 시계)·`input_basis_at`(창 안 확정 봉 중 가장 늦은 `ingested_at`)·`last_good_receipt_at`(신호 세션 확정 봉의 가장 늦은 수신 시각. 최초 수신 시각이 없는 레거시 봉은 `ingested_at`을 쓰고 공식 행으로 확정·치환한 경우 그 수신 시각도 반영)·`definition_versions`·`backfilled`(신호 세션이 실행일 기준 가장 최근 확정 세션이 아니면 true)·`universe_basis`·`counts`·`undeterminable`(신호→사유→종목)), `research.kr_signal_events`(세션·신호·`definition_version`·종목·단계·`signal_values`(정확한 십진 문자열)·`first_captured_at`·`run_id`·`backfilled`, 유일 `(session_date, signal, definition_version, symbol, stage)`, 단계 CHECK는 신호별). 삽입은 `ON CONFLICT DO NOTHING`이라 **같은 세션 재실행은 이벤트를 0행 추가하고 첫 실행의 `first_captured_at`을 바꾸지 않는다.** 세 표는 UPDATE·DELETE·TRUNCATE를 모든 역할에 트리거가 거부한다(`restrict_violation`). `at_app`에는 조건부 SELECT·INSERT와 시퀀스 권한만 주고, `at_factortrail_reader`에는 이 세 표의 SELECT만 명시 목록으로(그룹 역할과 `factortrail_board_login`이 모두 있을 때만, 없으면 경고 후 건너뜀) 준다. downgrade는 세 표를 잠그고 행이 하나라도 있으면 거부한다.
- **barlab 쓰기 (hk 8967·8968)**: `decision/2026-12-14/at-signals-screeners-to-barlab`에 따라 barlab 데스크톱은 `at_barlab_writer`를 상속한 전용 로그인(`barlab_writer_login`, `AT_PI_WRITE_DSN`; 읽기는 `AT_PI_READ_DSN`의 `at_barlab_reader` 로그인)으로 `public.kr_signal_definitions`·`public.kr_signal_runs`·`public.kr_signal_events`에 SELECT·INSERT와 그 시퀀스 USAGE·SELECT만 가지며(hk 9031: `public.kr_market_temperature`·`public.technical_rating`에도 SELECT·INSERT만, 시퀀스 없음), , INSERT 전용 트리거 규칙과 `first_captured_at` 보존은 그대로다 — 절차는 `docs/runbooks/barlab-postgres-writer.md`. AT의 `scripts.kr_signals --commit` 확정 쓰기와 `deploy/dagu/at-kr-signals/` 사본은 hk 8968에서 은퇴했다.
- **CLI** `python -m scripts.kr_signals --market coin [--date YYYY-MM-DD] [--commit | --dry-run]`: 코인 확정 신호는 기본 드라이런이고 `--commit`만 `research.coin_signal_*`에 쓴다(hk 8773). `python -m scripts.kr_signals --provisional [--as-of ISO8601_WITH_OFFSET] [--commit]`은 장중 잠정 신호를 기록한다. `--market kr`의 확정 모드는 없다 — barlab이 `public.kr_signal_*`를 쓰므로 인자 조합 자체를 거부한다. 과거 날짜는 `backfilled=true`로 표시한다. 종료 코드 0 정상, 2 거부(JSON으로 사유 출력 또는 인자 오류). 스케줄 등록은 하지 않는다.
- **읽기 API** `GET /trading/api/kr-signals?date=YYYY-MM-DD[&signal=high52|vol|rs][&stage=…][&limit=1..500][&offset=…][&version=vN]`: 후보 점수 읽기 게이트(`CANDIDATE_SCORING_ENABLED` 기본 off → DB 접근 전 404, 토큰 미설정·`X-Candidate-Scoring-Read-Token` 누락 403, 불일치 401, 세션 쿠키 대체 불가)와 kr-swing과 같은 `AuthMiddleware` 분기다. 모르는 `stage`는 422. 응답 `schema_version="kr-signals/v1"`, `run`(위 실행 행 메타와 그 날짜의 `run_count`), `counts`(신호×단계 건수), `total`·`limit`·`offset`, `candidate_scoring_run`(최신 KR 후보 점수 회차의 `run_id`·`cutoff_at`·`stored_at`), `signals[]`: `symbol`·`name`·`exchange`·`signal`·`stage`·`definition_version`·`values`·`first_captured_at`·`run_id`·`backfilled`·`candidate`(`in_latest_run`·`board`·`rank`). 기본 버전은 그 날짜의 최신 실행이 쓴 `definition_versions`다. `version`을 지정하면 해당 버전(및 지정된 신호)에 맞는 최신 실행의 메타데이터를 반환한다. 한 응답의 실행·집계·이벤트·후보 점수는 읽기 전용 REPEATABLE READ 스냅샷을 공유한다. 후보 점수 존재는 최신 KR 점수 회차의 `buy`·`sell` 보드를 읽어 정하고(둘 다 있으면 `buy`), 순위가 정수가 아니면 `rank=null`이다. 읽기 전용이며 쓰기·브로커·주문 import가 없다.
- **테스트**: `tests/services/kr_signals/`(`test_kr_signals_rules.py` 신호별 near/breakout/none/판정 불가 사유, `test_kr_signals_pipeline.py` 확정 봉·공식 종가, `test_kr_signals_definitions.py` 해시 고정·v2 공존, `test_kr_signals_migration_and_store.py` 마이그레이션 모양·트리거·권한·downgrade 거부·store, `test_kr_signals_reader_and_gate.py` 게이트·응답 모양, `test_coin_signals.py` 코인 계획), `tests/scripts/test_kr_signals_cli.py`. `test_kr_signals_db.py`는 PostgreSQL이 필요해 CI에서만 돈다(코인 표 왕복·트리거 거부·재실행 0행·정의 드리프트 거부·kr 읽기 유지; `public.kr_signal_runs`/`events`는 barlab 쓰기라 테스트가 직접 INSERT로 시드한다).
- **알려진 한계**: 확정 신호의 일간 실행은 barlab 데스크톱 작업이 담당하므로 AT 쪽 실행 시각 제약(공식 종가 수집 전 실행)은 barlab 일정이 관리한다. 같은 세션을 다시 돌려도 이미 저장된 이벤트의 값과 `first_captured_at`은 바뀌지 않고, 단계가 달라지는 신호는 다른 단계의 새 이벤트로만 추가된다(같은 종목·날짜에 두 단계가 함께 남을 수 있다). 공개 정의를 구현한 결과와 Quantus 보드의 차이는 연구 문서에 기록했다.

## KR 200일 돌파 전향 기록 (hk 8231)

운영자 결정 `decision/2026-12-03/at-kr-swing-200d-hypothesis`에 따른 사전등록 규칙을 **기록만** 한다. 주문·점수·승인·정책 경로와 연결하지 않으며, 보드 UI·코퍼스 재생(hk 8230)은 범위 밖이다. 규칙 상수는 `app/services/kr_swing/rules.py`에 한 번만 둔다(`RULE_VERSION = kr-swing-200d-v1`).

- **신호(group A)**: 확정 KRX 종가 > 직전 200세션 최고 고가, AND SMA20 > SMA60 > SMA120(확정 종가 기준), AND 최근 20세션 거래대금 중앙값 ≥ 3,000,000,000 KRW. group B = 돌파 조건만. group C = 같은 세션의 A와 같은 수의 대조군으로, 20세션 수익률 순위와 거래대금 순위의 합이 낮은 순서(동률은 종목 코드)이며 A 종목은 제외한다. 표시 점검 종목 `267260`·`034020`은 기록하되 `display_only=true`로 표시하고 대조군 풀과 A 수에서 뺀다.
- **확정 시각(capture_time)**: 신호 종가와 평가에 사용한 201개 KR 봉의 가용 시각 중 가장 늦은 값이다. 각 `kr_candles_1d` 봉은 알려진 `first_received_at`과 `ingested_at` 중 늦은 시각을 쓰고, 레거시 `first_received_at IS NULL` 행은 `ingested_at`을 쓴다. 같은 세션의 공식 종가(`public.krx_official_daily`)가 있으면 그 행의 `first_received_at`도 함께 반영하며, 출처가 다른 종가에서는 공식 종가를 쓴다. 따라서 평가 입력의 최근 수정이 다음 정규장 개장 뒤라면 그 시각이 `capture_time`이 되어 다음 개장 진입을 허용하지 않는다.
- **첫 진입 가능 시각(first_enterable_at)**: 다음 XKRX 정규장 개장 09:00 KST. `capture_after_open`이 참이면 확정이 개장 뒤에 도착했다는 뜻이므로 조건에 표시한다(결과는 여전히 다음 개장 시가 기준).
- **결과(outcome)**: 진입은 다음 정규장 시가이며 시가가 신호 종가의 +3%를 넘으면 `unfilled_gap`이다. D+1/D+5/D+20 순수익률은 왕복 25 bp를 뺀다. 첫 도달은 20세션 창에서 목표 +10%·손절 -7%를 일봉 고가/저가로 본다. 같은 봉에서 둘 다 닿으면 `unresolved`다. 호라이즌은 그 세션 봉이 확정되고 연속으로 존재할 때만 쓴다. 보류 중인 호라이즌은 행이 없고 조회에서는 `observing`이다. 0이나 추정으로 채우지 않는다.
- **수집 완료 기준(hk 8231 consult 8231-e2d10657; hk 8270)**: 세션을 claim하기 전에 유니버스의 모든 활성 종목이 (a) 그 세션의 정산된 봉이 있거나 (b) 문서화된 무봉 처분(거래정지 `krx_trading_suspended`, 상장폐지 `delist_date`, 또는 양 시장의 `krx_official_daily_market_completions` 증거가 각각 존재하고 `row_count > 0`·`rejected_count = 0`일 때 공식 목록에서 부재하거나 `full_day_zero_volume = true`)이어야 한다. 하나라도 설명되지 않으면 `collection_incomplete`로 거부하고 아무것도 claim하지 않는다. 공식 목록은 수집기가 세션 다음 날 이후 받은 시장 응답에서 행 수와 거부 행 수를 같은 트랜잭션으로 쓴 증거로만 완전성을 인정한다. 행 수나 시계만으로 완료를 추정하지 않으며 과거 행은 증거가 아니다. 빈 코호트도 모든 종목이 설명된 완료 수집이면 claim한다.
- **정산 증거**: 봉의 최근 쓰기(`ingested_at`)가 세션 날짜보다 늦은 KST 날짜이면 정산된다. 최초 수신(`first_received_at`)은 정산 여부를 바꾸지 않으며, 최근 쓰기가 세션 당일이면 최초 수신 시각과 무관하게 정산하지 않는다. 완전한 직전 201세션 평가 창에서 최초 수신이 없거나 세션 당일이고 최근 쓰기가 이후인 봉 수를 `settled_by_later_write`로 센다. 빠진 세션은 `incomplete_history`로 세어 그 종목만 제외한다.
- **진입 결정과 발행**: 신호마다 다음 정규장 시가 결정(`filled`|`unfilled_gap`)을 `research.kr_swing_entries`(신호당 한 행, 삽입 전용)에 한 번만 저장하고, 이후 모든 호라이즌과 첫 도달은 그 결정을 쓴다. 시가가 0 이하이면 결정은 보류(`pending`)다. 호라이즌 행은 그 호라이즌의 세션이 정산되는 대로 따로 발행된다.
- **유니버스**: `kr_symbol_universe`의 활성 KOSPI·KOSDAQ `STOCK`(현재 행 기준, `universe_basis=kr_symbol_universe:current_row_at_record`). 과거 세션에 오늘의 목록을 소급하지 않는다. 행 기록은 세션 다음 날부터 가능하다.
- **저장**: `research.kr_swing_signals`(규칙 버전·세션·종목·그룹 유일)와 `research.kr_swing_outcomes`(신호·종류·호라이즌 유일). 두 표 모두 추가 전용이며 UPDATE·DELETE·TRUNCATE를 모든 역할에서 거부한다. 쓰기는 `app/services/kr_swing/store.py` 하나이고 `ON CONFLICT DO NOTHING`이라 재실행은 0행이다. `at_app`은 조건부 SELECT·INSERT, `at_factortrail_reader`는 조건부 SELECT(두 표를 명시해 허용, hk 7788 규칙). 다운그레이드는 행이 있으면 거부한다. 마이그레이션 `20261204_hk8231_kr_swing`.
- **barlab 쓰기 (hk 9036)**: `decision/2026-12-14/at-signals-screeners-to-barlab`에 따라 barlab는 `at_barlab_writer`를 통해 `public.kr_swing_signals`·`public.kr_swing_outcomes`·`public.kr_swing_entries`·`public.kr_swing_sessions`에 SELECT·INSERT, `public.kr_swing_signals_id_seq`·`public.kr_swing_outcomes_id_seq`에 USAGE·SELECT를 조건부로 가진다(그룹이 없으면 경고 후 건너뜀). 마이그레이션 `20261214_hk9036_barlab_swing`, 절차는 `docs/runbooks/barlab-postgres-writer.md`.
- **barlab 쓰기 (hk 9044)**: 같은 결정에 따라 `at_barlab_writer`는 `public.daily_indicators`, `public.kr_screener_runs`, `public.kr_screener_rows`, `public.kr_grade_runs`, `public.kr_grade_rows`에 SELECT·INSERT만 가진다. 이 다섯 표에는 identity·serial 열이 없어 시퀀스 권한이 없다. `public.daily_indicators`의 reader SELECT는 hk 8897에서 이미 부여했으며, `at_barlab_reader`에는 나머지 네 표의 SELECT만 추가한다. 각 그룹과 전용 로그인(`barlab_writer_login`, `barlab_reader_login`)이 모두 있을 때만 권한을 주며, 없으면 경고 후 건너뛴다. 마이그레이션 `20261215_hk9044_barlab_grants`, 절차는 `docs/runbooks/barlab-postgres-writer.md`.
- **barlab snapshot writer (hk 9058)**: `at_barlab_reader` gets SELECT on `public.invest_screener_snapshots`. `at_barlab_writer` gets SELECT, INSERT, USAGE·SELECT on `public.invest_screener_snapshots_id_seq`, and column-level UPDATE only on `latest_close`, `prev_close`, `change_amount`, `change_rate`, `consecutive_up_days`, `week_change_rate`, `closes_window`, `daily_volume`, `daily_turnover`, `market_cap`, `market_cap_source`, `market_cap_snapshot_date`, `support_price`, `support_kind`, `support_strength`, `dist_to_support_pct`, `support_computed_at`, `source`, `computed_at` and `updated_at`. This is the writer's first UPDATE grant. The table is intentionally upserted during five-session retention, unlike append-only result tables; deletes and retention pruning stay in AT. A `BEFORE INSERT OR UPDATE` trigger rejects `snapshot_date` after the current Asia/Seoul date for every writer (SQLSTATE `23514`); downgrade removes the trigger and function. Grants require both each group and its dedicated login (`barlab_writer_login`, `barlab_reader_login`), otherwise the migration warns and skips. Migration `20261215_hk9058_barlab_snaps`; see `docs/runbooks/barlab-postgres-writer.md`.
- **barlab 스냅샷 writer (hk 9058)**: `at_barlab_reader`는 `public.invest_screener_snapshots`에 SELECT를 가진다. `at_barlab_writer`는 SELECT·INSERT, `public.invest_screener_snapshots_id_seq`의 USAGE·SELECT, 그리고 `latest_close`, `prev_close`, `change_amount`, `change_rate`, `consecutive_up_days`, `week_change_rate`, `closes_window`, `daily_volume`, `daily_turnover`, `market_cap`, `market_cap_source`, `market_cap_snapshot_date`, `support_price`, `support_kind`, `support_strength`, `dist_to_support_pct`, `support_computed_at`, `source`, `computed_at`, `updated_at` 열에만 UPDATE를 가진다. 이는 writer의 첫 UPDATE 권한이다. 이 표는 5개 세션 보관 기간 동안 의도적으로 업서트하며 append-only 결과 표와 다르고, 삭제·보관 정리는 AT가 담당한다. `BEFORE INSERT OR UPDATE` 트리거는 모든 writer에 대해 현재 Asia/Seoul 날짜 이후의 `snapshot_date`를 거부하며(SQLSTATE `23514`), downgrade가 트리거와 함수를 제거한다. 그룹과 전용 로그인(`barlab_writer_login`, `barlab_reader_login`)이 모두 있을 때만 권한을 주며, 그렇지 않으면 마이그레이션이 경고 후 건너뛴다. 마이그레이션 `20261215_hk9058_barlab_snaps`; 절차는 `docs/runbooks/barlab-postgres-writer.md`.
- **barlab 스냅샷 쓰기 (hk 9058)**: 같은 결정에 따라 `at_barlab_reader`는 `public.invest_screener_snapshots`에 SELECT를 가진다. `at_barlab_writer`는 SELECT·INSERT, `public.invest_screener_snapshots_id_seq`의 USAGE·SELECT, 그리고 `latest_close`, `prev_close`, `change_amount`, `change_rate`, `consecutive_up_days`, `week_change_rate`, `closes_window`, `daily_volume`, `daily_turnover`, `market_cap`, `market_cap_source`, `market_cap_snapshot_date`, `support_price`, `support_kind`, `support_strength`, `dist_to_support_pct`, `support_computed_at`, `source`, `computed_at`, `updated_at` 열에 한정된 UPDATE를 가진다. 이는 barlab writer의 첫 UPDATE 권한이다. 표는 5개 세션 보관 기간 동안 의도적으로 업서트하며 append-only 결과 표와 다르고, 삭제·보관 정리는 AT가 담당한다. 두 그룹과 해당 전용 로그인(`barlab_writer_login`, `barlab_reader_login`)이 모두 있을 때만 권한을 주며, 없으면 경고 후 건너뛴다. 마이그레이션 `20261215_hk9058_barlab_snaps`, 절차는 `docs/runbooks/barlab-postgres-writer.md`.
- **명령**: `python -m scripts.kr_swing_record record|label [--date|--run-date] [--commit]`. 기본은 드라이런, `--commit`만 쓴다. 미등록 Dagu 사본은 `deploy/dagu/at-kr-swing/`(record 평일 09:30 KST, label 매일 08:45 KST). 등록은 설계 세션이 한다.
- **읽기**: `GET /trading/api/kr-swing/signals?date=YYYY-MM-DD`. `candidate_scoring_enabled`(기본 false)와 `X-Candidate-Scoring-Read-Token`을 쓰며 DB 전에 게이트한다. 응답의 `status`는 `observing`|`completed`이고 `completed`는 20세션 첫 도달 행이 있을 때뿐이다.
- **한계**: 2015–2022 탐색, 2023–2024 진단 전용, 2025-01..2026-07 봉인 표본 미개봉(결정 문서). OHLC로 판정한 목표·손절 결과는 종가 대 종가 결과와 따로 보고하며, 그것만으로 실행 증거가 아니다. 공식 공시로 확인되지 않은 확정 시각은 `capture_source`로 드러낸다.

### 수집 상태 읽기 (hk 8381)

`GET /trading/api/collection-status`는 hk 8377의 Dagu 인벤토리를 옮긴
`config/collection_registry.yaml`을 반환한다. `COLLECTION_STATUS_ENABLED` 기본값은
false(404)이며, `COLLECTION_STATUS_TOKEN` 미설정은 403, `X-Collection-Status-Token`
누락·불일치는 401이다. 소비 유형별 마지막 시각은 AT 읽기 경로의
`collection_usage` Redis 마커이며, 없거나 확인할 수 없으면 `unverified`다.
같은 입력을 공급하는 작업은 소비 마커를 공유할 수 있다. 테이블 최신성 및
최근 1·7일 행 수는 테이블 전체의 수신·적재 시계 기준이다. `retrieved_at`은
분봉 수신 시계이며, 등록된 허용 지연(`fresh_for_minutes`)은 장중 정상 간격의
여유를 포함한 경과 시간이다. 장외·휴일에도 같은 기준을 사용한다.
hk 8113 요청 통계는 KR·US별 현재 UTC 일의 신규 요청 키, 채워진 키, 실패한 시도
(지원 불가 또는 무결과 완료)를 집계한다. 성공 p50/p95는 요청부터 채움까지 걸린
시간의 5초 버킷 상한이며, 도입 전 기록이나 만료된 키를 소급 집계하지 않는다.
응답은 제한 시간 내 SELECT와 Redis GET만 사용하고 각 조회 실패를 독립적인
사유로 반환한다. 스케줄러 실행 횟수는 `null` 및 `scheduler_not_observed`다.

레지스트리는 `run_host`, `output_location`, `canonical`, `daily_write_volume`,
`retention`과 독립된 `relocation`·`db_reflected`·`read_verified`를 함께 반환한다.
퇴역 작업의 `run_host`는 결정 문서의 마지막 호스트다. `db_reflected`는 확인된
DB 출력 매핑을, `read_verified`는 인벤토리에 근거가 있는 보드·MCP·전략 읽기를
나타낸다. 실제 관측 시각은 `last_use`가 나타낸다. DB 일일 쓰기량은 최근 24시간
테이블별 수신 행 수의 합이며 공용 테이블의 다른 작성자가 포함될 수 있다.
입력 위치·보존 기간·측정량이 미확인이면 null과 사유를 반환하며 파일은 조회하지 않는다.

### KR 시장 온도 (hk 8611)

- 세션일이 KST 오늘보다 앞선 KRX 정착 일봉만 사용한다. 유니버스는 계산 시점
  `public.kr_symbol_universe`의 활성 KOSPI·KOSDAQ `STOCK`이다. 과거일의 유니버스도 계산
  시점 기준이므로 상장폐지 이력이 복원되지는 않는다. KRX 봉의 마지막 적재일이 세션일
  이후여야 한다. 입력 조회 시점에 수신된 동일 종목·시장·세션의 공식 OHLC가 모두 양수이고
  저장 시가와 공식 시가가 일치하면 공식 고가·종가를 우선한다(hk 8568/7624). 분봉과 NXT 봉은 사용하지 않는다.
- 장기·단기는 해당 세션 종가가 각각 마지막 200·20 세션 단순평균보다 높은 비율이고,
  상승은 직전 정규 세션 종가보다 높은 비율이다. 신고가 근접은 마지막 52주
  (`session_date - 52주` 초과, 세션일 이하)의 일중 최고가 × 0.95 이상인 종가의 비율이다.
  순과열은 공통 `technical_math.calculate_rsi_series`의 Wilder RSI(14)가 70 이상인
  비율에서 30 이하인 비율을 뺀 포인트다. RSI는 연속 정착 종가 15개 이상으로 평가하고
  최대 250개에서 평활화한다. 지표마다 `counts`에 `checked`와 발생한 `excluded` 사유별
  건수를 제공한다. 평가 종목이 0인 지표와 그때의 합성값은 NULL이다.
- `kr-market-temperature/v1` 합성값은 네 비율과 `50 + 순과열`의 산술평균이며
  `composite_basis="inferred_equal_weight"`다. 입력 관측 시각 `input_basis_at`은
  가격과 유니버스를 함께 읽은 SQL 문 시작 시각이며 `computed_at`은 계산 완료 시각이다.
- `public.kr_market_temperature`의 (세션일, 정의 버전)은 유일하며 재실행은 기존 행을
  유지한다. UPDATE·DELETE·TRUNCATE를 거부한다. `at_app`은 조건부 SELECT·INSERT,
  `at_factortrail_reader`는 해당 표에만 조건부 SELECT를 부여한다. 행이 있으면
  다운그레이드를 거부한다.
- `python -m scripts.kr_market_temperature --date YYYY-MM-DD [--commit]`은 기본 드라이런이다.
  날짜를 생략하면 직전 거래일을 선택하며, 직전 거래일보다 이전을 계산하면
  `backfilled=true`다. `--commit`은 정착 봉이 하나 이상 있고 활성 종목 전부에 해당 세션의
  정착 봉 또는 결손 근거(세션일까지 상장폐지, 두 시장의 공식 수집 완료 후 목록 부재 또는
  거래량 0)가 있을 때만 쓴다. 해당 세션에 공식 양수 거래량이 있으면 정착 봉이 필요하다.
  근거 없는 결손이 있으면 `collection_incomplete`로 종료한다. `--commit`은 입력을 읽기 전에
  동일 세션·정의 버전 기록을 확인한다. 중복 응답에는 상태와 세션일·정의 버전만 들어간다.
  `deploy/dagu/at-kr-market-temperature/`는 미등록 평일 07:30 KST 사본이다. 실패 시
  10분 간격으로 최대 20회 재시도해 10:30 공식 수집의 종료 시각을 포함한다. 공식 봉이 미수신이면 같은 세션의 정착 KRX 봉을 쓰며
  기존 행은 보존한다.
- `GET /trading/api/kr-market-temperature?from=YYYY-MM-DD&to=YYYY-MM-DD`는 양 끝 날짜를
  포함하며 세션일·정의 버전 순서로 `sessions`를 반환한다. `kr-swing`과 같은
  `CANDIDATE_SCORING_ENABLED` 및 `X-Candidate-Scoring-Read-Token` 게이트가 DB 의존성보다
  먼저 실행된다. 두 날짜가 필요하며 역순이면 422다.

## KR 프리셋 스크리너 (hk 8614, hk 8623)

- `app/services/kr_screener/catalog.py`에 퀀터스 프리셋 18개(v2)와 Toss 프리셋 11개(`toss_v1`, ID `toss_<capture_id>`, 버전 1)가 있다. 퀀터스는 캡처 요청의 시가총액 내림차순을 사용한다. Toss는 캡처별 정렬과 범위 경계 포함 여부를 적용한다. 동률은 종목 코드 오름차순이다. [지표 및 비교 근거](../research/8623-screener-iteration.md).
- `python -m scripts.kr_screener run --preset P|--all --date YYYY-MM-DD [--commit]`은 기본 드라이런이다. 확정된 KRX 세션을 선택하며 기본 가용 시각 컷오프는 실행 시각과 다음 KRX 개장 시각 중 이른 쪽이다. `--cutoff`로 해당 세션 종가 확정 이후부터 현재까지의 timezone-aware 시각을 명시할 수 있다. 데이터는 요청 세션 이후의 관측일이나 컷오프 이상인 가용 시각이면 제외한다. 수정 가능한 표는 최초 수신과 마지막 쓰기의 최댓값을 사용한다.
- 모집단은 컷오프 전에 알려진 `kr_symbol_universe` 현재 행의 활성 KOSPI·KOSDAQ `STOCK`이며 상장·상폐 날짜를 확인한다. 이 표에 이력이 없으므로 컷오프 전부터 존재하던 행을 컷오프 이후 덮어썼거나 적격 행이 없으면 `universe_coverage_unavailable`로 평가를 보류한다. 평가는 정산된 KRX 일봉, 공식 KRX 일자 자료, 네이버 밸류에이션·종목 수급, FnGuide 실적 및 DART 공시 스냅샷을 사용한다. 수익률·고저점 등 가격 연속성이 필요한 기술지표는 정산 일봉으로 연속 세션을 채운다. 회전율은 연속 20개 정산 일봉의 종가×거래량 평균과 공식 시가총액을 사용한다. 창에 빠진 세션이 있으면 결측이다. 컷오프 이후 일봉이 정정된 경우 첫 정정의 이전 값과 쓰기 시각으로 이미 정산된 봉만 복원한다.
- 재무 스냅샷은 관측일이 세션일 이하이고 모든 가용 시각이 컷오프 미만인 행에서 최신본을 고른다. 새 FnGuide Finance·Invest 실적 입력은 확인한 관측(페이지)의 커밋 시각이 컷오프보다 이르고 그 사실이 같은 트랜잭션의 결과로 증명된 확인만 사용하며(`financial_statement_confirmations`, 값 행이 아니라 확인이 자격을 정한다), 자격 있는 확인 중 관측일이 가장 늦은 것의 값을 쓴다. 커밋 시각이 확인되지 않으면 기존 원천으로 판정한다. Finance TTM은 연간값 + 당기 누적 − 전년 동기 누적으로 계산한다. 회계 기간을 대조하고 전망 및 충돌 값은 제외한다. 기말 자산·자본을 분모로 쓰는 TTM 비율의 두 기말일은 같아야 한다. 퀀터스 ROE는 관측된 TTM 지배순이익과 기말 지배자본을 우선 사용한다. Toss의 공급사 전용 재무 지표는 공개 커밋을 검증할 버전 이력이 없으면 평가하지 않는다. 원천의 공개·확정 버전 이력은 hk 8641에서 다룬다. 네이버 배당수익률 소수는 평가 경계에서 백분율로 바꾼다. 관측 가능한 분기 이력으로 계산할 수 없는 Toss 기간 지표는 `unavailable`이다.
- 퀀터스 수급은 컷오프 전에 확인된 스크리너 모집단 안의 공통 최신 수급일을 최근 7일 범위에서 선택한다. 실제 종목별 수급 대금 대신 해당 수급 행의 종가로 주식수를 환산한 금액을 부분 지표로 표시한다. Toss 쌍끌이 증분은 요청 세션과 직전 거래 세션에 각각 관측된 순매수 값을 사용한다. 시장별 합계는 종목별 수급을 채우지 않는다.
- 공식 시가총액은 컷오프 전 양 시장 공식 목록 완료 증거(양수 행 수, 거부 0)와 적격 종목의 시가총액이 필요하다. 개별 시세는 컷오프 전에 알려진 기존 공식 일자 행을 사용한다. 자료가 부족하면 `official_market_cap_unavailable`이다. 모집단이나 시가총액 근거가 부족한 실행은 `--commit`이어도 쓰지 않고 종료 코드 2를 반환한다. 이 경우 `overlap_at_10`은 `null`이다.
- 프리셋에 전역 `unavailable` 지표가 있으면 `not_computable`과 지표 목록을 기록한다. `partial`은 출처·기간 차이를 문구로 표시하며 관측값으로 평가한다. 종목의 관측값 하나라도 조건을 위반하면 해당 값과 조건을 남긴다. 위반 없이 필요한 값이 부족하면 `not_computable`이며 지표별 사유를 집계한다. 사유 건수에는 한 종목이 여러 번 포함될 수 있다.
- `--commit`은 한 트랜잭션에서 `public.kr_screener_runs`와 `public.kr_screener_rows`에 결과를 추가한다. 실행마다 별도 ID를 발행한다. 실행은 프리셋 버전, 세션, 가용 컷오프, 소스별 사용 입력의 최종 가용 시각, 종목 수와 결측 사유를 포함하며 행은 통과 종목의 순위와 정확한 십진 문자열 지표를 담는다. 마이그레이션은 두 표의 UPDATE·DELETE·TRUNCATE를 거부하며, 부모를 추가한 트랜잭션에서만 순위 행을 추가할 수 있다. 커밋 시 순위 행 수와 최종 순위를 통과 건수와 대조한다. `at_app`에는 조건부 SELECT·INSERT를, `at_factortrail_reader`에는 두 표의 조건부 SELECT만 준다. 데이터가 있으면 다운그레이드를 거부한다.
- `GET /trading/api/kr-screener/presets`와 `GET /trading/api/kr-screener/runs?preset=P&date=YYYY-MM-DD`는 KR swing과 같은 `candidate_scoring_enabled` 기본 off 게이트 및 `X-Candidate-Scoring-Read-Token` 인증을 사용한다. 게이트는 DB 의존성 전에 적용한다.
- `python -m scripts.kr_screener compare --preset P --quantus FILE [--date YYYY-MM-DD] [--cutoff TIMESTAMP]`는 `country=KR`, `page=1`, `stocks[].ticker` 형식의 캡처 순서대로 10위까지 대조한다. 캡처에 세션 날짜가 없으면 `--date`가 필요하다. 출력에는 교집합 수, 퀀터스 단독 종목의 필터 탈락·결측·순위 사유, AT 단독 종목이 통과한 값과 조건을 포함한다. 비교는 DB 읽기 전용 트랜잭션이다. 스케줄 등록이나 주문 경로 연결은 없다.

- `python -m scripts.kr_screener compare --preset toss_20 --toss FILE --date YYYY-MM-DD [--cutoff TIMESTAMP]`는 선택한 KR Toss 프리셋의 `total`과 중복 없는 `rows`가 일치하는 전체 집합을 비교한다. precision, recall, Jaccard와 양쪽 단독 종목을 반환하며 비교 불가 또는 분모가 없는 수치는 `null`이다. `--all`은 두 프리셋 계열을 실행한다. 운영 입력은 AT에 저장된 자료만 사용한다.

### KR 업종 내 등급 (hk 8615)

- `python -m scripts.kr_screener grades --date YYYY-MM-DD [--cutoff TIMESTAMP] [--commit]`은 동일한 시점 제한을 사용하며 기본은 읽기 전용 드라이런이다. `grade_*` 프리셋은 같은 트랜잭션에서 등급 점수를 계산하고 기존 공식 시가총액 근거를 요구한다.
- 등급 정의 v1은 `kr_symbol_universe.sector_id → symbol_sectors`의 업종에서 각 지표를 중간순위 백분위로 변환한다. 관측 가능한 입력이 두 개 이상이면 평균을 구한 뒤 업종 안에서 재순위화한다. 각 입력과 각 등급의 비교 집단은 최소 5종목이다. 종합 점수는 다섯 등급이 모두 나온 종목의 평균을 같은 방식으로 순위화한다. 결측 입력과 산출 불가 사유를 남긴다.
- 등급 정의 v1은 hk 8615 당시의 관측값을 우선하며, 등급에 한해 PIT FnGuide Finance 연간 실적을 PSR, 매출·영업이익·순이익 성장률, 매출총이익률·영업이익률, 부채·유동비율의 대체값으로 사용한다. 모멘텀은 연속 정산 KRX 종가 수익률과 252세션 일간 수익률의 평균/표본 표준편차를 사용한다. 비교 정의와 근거는 [퀀터스 등급 비교](../research/8615-kr-grades.md)에 있다.
- `--commit`은 `public.kr_grade_runs`와 `public.kr_grade_rows`를 한 트랜잭션으로 발행한다. 실행에는 정의 버전·세션·컷오프와 소스별 가용 시각을, 종목별 행에는 업종·점수(십진 문자열)·문자·결측과 사유를 보존한다. UPDATE·DELETE·TRUNCATE와 발행 이후 자식 행 추가를 차단한다. 자식 행의 고유 순번은 선언 행 수 이하여야 하고 발행 트랜잭션에서 전체 행 수를 확인한다. `at_app`에 조건부 SELECT·INSERT, `at_factortrail_reader`에 조건부 SELECT를 두 표에만 부여한다.
- `GET /trading/api/kr-screener/grades?date=YYYY-MM-DD`는 기존 스크리너 게이트와 인증을 적용한 뒤 세션의 최신 발행 스냅샷을 반환한다. 저장된 실행이 없으면 `run: null`이다.

### KR 장중 잠정 거래량 신호 (hk 8601)

- `python -m scripts.kr_signals --provisional [--as-of ISO8601_WITH_OFFSET] [--commit]`으로 실행한다. 기본은 dry-run이고 `--as-of`를 생략하면 현재 KST 분 경계를 관측 시각으로 쓴다. 수집 유예 1분을 둬 관측 시각보다 1분 전을 평가 경계로 삼는다. `planned_counts`는 계산 결과이며 커밋 출력에 실제 삽입 수와 기존 기록 수도 표시한다.
- `public.kr_candles_1m`의 종료된 분봉 중 관측 시각까지 처음 수신한 행을 사용하고 승격·백필 배치는 제외한다. 거래소 일정에서 예상한 분봉 키가 모두 있어야 누적을 평가한다. 무거래는 저장된 0 거래량 봉으로만 인정한다. KRX 연속매매와 NTX 프리·중첩·포스트를 거래소별로 합산한다. 날짜별 개장 시간을 적용하며 KRX 종가 단일가 체결은 확정 일봉에서 처리한다. 같은 개장 시각의 직전 20개 거래일을 거래소별로 골라 동일 KST 시각까지 누적한 거래량의 평균을 분모로 쓴다. 개장 시각이 다른 날은 이전 거래일로 보충하고 제외 날짜와 사유를 `baseline_exclusions`에 남긴다. 선택한 날짜에서 분봉이 비면 해당 기준선은 미평가다. 원본은 거래소·KST 날짜·분봉 시각으로 고른다. 가격 판정은 같은 거래소·시각 범위의 장중 고가와 마지막 분봉 종가에 일봉 v1 임계값을 적용한다.
- 분봉이 없거나 20개 세션 기준선을 만들 수 없으면 `not_evaluable`과 사유를 기록한다. `research.kr_signal_provisional`은 세션·평가 분 경계·종목·거래소·신호·정의 버전별 최초 평가만 추가한다. 각 행에 `basis=provisional`, 원본 분봉 시각과 최초 수신 시각을 포함한다. 분봉이 없는 행의 두 원본 시각은 null이다.
- 기존 게이트 뒤의 `GET /trading/api/kr-signals?date=YYYY-MM-DD&basis=provisional`은 해당 날짜의 최신 분 평가를 페이지로 반환한다. `basis=confirmed`가 기본값이며 일봉 실행과 확정 이벤트를 조회한다.

## 확정 일봉 기술 등급 (hk 8628)

- `technical-rating/v1`은 최대 400개의 연속 확정 거래일의 저장 OHLCV에서 MA 15개와 오실레이터 11개를 평가한다. 성분별 투표와 결측 사유를 보존한다. 그룹에 결측이 있으면 그룹 점수와 All을 비워 둔다. All은 두 그룹 점수의 평균이다. 산식, 기준 및 검증은 [기술 등급 검증](../research/8628-technical-rating.md)에 있다.
- `python -m scripts.technical_rating --market kr|us --date YYYY-MM-DD [--commit]`은 기본 미리보기다. KR은 KST 세션일이 지난 뒤 적재되고 대상 세션의 OHLC가 양수인 공식 KRX 일계와 일치하는 KRX 봉을, US는 XNYS 정규장 마감 이후 적재된 해당 UTC 일자 키의 거래소별 일봉을 쓴다. 대상 세션 봉이 없는 종목은 다음 적재 후 기록할 수 있다. 입력 시각은 캔들을 조회한 SQL 문 시작 시각이며, 계산 완료 시각은 삽입 시 DB 시계에서 얻는다. 배치 기록은 별도 예약 없이 실행한다.
- `public.technical_rating`은 시장·세션·정의 버전·종목·거래소 단위의 추가 전용 표다. 재실행은 기존 기록을 보존하며 UPDATE·DELETE·TRUNCATE를 거부한다. `at_app`은 조건부 SELECT·INSERT, `at_factortrail_reader`는 조건부 SELECT를 부여받는다. 행이 있으면 다운그레이드를 거부한다.
- `GET /trading/api/technical-rating?market=kr|us&date=YYYY-MM-DD[&symbol=CODE]`는 현재 정의 버전의 저장 보고서를 반환한다. 기존 `CANDIDATE_SCORING_ENABLED` 및 `X-Candidate-Scoring-Read-Token`을 DB 의존성보다 먼저 확인한다. KR 스크리너의 `technical_rating` 지표는 해당 세션의 KRX All 값이며, 입력과 계산이 모두 스크리너 컷오프보다 앞선 기록만 읽는다.

## KR 전시장 장중 스냅샷 (hk 8724)

- `GET /trading/api/market-snapshot/kr?limit=20&stored_only=false`는 기존 `RESEARCH_MINUTES_INGEST_ENABLED` 및 토큰/헤더를 쓴다. `limit`은 순위별 1–100개다. `stored_only=true`는 저장본만 읽고 없으면 404다. 발행 후 60초 미만이면 저장본을 재사용한다. 동시에 들어온 갱신 요청은 DB 트랜잭션 advisory lock 뒤에서 최신본을 다시 확인한다.
- `view=rows`는 같은 인증·갱신 동작에서 최신 스냅샷 전체 행을 `sort=change_rate|traded_value|market_cap|volume`, `dir=asc|desc`, `limit=1–500`, `offset=0+`로 페이지 조회한다. 기본 정렬은 등락률 내림차순이며 동률은 시장·심볼 오름차순으로 고정한다. 응답에는 `total_count`, 페이지 정보, 스냅샷 ID, `first_received_at`·`published_at` 및 전체 행의 `provider_time_min`·`provider_time_max`가 포함된다. 행의 NUMERIC 값은 정확한 십진 문자열이다. `view`를 생략하면 기존 순위 응답을 유지한다.
- Naver 모바일 `marketValue/{KOSPI|KOSDAQ}` 두 시장을 100개씩 차례로 읽는다. 요청 사이 최소 1초, 고정 HTTPS 호스트, redirect 금지, JSON만 허용한다. 종목 코드는 `itemCode`이며 6자리 영숫자다. ETF·ETN도 포함한다. 시장별 `complete`·`partial`·`failed`와 건수·사유를 응답한다. 시장당 최대 40페이지·60초이며 한도에 닿으면 시장 상태에 사유를 기록하고 다음 시장을 읽는다. 중간 페이지 오류 전 수신한 정상 페이지는 보존한다. 전부 실패하면 시장 상태와 빈 순위를 반환하고 breadth는 null이다.
- `public.kr_market_snapshots`와 `public.kr_market_snapshot_rows`를 한 트랜잭션에 추가한다. 수신 시각, 발행 시각, 출처, 종목별 Naver `localTradedAt` 및 응답의 범위를 구분한다. 원본 payload는 저장하지 않는다. 두 표는 UPDATE·DELETE·TRUNCATE를 거부하고 `at_app`에 SELECT·INSERT, `at_factortrail_reader`에 두 표의 SELECT를 조건부 부여한다.
- 가격·가격 변화·거래대금·시가총액은 원화, 등락률은 퍼센트 포인트, 거래량은 주 또는 증권 수다. 2026-12-11 삼성전자(005930) 응답의 `accumulatedTradingValue`는 `2,620,787`이고 `accumulatedTradingValueRaw`는 `2620787000000`으로 표시값의 100만 배다. 거래대금·시가총액은 `accumulatedTradingValueRaw`와 `marketValueRaw`를 그대로 NUMERIC으로 저장한다. API 금액·비율은 십진 문자열이다.
- breadth는 전일 대비 가격 변화 부호를 센다. 거래량 급증 배수는 종목별 공급자 거래일 직전 KRX 세션의 확정 `kr_candles_1d` 거래량으로 나눈다. 익일 수신된 KRX 공식 거래량 일치 또는 일봉 리비전의 명시적 거래량 확인 기록이 확정 증거다. 분모가 없거나 양수가 아니면 배수는 null이고 사유를 명시한다. 배수를 구한 종목을 앞에 정렬한다. 직전 거래량은 발행 시 고정하고 일봉에는 쓰지 않는다.

## Upbit 코인 시장 온도 및 전시장 스냅샷 (hk 8772)

- `crypto-market-temperature/v1`은 활성 `public.upbit_symbol_universe` KRW 종목과 활성 Upbit 현물/KRW `crypto_instruments`를 대조하고 `public.crypto_candles_1d`의 종료 UTC 일봉만 사용한다. 정산 세션은 UTC 달력일이고 세션일이 오늘 UTC보다 앞서야 한다. 성분 산식과 동등 가중 합성값은 `kr-market-temperature/v1`과 같으며 stablecoin 제외는 고정된 USDT·USDC·USD1·USDE·USDS 목록이다. 각 성분의 `counts`에는 평가 수, 제외 사유별 수, 제외 stablecoin 수를 담는다. 발행 전 대상 UTC 일자의 종료 봉이 모든 비-stablecoin 활성 KRW 마켓에 있어야 한다. 현재 sync writer에는 명시적 무봉 완료 기록이 없으므로 하나라도 확인되지 않으면 `collection_incomplete`로 거부한다. 기록된 `collection_coverage`에는 대상 시장 수와 확인된 시장 수가 들어간다.
- `public.crypto_market_temperature`는 세션일·정의 버전별 추가 전용이다. CLI `python -m scripts.crypto_market_temperature [--date YYYY-MM-DD] [--commit]`은 기본 미리보기이며 `--commit`은 중복을 덮어쓰지 않는다. GET `/trading/api/crypto-market-temperature?from=YYYY-MM-DD&to=YYYY-MM-DD`와 POST 같은 경로(JSON `{"run":true,"date":"YYYY-MM-DD"}`)는 후보 점수 읽기 게이트와 토큰을 사용한다. 중복 POST는 이미 저장된 행을 반환한다.
- GET `/trading/api/market-snapshot/upbit`는 KR 전시장 snapshot과 같은 research minutes 게이트를 사용한다. 최신 발행 후 60초 안에는 저장본을 재사용하고 프로세스 내부 대기열을 DB 연결 획득 전에 직렬화하며 advisory lock 뒤 최신 발행을 재검사한다. 교차 프로세스 lock 대기는 5초, 전체 갱신은 60초로 제한한다. 공개 `https://api.upbit.com/v1/market/all` 및 `/v1/ticker`만 redirect 없이 호출하며 전 KRW 종목의 정확한 `trade_price`, `signed_change_rate`, `acc_trade_price_24h`, `acc_trade_volume_24h`, 종목별 `trade_timestamp`, 수신 시각을 저장한다. 저장된 상위 순위는 gainers·losers·traded value이며 `view=rows`는 `sort=change_rate|traded_value`, `dir`, `limit=1–500`, `offset`으로 페이지 조회한다. 저장 헤더와 행은 UPDATE·DELETE·TRUNCATE를 거부하고 `at_app`에 조건부 SELECT·INSERT, factortrail reader login이 있을 때 `at_factortrail_reader`에 조건부 SELECT를 준다.

## KR 요청 실행 (hk 8727)

- `POST /trading/api/kr-screener/runs`, `/trading/api/kr-screener/grades`,
  `/trading/api/kr-market-temperature`, `/trading/api/technical-rating`은 기존 조회
  게이트와 토큰을 사용하며 JSON의 `run: true`를 요구한다. 날짜 키는 `date`이며
  기본값은 직전 KRX 거래일이다. 스크리너는 `preset`에 프리셋 ID 또는 `all`을 받는다.
  스크리너·등급은 기존 컷오프 규칙을 적용하고 `cutoff`를 받을 수 있다. 다음 개장 전
  같은 결과를 재조회하려면 응답에 들어 있는 컷오프를 다시 보낸다. 온도·기술 등급의
  기존 입력 기준은 계산 시점이며 세션·정의 버전을 키로 쓴다.
- 진행 중이면 POST와 `GET /trading/api/kr-screener/run-status?run_id=UUID`는 202를
  반환한다. 완료 후에는 같은 키의 요청과 조회가 저장된 요약을 반환한다. 미완료
  실행은 같은 POST로 다시 요청할 수 있다. 프리셋·등급의 발행 ID는 `stored_run_id`다.
  발행 조건에 못 미치면 실행 영수증에 `not_computable`과 결측 사유를 남긴다.
  수집이 아직 끝나지 않은 온도·기술 등급은 같은 POST로 새 시도를 요청할 수 있다.
  기존 ID로는 이전 결측 결과를 계속 조회할 수 있다. 기술 등급의 첫 실행은 기존 종목 행을
  보존하고 적격 누락 종목을 추가한다.
- 전 버전 이미지의 조회·쓰기는 `research` 호환 뷰가 지원한다. 영수증이 존재하면
  마이그레이션 다운그레이드를 거부한다.
- `input_freshness`는 FnGuide 페이지별 마지막 파싱 관측일과 KRX 시장별 완료 수신 시각을
  담는다. 실행 영수증에서는 해당 실행의 컷오프를 적용하며, 기존 스크리너 조회에서는
  요청 세션의 현재 수집 상태를 보여준다. 실행에 실제로 사용한 원천 시각은 스크리너와
  등급의 `input_basis`에 있다.

## 요청 시 외부 벤치마크 캡처 (hk 8731)

- `POST /trading/api/benchmarks/quantus_signals/runs`의 본문은 `run: true`, `date`, `preset`(`high52`, `vol`, `rs`)이다. 기본 꺼짐인 `BENCHMARK_CAPTURE_ENABLED`와 `X-Benchmark-Capture-Token`을 DB 및 외부 조회 앞에서 확인한다. 비교 읽기는 기존 candidate-scoring 읽기 게이트를 사용한다.
- Quantus 메타의 KR `close_dates`가 요청일과 일치해야 한다. 메타의 생성 분으로 버전 쿼리를 지정하고 양쪽 응답의 `Last-Modified`가 1초 안에 있어야 한다. 이 허용 범위는 관측한 공개 파일의 배포 시각에 근거한다. 날짜·배포·스키마 불일치나 HTTP 429는 행 없는 실패 실행으로 보존한다.
- 공개 `benchmark_runs`와 `benchmark_rows`는 한 트랜잭션에서 추가 전용으로 확정한다. 같은 프로세스의 동시 동일 요청은 DB 접속 전에 한 실행을 공유한다. 다른 요청이나 프로세스가 제공자 잠금을 점유하면 409를 반환한다. 순차 재조회는 새 실행이다. 행의 숫자는 decimal 문자열과 단위로 저장한다. Quantus는 JSON 숫자의 정밀도를 유지하고 TradingView는 기존 어댑터가 반환하는 숫자에서 문자열을 만든다. 공개 Quantus hot 보드는 KOSPI·KOSDAQ 표본이며 원본 순위가 없으므로 `rank`는 null이다.
- `GET /trading/api/benchmarks/compare?provider=quantus_signals&preset=…&date=…`는 같은 세션의 최신 외부 실행과 AT 확정 신호를 읽는다. 상위 10개 중복은 두 순위가 있을 때만 계산하므로 시그널 비교에서는 null이다. `observed_only`의 차집합은 관측 범위에 한정한다. 보드 누락은 신호가 없었다는 판정에 쓰지 않는다.
- 스크리너 비교는 저장된 동일 프리셋·세션의 최신 AT 실행을 읽는다. 내부 실행이 없거나 `not_computable`이면 겹침을 null로 표기하며, 해당 실행이 기록한 결측 지표를 함께 반환한다.
- Quantus 스크리너 POST는 `preset` 또는 `filters`를 받는다. 결과 요청 직전에 공개 `meta.json`을 받아 `close_dates.KR`을 세션으로 기록한다(`session_basis=quantus_meta_close_date`). 기대일과 다르면 `session_mismatch`인 행 없는 실행을 저장하고 비교는 409를 반환한다. 첫 페이지의 원본 순서·전체 건수·잠금·결과 상한을 보존한다.
- TradingView 스크리너 POST는 기존 `tvscreener` 어댑터로 매핑 가능한 AT 프리셋을 받는다. 수신 시점이 KRX 정규장 마감 이후이고 해당 KST 날짜가 거래일인 경우에만 그 날짜를 세션으로 지정한다(`session_basis=fetched_after_close`). 장중과 비거래일에는 세션을 null로 저장하고 비교에서 제외한다. 어댑터에서 전체 건수를 제공하지 않으므로 부분 결과로 기록한다. 실패 응답은 자동 재시도하지 않는다.

### Upbit KRW 확정 신호와 코인 벤치마크 (hk 8773)

- `python -m scripts.kr_signals --market coin [--date YYYY-MM-DD] [--commit]`으로 세션 하나를 계산한다. 세션 날짜는 UTC 일봉의 시작일, 기본값은 직전 종료 UTC 일자다. 입력은 `crypto_instruments`의 Upbit 현물 KRW와 `crypto_candles_1d`의 UTC 자정 일봉이다. 상장·상장폐지 타임스탬프를 세션 종료 시각과 대조하며, 기준 테이블의 현재 거래정지 상태와 기존 `stable_list`를 적용한다. 현재 UTC 일자는 거부하고 `is_closed` 일봉만 확정에 쓴다. 세션 커버리지는 KR 확정 신호와 같은 하한을 쓴다.
- `high52`, `vol`, `rs`는 KR v1 평가 함수를 공유한다. 창의 단위는 연속 UTC 일자이며 주말도 포함한다. 거래량은 코인 수량 단위다. `high52`와 `rs`는 종료 일봉 200개 미만이면 `insufficient_history`로 기록한다. RS의 3·6·9·12개월 앵커와 적격 유니버스 내 백분위도 적용한다. 결측·미확정 등은 기존 사유로 기록한다.
- 기본 실행은 dry-run이다. `--commit`은 `research.coin_signal_definitions`, `research.coin_signal_runs`, `research.coin_signal_events`에 한 트랜잭션으로 추가한다. 정의 버전과 파라미터 해시를 검증하고 같은 세션·버전·종목·단계의 최초 캡처를 보존한다. `GET /trading/api/kr-signals?market=coin&date=…`은 기존 읽기 게이트에서 확정 코인 신호만 반환한다. 코인 응답의 스키마는 `coin-signals/v1`이고 `basis=provisional`은 422다.
- Quantus 신호 캡처 본문에 `market: "coin"`을 지정하면 `close_dates.COIN`과 `breadth.COIN`을 저장한다. COIN hot 보드 행의 원본 코드와 거래소를 보존한다. 비교는 Upbit KRW에서 관측된 비스테이블코인 종목만 대상으로 한다.
- TradingView 캡처 본문에 `market: "coin"`과 프리셋 `high52`, `vol` 또는 `rs`를 지정한다. CryptoScreener의 Upbit KRW 첫 50개를 각각 52주 고가 기록일, 10일 상대 거래량 또는 3개월 수익률 내림차순으로 요청한다. 응답에서 Upbit KRW 페어가 확인된 행과 원본 순위를 저장한다. 이 실시간 근사 표본은 직전 종료 UTC 일봉을 비교 기준일로 삼으며 캡처 시각과 거래소 기준을 함께 기록한다. 기준일이 요청일과 다르면 세션 불일치로 기록한다.
- `POST /trading/api/benchmarks/toss_screener/runs`에 `market: "coin"`과 같은 프리셋을 지정하면, 외부 호출 없이 `failure_reason: "unsupported"`를 기록한다. 기존 벤치마크 캡처 게이트를 적용한다.
- `GET /trading/api/benchmarks/compare?market=coin&provider=…&preset=…&date=…`는 동일 기준일의 코인 캡처와 확정 신호를 읽는다. 응답의 `benchmark_comparable_observed`는 비교 대상 거래소에서 관측된 수다. 표본 밖 종목은 겹침과 차집합에서 제외하며 상위 10개 순위 겹침은 null이다.

### 시점 기준 시장 맥락 read-through — 저장 우선, 없으면 한 번 수집 (hk 8849)

`GET /trading/api/research-minutes/market-context?market=kr|crypto&symbol=…[&as_of=…]`는 `latest-context`의 형제 라우트다. 같은 research-minutes 기계 토큰 게이트(`RESEARCH_MINUTES_INGEST_ENABLED`·토큰·헤더)를 쓰며 세션 쿠키로는 인증되지 않는다. 코드는 `app/services/market_context/`(`engine`·`crypto`·`kr`·`service`), 라우터 `app/routers/research_market_context.py`, 응답 스키마 `app/schemas/research_market_context.py`다. 새 표·마이그레이션·스케줄러는 없다. Factortrail 변경은 범위 밖이다.

- **입력**: `as_of`는 시간대가 있는 시각이며 생략하면 읽는 시각이다. 시간대가 없거나 읽는 시각보다 30초 넘게 미래이면 422다. 읽는 시각과 2분 이내면 live(`live=true`, 응답 `as_of`는 읽는 시각)이고 그보다 과거면 `live=false`다. `crypto` 심볼은 `BTC`·`BTCUSDT`·`KRW-BTC` 모두 USD-M 쌍 `BTCUSDT`로 정규화하고 그 밖의 모양은 `symbol_not_supported`다. `kr` 심볼은 숫자 6자리(숫자만이면 0을 채운다)이며 아니면 종목 기준 두 부분이 `symbol_not_supported`이고 시장 전체 두 부분은 그대로 돈다.
- **부분(항상 여섯 개, 닫힌 키)**: `funding_rate`·`open_interest`(crypto), `symbol_investor_flow`·`market_investor_flow`·`program_trading`·`short_credit`(kr). 다른 시장의 부분은 빠지지 않고 `status="unsupported"`, `reason="market_not_supported"`, 빈 `items`로 온다.
- **상태**: `ok`(저장된 값이 as_of에 알려져 있었고 신선함, 수집 호출 0), `fetched`(저장에 없어 한 번 수집·저장한 뒤 돌려줌, live만), `backfilled`(값은 있으나 첫 수신이 as_of보다 늦음), `not_available`(닫힌 사유), `unsupported`. 한 부분의 실패는 응답을 실패시키지 않으며 다른 부분은 그대로다. 사유 어휘(`engine.REASONS`): `read_failed`·`provider_error`·`rate_limited`·`deadline_exceeded`·`no_data_at_as_of`·`calendar_unavailable`·`symbol_not_supported`·`market_not_supported`. 제공자 원문 메시지는 싣지 않고 예외 클래스만 `error_class`에 둔다.
- 🔴 **시점 정직성**: 값이 "as_of에 알려져 있었다"는 사건·관측 시각과 첫 수신 시각이 둘 다 as_of 이하라는 뜻이다. 이 요청이 수집해 저장한 값의 첫 수신은 지금이므로, as_of가 과거이면 그 값은 `backfilled=true`로만 돌려주고(항목마다 `backfilled`·`event_time`(제공자 사건 시각)·`known_at`) as_of에 알려진 것처럼 보이게 하지 않는다. 이미 저장돼 있지만 첫 수신이 as_of보다 늦은 값도 같다(그때는 수집하지 않는다). `backfilled`와 `ok` 항목은 한 응답에 섞이지 않는다. 다시 쓸 수 있는 행(`investor_flow_snapshots`)은 마지막 쓰기 시각(`updated_at`)에 알려진 것으로 센다 — 이후 덮어쓰기가 더 이른 as_of에 새어 들어가지 않게 하는 보수 규칙이다.
- **신선도(저장 값이 충분한가)**: crypto는 가장 새로운 사건 시각이 as_of에서 funding 9시간·open interest 15분 이내여야 한다. KR 일 단위 값은 as_of 시점의 직전 정산 세션(오늘 정규장 종료 이후면 오늘, 아니면 직전 거래일)의 값이 있어야 하며 달력이 날짜를 분류하지 못하면 `calendar_unavailable`이다. 일 단위 값의 사건 시각은 그 세션의 정규장 종료(NXT 행은 20:00 KST)다. 시장 투자자 흐름은 KOSPI·KOSDAQ 둘 다 있어야 신선하다.
- **수집(저장에 없을 때 한 번, 재시도 루프 없음)**:
  - `funding_rate`: 기존 `fetch_binance_settlement_funding_prints`(`GET /fapi/v1/fundingRate`, limit 3)와 `crypto_insight_snapshots` 저장소. 과거 as_of는 선택 인자 `end_time`으로 그 시각까지의 정산 세 건을 받는다(기본 동작 불변).
  - `open_interest`: 새 `fetch_binance_open_interest` — live는 `GET /fapi/v1/openInterest`, 과거 as_of는 `GET /futures/data/openInterestHist`(period 5m, limit 1, endTime=as_of; 제공자가 약 30일만 보관). 같은 `crypto_insight_snapshots` 표에 metric `open_interest`·provider `binance_usdm`·단위 `base_asset`으로 쓰며 `raw_payload.timing` 기록이 있어 저장소가 insert-only(첫 쓰기 우선)로 다룬다. 공식 문서의 응답 형태를 고정한 fixture로 검증했고 live 응답으로 확인하지 않았다 [unverified]. 호스트는 `fapi.binance.com` 고정, GET만, 키 없음, 리다이렉트 불가다.
  - `symbol_investor_flow`: `build_investor_flow_snapshots`(Naver 종목 trend, 20일)와 `InvestorFlowSnapshotsRepository`. 🔴 단일 종목 수집이라 교차 종목 순위와 연속일 값은 계산할 수 없으므로 NULL로 두고, 이미 저장된 날짜의 행은 다시 쓰지 않으며 없는 날짜만 넣는다.
  - `market_investor_flow`: `NaverMarketDailyClient.fetch_investors`(KOSPI·KOSDAQ)와 `insert_market_daily`. 저장된 값과 개정(`kr_market_investor_net_revisions`)은 as_of까지 첫 수신된 것 중 확정 우선·최신 값을 쓰고, 그 뒤 도착한 개정은 `backfilled` 후보로만 남는다.
  - `program_trading`: `collect_bizdate`(KRX 일 단위만)와 `insert_observations`. 읽기는 모든 venue의 일 단위 행에서 as_of까지 첫 수신된 최신 개정을 쓴다.
  - `short_credit`: 기존 `_refresh_short_credit`(Toss 수집기+writer, hk 8725와 같은 경로)와 새 `read_short_credit_as_of`(제공자 시각이 as_of 이하인 행을 첫 수신 시각과 함께 읽는다).
- **호출 계수와 한도**: 각 부분은 `provider_calls`(수집기가 요청을 보내는 경계에서 센 시도 수)를 싣고 응답 최상위가 합계다. 제공자별(`usdm_public` 0.25초·`naver` 1초·`toss` 0.25초) 프로세스 공유 리미터가 요청 슬롯을 예약한다 — 슬롯이 요청 마감(20초) 안에 없으면 `rate_limited`로 수집하지 않고, 마감을 넘기면 `deadline_exceeded`다. 기다리기만 하고 재시도하지 않는다.
- **테스트**: `tests/services/market_context/`(`test_engine.py` 인수 시나리오 — 저장 값 0호출·없을 때 한 번 수집 후 재호출 0·과거 as_of `backfilled`·제공자 실패 `not_available`+다른 부분 정상·리미터, `test_crypto.py` 기록한 응답 위의 funding/OI, `test_kr.py` 세션·시점 규칙과 쓰기 규칙, `test_service_route.py` 미지원 부분·`as_of` 검증·기계 토큰 게이트). DB 왕복과 실제 제공자 호출은 로컬에서 하지 않았다.
