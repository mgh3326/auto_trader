# hk 8652 — 벤치마크 기준 데이터 필요 목록과 AT 저장소 유지/축소/삭제 표

작성 2026-12-10 (UTC 07:58–08:12 측정). 기준 커밋 `auto_trader@4add04f2c`. 이 문서는 문서만 추가하며 코드·마이그레이션·DAG·설정은 바꾸지 않는다.

## 요약

1. **저장 공간은 두 테이블이 거의 다 먹는다.** `fnguide_values`(4,234 MiB, 하루 약 847 MiB 증가)와 `invest_momentum_event_snapshots`(1,234 MiB, 하루 약 148 MiB 증가)다. 합치면 DB 11 GiB의 절반이다. [S1][S3][S6]
2. **둘 다 읽는 코드가 쓰는 부분은 작다.** FnGuide는 코드가 읽는 항목이 하루치 값의 11.5%뿐이고(16,159/139,943행 [S11]), Finance 페이지는 하루 사이 값이 바뀐 행이 0개였다(0/91,520 [S5]). 모멘텀 `raw_payload`(압축 575 MiB [S6])는 읽는 코드를 찾지 못했다(`rg "\.raw_payload"` 결과에 이 테이블 reader 없음 [C]).
3. **표 3의 조치(티켓 1·2·5–8)를 모두 하면 약 5.6 GiB를 줄이고, 하루 증가량이 약 1.3 GiB에서 약 0.3 GiB로 내려간다**(표 3 맨 아래 계산, 분봉 압축·점수 회차 간격은 별도). 줄인 공간을 OS에 돌려주려면 테이블 재작성(VACUUM FULL 또는 pg_repack)이 필요하다.
4. **Quantus와 TradingView는 aside 측정으로 채웠고(설계 세션 hk 8652 댓글 49162·49163), Toss 스크리너·AI 신호는 아직 `unknown (aside 대기)`다.** 참조 저장소 `finance-ref-analysis@619a3dd`에는 Quantus 내용도 응답 시간·캐시 헤더 측정도 없다. 확인된 구조: Quantus는 SSR HTML + 정적 JSON(`max-age=0, must-revalidate`) + Azure Blob JSON, 실시간 시세만 20초 폴링, 장 마감 후 약 1시간 안에 데이터 파일 갱신. TradingView는 CSR, `Cache-Control`·`ETag` 없이 매 요청 원본 처리, 요청은 사용자 동작 때만(폴링 없음), 시세는 WS 푸시로 보인다. 내가 직접 한 익명 GET(Toss 11회, Quantus 3회)은 부록 B에 있다.
5. **이미 멈춘 수집이 있다.** `fnguide_snapshots`의 마지막 적재는 2026-12-03, `investor_flow_snapshots` 마지막 `snapshot_date`는 2026-12-07, `kr_krx_short_balance_daily` 마지막은 2026-11-25다 [S3][S8]. 수집 작업 상태는 이 문서 범위 밖이라 원인은 확인하지 않았다(티켓 11).

근거 표기: `[S#]` = pi DB 읽기 전용 SELECT(부록 A, UTC 시각), `[M#]` = 내가 측정한 익명 GET(부록 B), `[Q:…]`·`[TV:…]` = 설계 세션이 m1 aside(로그인 세션, 읽기 전용)로 측정해 hk 8652 댓글 49162(Quantus, 2026-12-10 17:06–17:14 KST)·49163(TradingView, 17:03–17:13 KST)에 올린 값, `[R:파일]` = `~/work/finance-ref-analysis-ro` 파일(`619a3dd`), `[D:파일]` = AT 레포 문서, `[C]` = 코드 grep(`auto_trader@4add04f2c`). 크기 단위는 MiB(`pg_size_pretty`와 같다).

---

## 표 1. 벤치마크 필요 데이터

| # | 사이트·화면 | 보이는 데이터 필드 | 갱신 주기(관측) | API 모양(엔드포인트·페이징·push/poll) | 캐시 | 응답 시간 | 근거 |
|---|---|---|---|---|---|---|---|
| 1 | Quantus 시그널(`/signal`) | 종목, 신호 3종: 52주 신고가(임박/돌파), 거래량(서지/돌파), RS(1–99, 90 이상 리더), 종목 등급, 시장온도("어제 42 → 오늘 46"). 화면 표기 "11,202종목 · KR 2026-12-10 · US 2026-12-09 종가 기준". 보드 3,005행 중 KR KOSPI/KOSDAQ 405행(12-07 캡처) | 데이터 파일이 KR 장 마감 후 한 시간 안에 갱신: `board_hot.json`·`today.json` `last-modified: 10 Dec 2026 07:48:47 GMT`(= 16:48 KST). 파일 안 `generated_at: 2026-12-10 07:27`(시간대 표기 없음). 실시간 시세만 20초 폴링 | SSR HTML에 보드·필터·종목행 포함(`__next_f` 스트리밍) + 정적 JSON 하이드레이션: `GET /signal/data/board_hot.json?v=202612100727`(373,619 B br → 2,650,149 B), `GET /signal/data/today.json`(3,101 → 8,949 B), `GET /signal/api/market-index`, `GET /signal/api/live-quotes?codes=…`(35종목), `GET /signal/api/coin/live`. WebSocket·SSE 없음. 60초 관찰에서 `coin/live`와 `live-quotes`만 정확히 20초 간격 반복 | HTML `private, no-cache, no-store, max-age=0, must-revalidate`(`x-vercel-cache: MISS`). 데이터 JSON `public, max-age=0, must-revalidate` + `last-modified`(ETag 없음). `api/market-index` `public`, `age: 50`, STALE→HIT. `api/live-quotes`·`coin/live` `public`, `age: 0~10`, HIT | HTML TTFB 484 ms/총 1,259 ms(aside), `board_hot.json` 225 ms, `today.json` 51 ms, `market-index` 79 ms, `live-quotes` 54 ms, `coin/live` 74 ms. 내 익명 GET 3회: TTFB 0.15–0.35 s | [Q:hk 8652 댓글 49162], [M3], [D:docs/research/8600-kr-signals-vs-quantus.md:3,13–16] |
| 2 | Quantus 스크리너(`/signal/screen`) | 프리셋 KR 18개, 지표 118개(descriptive·grade·valuation·profitability 등). 결과는 `total` + 종목 행(2,445종목 중 10행 표시), 시가총액 내림차순. 화면에 데이터 기준일 라벨 없음(오늘 남은 실행 2회만 표시) | 12-09 캡처 상위 179행 종가가 12-08 일봉 마지막 종가와 일치. 등급 인덱스 `grades_index.json` `last-modified: 07:48:46 GMT`, 내부 값 `2026-12-10 07:27`. 60초 관찰에서 네트워크 요청 0건("자동 갱신 없음" 명시) | 결과 표는 SSR HTML에 포함. `GET /signal/api/screener/filters`(4,481 B → 24,675 B), 필터 변경 시 **`POST /signal/api/screener/run`**(11,163 B; GET은 405), `GET /signal/data/grades_index.json`(127,239 → 817,512 B). 폴링·WS·SSE 없음 | HTML `private, no-cache, no-store`. `api/screener/filters` `no-store`(ETag 없음). `grades_index.json` `public, max-age=0, must-revalidate`+`last-modified`. `run` 응답 헤더는 실행 쿼터(잔여 2회) 때문에 열지 않음 → unknown | HTML TTFB 514 ms/총 1,356 ms, `filters` 81 ms(재요청 138 ms), `run` 95 ms, `grades_index.json` 179 ms | [Q:49162], [D:docs/research/8614-quantus-metric-map.md:3], [D:docs/research/8623-screener-iteration.md:3] |
| 3 | Quantus 등급(`/signal/stock/A005930`) | value/growth/profit/quality/momentum 등급(0–100, 업종 내 백분위), 종합등급(삼성전자 A+, 반도체 135곳 중 2위), 종가·재무 요약·공시 | 상세 JSON `webdata/detail/A005930.json` `last-modified: 10 Dec 2026 07:43:57 GMT`, 재무 `webdata/fin/A005930.json` `last-modified: 06 Dec 2026 04:34:36 GMT`(주 단위로 보임). 화면 문구 "장중 1분마다 확인해요" 이나 실측 `live-quotes` 폴링은 20초 주기(1주기 2회), 장 마감 후에도 계속 | 가격·등급·재무 요약은 SSR HTML에 포함. 하이드레이션은 Azure Blob CDN JSON: `GET quantuswebpub.blob.core.windows.net/webdata/detail/A005930.json`(35,142 B), `…/fin/A005930.json?v=…`(25,866 B). `GET /signal/api/financials/A005930`(875 B), `/disclosures/A005930`(1,160 B), `/live-quotes?codes=…`. WS·SSE 없음 | `detail` `public, max-age=300` + ETag. `fin` Cache-Control 없음 + ETag. `api/financials`·`disclosures` `public`, `age: 9~10`, HIT. HTML `private, no-cache, no-store` | HTML TTFB 168 ms/총 886 ms, Blob `detail` 207 ms(웜 73 ms), `fin` 198 ms, `api/financials` 95 ms, `disclosures` 104 ms, `live-quotes` 71–110 ms(1회 2,265 ms 스파이크) | [Q:49162], [D:docs/research/8615-kr-grades.md] |
| 4 | Quantus 백테스트·전략 | 전략 페이지: 시작일, 총수익, 연수익, MDD(예 `bitcoin/golden-cross` 613.20%, 23.80%, -66.80%), 자산배분 13개 전략의 월별 수익 | 과거 값 재현이 목적이라 일 단위 갱신 여부는 unknown | 페이지 단위 SSR로 보임(미확인) | unknown | unknown | [D:docs/research/8634-strategy-replica.md:16–26,52–64] |
| 5 | Toss 스크리너("주식 골라보기") | 필터 이름·기간(`DAY_1`, `QUARTER`, `TTM`)·비율은 소수(15% = `0.15`), 프리셋 11개 | 2026-12-09 캡처. 주기 unknown (aside 대기) | 엔드포인트 unknown (aside 대기). AT는 `filter_chunk_0.js`·`screener_ui.json` 캡처로 필터 정의만 확인 | unknown (aside 대기) | unknown (aside 대기) | [D:docs/research/8614-quantus-metric-map.md:5], [D:docs/research/8623-screener-iteration.md:553] |
| 6 | Toss 랭킹(투자자별 순매수·업종 등락) | 순위, 종목/업종, 금액(KRW), 등락률, `rankedAt`(제공자 시각) | AT 수집 10분(08–20 KST 평일), 하루 투자자 스냅샷 932–1,286건, 업종 896–1,340건 | OpenAPI v1.2.x `GET /api/v1/rankings`, RANKING 그룹 5 TPS (poll). 종목 수급은 `STOCK_TRADING_TREND` 10 TPS | unknown | unknown (OpenAPI 직접 측정은 자격증명이 필요해 하지 않음) | [C: config/collection_registry.yaml at-toss-rankings-capture], [S10], [D:docs/agent-contracts/market-data-and-screener-contracts.md "KR 수급·이벤트 신호 조회"] |
| 7 | Toss AI 신호 | `signalId`, 방향, 카테고리, `profitLossRate`, 근거 뉴스(`newsId`·제목·언론사·시각) | AT 캡처 15분 주기(`7,22,37,52` 분). 저장 839건(12-01~12-10) | 웹 내부 API를 aside로 캡처(AT 쪽 값만). 엔드포인트 unknown | unknown | unknown | [C: config/collection_registry.yaml at-toss-ai-signals], [S15] |
| 8 | Toss 웹 시세·장 시간 | 세션 시간표(`trading-hours/integrated`: KR 08:20–20:00, US 데이마켓 10:00–17:50 KST 등), 시세(`stock-prices/main-session`) | 시세는 실시간(참조 문서 주장). 시간표는 정적 | `GET wts-api.tossinvest.com/api/v2/system/trading-hours/integrated`: 익명 200, 5,048 B, HTTP/1.1. `GET wts-info-api.tossinvest.com/api/v4/stock-prices/main-session?productCodes=…`: 익명 **400 `invalid-client-state`**(CloudFront 경유, HTTP/2) | 시간표 응답에 `Cache-Control`·`ETag`·`Age` 헤더 없음(`Server: nginx`). 시세 오류 응답은 `x-cache: Error from cloudfront` | 시간표 35–44 ms(5회). 시세 오류 응답 38–52 ms(5회) | [M1][M2], 참조 문서는 시세가 "로그인 불필요"라 했으나 오늘 익명으로는 400: [R:comparison/at-gap-observation.md §③] |
| 9 | TradingView 스크리너(`/screener/`) | 시세·`price_target_*`·`recommendation_mark`·`price_earnings_ttm`·`price_book_ratio`·`dividends_yield`·`earnings_release_date`·시가총액 등 컬럼 100+. 모든 행에 "20 분 지연 호가" 툴팁 | 데이터 폴링 없음(70초 관찰 중 데이터 요청 0건). 로드 1회와 리프레시·필터 변경 때만 요청. 반복 요청은 `GET data.tradingview.com/ping` 약 10.0초 간격뿐. 시세 값(삼성전자 186,900 KRW)이 70초간 불변 | **`POST https://screener-facade.tradingview.com/screener-facade/api/v1/standalone-screener/scan?screener_key=stock&version=66`**(디코드 본문 48,497 B, gzip chunked). 참조 문서의 `scanner.tradingview.com/{market}/scan` POST와는 다른 호스트. 순수 CSR(HTML 170,920 B에 표 행·값 없음). WS 호스트 설정 `wss://pushstream.tradingview.com`, `data.tradingview.com`은 있으나 프레임 미포착 | **`Cache-Control`·`ETag`·`Age` 모두 없음**. `via: cloudfront`, `x-cache: Miss from cloudfront`, `x-cache-level: hit1`, `server: tv`, CORS preflight `max-age: 86400`. 페이지 HTML `Cache-Control: max-age=0` + `Expires` 즉시 만료 | scan POST 304 ms, 440 ms, 318 ms(3회). HTML 412 ms | [TV:hk 8652 댓글 49163], [R:comparison/acquisition-methods.md §2] |
| 10 | TradingView 기술 지표(`/symbols/KRX-005930/technicals/`) | MA·오실레이터 투표와 종합(약 70개 필드, 1W 등 `|타임프레임` 접미). 화면은 "포스트 마켓 · 20 min delayed", `마지막 업데이트 16:46 → 16:49 → 16:51 GMT+9`, 정규 186,900 KRW +2.47%, 포스트마켓 187,200 KRW | 값은 타임프레임 탭을 바꿀 때만 조회(62초 관찰 중 데이터 요청 0건). 헤더 시세는 HTTP 요청 없이 갱신됨 → **WS 푸시(간접 확인)** | **`GET https://scanner.tradingview.com/symbol?symbol=KRX%3A005930&fields=…&no_404=true&label-product=popup-technicals`**(디코드 2.3–2.6 KB, gzip). CSR(HTML 282,362 B에 지표 값 없음). 반복 요청은 `data.tradingview.com/ping` 약 10.0초 간격 | `Cache-Control`·`ETag`·`Age` 없음, `x-cache: Miss from cloudfront`, `x-cache-level: hit2`, CORS `max-age: 86400`, `vary: Origin`. 매 요청이 원본 처리 | 193, 206, 218, 225 ms(타임프레임 전환마다), HTML 591 ms | [TV:49163], [D:docs/research/8628-technical-rating.md] |
| 11 | (비교용) Naver 모바일 JSON | 시세·밸류에이션·수급·컨센서스·공시 | 컨센서스 `createDate` 일별, 시세 `pollingInterval=7000` ms | `m.stock.naver.com/api/stock/{code}/{integration,trend,disclosure}` 등 GET, 인증 없음 | unknown | 참조 문서에 없음, 직접 측정 안 함 | [R:comparison/acquisition-methods.md §1] |

참조 저장소 주의: `comparison/api-access.md`의 Toss 엔드포인트·TPS 표(`/v1/market-data/quotes`, Account 10/Market 50/Orders 20)는 AT의 실제 Toss 클라이언트 계약(RANKING 5 TPS, STOCK_TRADING_TREND 10 TPS, ORDER 10 TPS)과 다르다. 이 문서는 AT 계약 쪽을 따랐다. [R:comparison/api-access.md "Rate Limits"] 대 [D:docs/agent-contracts/broker-and-ledger-contracts.md 토스증권 Open API 절].

---

## 표 2. AT 커버리지 (벤치마크 필드별)

writer·reader는 `auto_trader@4add04f2c`의 `경로:줄`이다.

| 벤치마크 필드 | AT 테이블·컬럼 | 상태 | writer | reader (최소 1개) |
|---|---|---|---|---|
| 52주 신고가·거래량·RS 신호(Quantus 1) | `research.kr_signal_events`(1,280행), `kr_signal_runs`(2행, 최신 세션 2026-12-09) | 있음 (작음) | `app/services/kr_signals/store.py:59` | `app/routers/kr_signals.py:27` [S15] |
| 스크리너 프리셋 결과(Quantus 2, Toss 5) | `research.kr_screener_runs/rows` | 코드 있음, **행 0** | `app/services/kr_screener/store.py:16,26` | `app/routers/kr_screener.py:31` [S15] |
| 업종 내 등급(Quantus 3) | `research.kr_grade_runs/rows` | 코드 있음, **행 0** | `app/services/kr_screener/store.py:121` | `app/routers/kr_screener.py:47` [S15] |
| 기술 등급(TradingView 10) | `research.technical_rating` | **pi에 테이블 없음**(`to_regclass` null, 마이그레이션 미적용) | hk 8628 코드 | `/trading/api/technical-rating` [S15] |
| 시장 온도(Quantus·TradingView 보조) | `research.kr_market_temperature` | 코드 있음, **행 0** | hk 8611 코드 | `/trading/api/kr-market-temperature` [S15] |
| 종가·거래량·시가총액·상장주식수 | `public.krx_official_daily`(700,798행, 253 세션) | 있음 | `app/services/krx_official_daily/store.py:27` | `app/services/kr_screener/inputs.py:59` [S8] |
| 일봉 OHLCV(KR/US/crypto) | `public.kr_candles_1d`(940,953행), `us_candles_1d`(1,372,242행), `crypto_candles_1d` | 있음 | `app/services/daily_candles/` (일봉 동기화) | `app/services/retro_v1/daily_bars.py` [S9] |
| 분봉(KR/US/crypto) | `research.kr_candles_1m`, `research.us_candles_1m`, `public.crypto_candles_1m` | 있음 | `app/services/research_candles/session_minutes_collector.py:477` | `app/services/kr_session_replay/reader.py` [S9] |
| PER·PBR·ROE·배당수익률·52주 | `public.market_valuation_snapshots`(naver_finance KR, tvscreener US), `invest_kr_fundamentals_snapshots`(tvscreener_kr) | 있음 | `app/services/market_valuation_snapshots/repository.py:120` | `app/services/kr_screener/inputs.py:66` [S8] |
| 재무제표·EV/EBITDA·FCF·DPS | `public.fnguide_values` 섹션 `finIncome/finBalance/finCashFlow/invValueIndex/invDividend` | 있음 | `app/services/fnguide_consensus/writer.py:101` | `app/services/kr_screener/inputs.py:126` [S17] |
| 컨센서스 목표가·투자의견·추정치 | `fnguide_values` 섹션 `consensus`; `public.analyst_consensus_snapshots`(0 MiB) | FnGuide 쪽만 사용 | `app/services/fnguide_consensus/writer.py:101` | `app/services/candidate_scoring/non_price.py:19`, `app/services/fnguide_consensus/query.py:199` |
| 종목별 외인·기관·개인 순매수 | `public.investor_flow_snapshots`(339,096행, 마지막 12-07) | 있음, 최근 2세션 공백 | `app/services/investor_flow_snapshots/repository.py:80` | `app/services/kr_screener/inputs.py:143`, `app/services/level_plans/readers.py:688` [S8] |
| Toss 투자자별 순매수 랭킹 | `research.toss_investor_ranking_snapshots/rows` | 있음 | fillwire 직접 쓰기(`docs/contracts/market-data-writer.md`) | `app/services/candidate_scoring/investor_flow.py:36` [S10] |
| Toss 업종 랭킹·업종 트리 | `research.toss_sector_ranking_*`, `toss_sector_tree_versions`, `toss_sectors`, `toss_sector_members` | 있음 | fillwire 직접 쓰기 | Factortrail 보드(PG 직접) [C: factortrail@db15aa7 internal/providers/boarddata/postgres.go] |
| Toss AI 신호 | `public.toss_ai_signals`(839행), `toss_ai_signal_news`(5,785행) | 있음 | `app/services/toss_ai_signals/store.py:33` | `app/services/candidate_scoring/event_direction.py:74` |
| 장중 급등·급락(Toss/KIS/Alpaca/Benzinga 랭킹) | `public.invest_momentum_event_snapshots`(1,241,094행) | 있음 | `app/services/invest_momentum_events/repository.py:60` | `app/services/retro_v1/us_mover_causes.py:119` [S6] |
| 공매도·대차·신용 일별(Toss) | `public.kr_short_selling_daily`(7 MiB), `kr_securities_lending_daily`(6), `kr_credit_trades_daily`(15) | 있음 | `app/services/kr_short_credit/store.py:39` | `app/services/kr_short_credit/reader.py` (MCP 연결은 계약상 없음) [S14] |
| KRX 공매도 잔고(종목별) | `public.kr_krx_short_balance_daily`(1,934,541행, 2024-01-02~2026-11-25) | 있음, **reader 호출자 없음** | `app/services/krx_short_balance/store.py:21` | `app/services/krx_short_balance/reader.py:52` 정의만 있고 패키지 밖 호출 없음 [C] |
| 프로그램 매매 | `public.kr_program_trading_observations` | 코드·표 있음, 행 없음(0 MiB, `reltuples` -1) | hk 8035 코드 | 없음 [S14] |
| 증시자금·신용잔고(KOFIA) | `public.kofia_market_funds_daily` 등 3개 | 코드·표 있음, 행 없음 | hk 8200 코드 | 없음 [S14] |
| 시장 전체 투자자·예탁금(Naver) | `public.kr_market_investor_net`(144행), `kr_market_deposit_credit` | 일부 | `scripts/collect_kr_market_daily.py` | `read_market_daily_context` |
| 뉴스·공시 | `public.news_articles`(50,265행), `market_events`(dart/naver_disclosure 등) | 있음 | `app/services/market_events/repository.py:545` | `app/services/candidate_scoring/non_price.py:29` |
| 레벨 플랜·후보 점수(AT 자체 산출) | `public.level_plans`(57,569행), `review.candidate_scoring_runs`(1,253행) | 있음 | `app/services/level_plans/store.py:81`, `app/services/candidate_scoring/runs.py:42` | `app/services/candidate_outcomes/readers.py:52` |
| Quantus 정확 대체: 백테스트 엔진 결과 | 없음 | **missing** (연구 코드 `research/`만) | — | — |
| TradingView 아이디어·롱숏 커뮤니티 | 없음 | **missing** (참조 문서도 "미연동") | — | — |

---

## 표 3. AT 저장 테이블: 유지/축소/삭제

100 MiB 이상 테이블 22개(합계 약 10.5 GiB, DB 전체의 95% [S1][S2])와 표 1·2에 나온 나머지를 다룬다. 크기는 인덱스·TOAST 포함 `pg_total_relation_size`(하이퍼테이블은 `hypertable_size`). 증가량은 최근 일 행수 × 행당 바이트로 계산했다(방법은 각 칸). "추정"은 측정하지 않은 가정이다.

| 테이블 | 크기 | 행수/일·증가 | 코드가 읽는 컬럼 | raw 읽는 코드 | 판정 | 최소 저장 필드 | 주기 | 보존 | 조치 후 크기 | 건드리는 append-only 계약 |
|---|---|---|---|---|---|---|---|---|---|---|
| `fnguide_values` | 4,234 | 336만 행/일, **847 MiB/일** (16.79M행/5일 [S1][S3]) | 코드가 읽는 항목만(`non_price.py:19`, `inputs.py:126`, `query.py:199`): 하루 값의 11.5% [S11] | 해당 없음 | **축소** | 읽는 섹션·항목(Consensus 1,215 + Invest 5,980 + Finance 8,964행/100종목·일 [S17]) 중 값이 안 바뀐 Finance는 저장 생략 | Consensus·Invest 일 1회, Finance는 변경 때만(변경 0/91,520 [S5]) | 종목·페이지 최신 + PIT 이력(서버가 `observed_date <=`로 읽음) | 방법: 하루 (1,215+5,980)×25.46 = 18.3만 행 × 264 B(4,234 MiB/16.79M행) = **46 MiB/일**. 기존 5일치 정리 후 약 **290 MiB**(−3,944). 값 단위 변경 저장(티켓 1b)이면 하루 약 2.3 MiB | 계약 hk 6508(`ON CONFLICT DO NOTHING`)은 유지. DB 트리거는 없음 [S16] |
| `fnguide_snapshots` | 352 | 7,632행/일(2,545종목), 70 MiB/일 [S3] | `symbol,page,status,observed_date,fetched_at,created_at,id` | `raw_embedded`: **읽는 코드 없음**(쓰는 `writer.py:45`, `parser.py:518`만 [C]). 합계 273 MiB [S3] | **축소** | `raw_embedded`를 쓰지 않음(`raw_reason`만; CHECK `app/models/fnguide.py:50`가 둘 중 하나를 요구) | 일 1회 | 최신 + PIT 이력 | 352 − 273 = **약 79 MiB** | hk 6508 "원문은 128KiB 이하만 저장" 문구 변경 |
| `invest_momentum_event_snapshots` | 1,234 (힙 932 + 인덱스 302) | 14.9만 행/일(US 137,501 + KR 11,700, 12-09), **약 148 MiB/일** [S6] | `market,trading_date,order_type,symbol,rank,change_rate,trade_value,surface,source,first_received_at,asset_type,field_reasons,snapshot_at` (`us_mover_causes.py:119`, `kr_symbol_funnel/reader.py:51`, `retro_candidates_day.py:65`) | `raw_payload`: **읽는 코드 없음**(쓰는 `builder.py:113` 등만). 압축 575 MiB [S6] | **축소** | `raw_payload`를 쓰지 않음. 오래된 US 행은 (심볼,세션,방향)별 최초 포착만(137,501행 → 14,029행 [S12]) | 5분(KR 9–15시, US 04–20 ET) 유지 | US 전체 7일 + 최초 포착 30일, KR 전체 | 행당 557 B(659 MiB/1.241M행) 기준: 7일 전체 약 0.55 GiB + 최초 포착 13.7 MiB/일 → 30일 정상 상태 **약 0.85 GiB**(현재 방식 30일 약 4.3 GiB) | hk 6154 "삽입 전용 관측 로그"(코드 규칙, DB 트리거 없음 [S16]). hk 6510·6663 필드 의미는 유지 |
| `research.us_candles_1m` | 606 | 27.2만 행/일, **약 79 MiB/일**(305 B/행) [S1][S9] | OHLCV·`time_utc,symbol,venue,session_segment,retrieved_at` | 해당 없음 | **축소** | 변경 없음. 7일 지난 청크 Timescale 압축 + 보존 180일(보존 정책이 research 쪽엔 없음 [S9]) | 5분 | 180일 | **추정** 압축률 미측정이라 숫자 없음. 티켓 3에서 청크 한 개로 먼저 측정 | hk 6145 `retrieved_at` 최초 수신 의미는 새 행에만 해당하므로 유지 |
| `research.kr_candles_1m` | 449 | 14.1만 행/일, **약 40 MiB/일**(297 B/행) [S9] | 동일 | 해당 없음 | **축소** | 위와 같음 | 5분 | 180일 | 위와 같음 | hk 6145, hk 6757 `kr_auction_minute_revisions` 별도 |
| `public.us_candles_1d` | 439 | 13,387 종목 × 약 100일(1.37M행). 개정 `us_candles_1d_revisions` 하루 1.4–1.5만 행 [S19] | OHLCV, `adj_close` | 해당 없음 | **유지** | — | 일 | 전체 | 변경 없음. 개정 표(214,963행, 80 MiB)가 하루 약 6 MiB씩 늘어 **관찰만**(매일 약 15k개 봉이 바뀌는 이유는 확인하지 못함) | hk 7095 개정 표 append-only 트리거 [S16] |
| `public.kr_candles_1d` | 214 | 4,055 종목, 940,953행 [S9] | OHLCV | 해당 없음 | **유지** | — | 일 | 전체 | 변경 없음 | hk 7095·8568 개정 로그 |
| `research.kr_candles_1m_toss` | 315 | **쓰기 중단**(마지막 2026-09-29, 117만 행 [S9]) | 앱 코드 reader 없음(`research/toss_phase2/load.py`, `scripts/backfill_…` 쓰기, `diagnose_collection_usage.py`만 [C]) | 해당 없음 | **삭제**(파일로 내보낸 뒤) | — | — | 연구 증거로 필요하면 parquet 보관 | **0** (−315) | hk 1086 계약 문서 갱신. 운영자 결정 필요 |
| `public.kr_candles_1m` / `us_candles_1m` | 164 / 83 | 쓰기 중단(KR 11-17, US 11-30 [S9]) | `kr_intraday/_repository.py:66` 등 읽기 경로는 남음 | 해당 없음 | **유지**(90일 보존 정책으로 2027-02 전에 자연 소멸 [S9]) | — | — | 90일(정책 있음) | 자연 감소 | hk 6145 "public 1m writer 은퇴" |
| `public.crypto_candles_1m` | 112 | 3.7–4.2만 행/일, 약 8 MiB/일 [S9] | OHLCV | 해당 없음 | **유지** | — | 1분 | 현재 무제한 → 90일 권장 | 90일 약 0.7 GiB(추정: 8 MiB/일 × 90) | hk 6701 |
| `kr_krx_short_balance_daily` | 596 | 1회 이관(706 세션, 2,740행/세션 [S7]). 증가 없음 | **읽는 코드 없음**: `read_visible_balance`(`reader.py:52`)의 패키지 밖 호출자 0 [C] | 해당 없음 | **축소** | 최근 252 세션만 유지. 전체는 운영자 추출 파일(`source_sha256` 열)에서 다시 가져올 수 있음 | 이관 시 1회 | 252 세션 | 596 × 252/706 = **약 213 MiB**(−383) | hk 7347 + DB 트리거 `insert_only`/`no_truncate` [S16] → 정리 마이그레이션이 트리거를 우회해야 함, 운영자 결정 |
| `market_valuation_snapshots` | 438 | 9,000–14,700행/일, 약 12 MiB/일 [S8] | `per,pbr,roe,dividend_yield,market_cap,high_52w,low_52w,snapshot_date,source` (`inputs.py:66`) | `raw_payload`: 저장된 행을 읽는 코드 없음(`_missing_reasons`·`_field_provenance`는 빌더만 씀 `jobs/market_valuation_snapshots.py:240` [C]). 합계 162 MiB [S8] | **축소** | `raw_payload`를 `_missing_reasons`·`_field_provenance` 두 키만(KR 키 하나가 평균 133 B [S18]) | 일 1회 | 120세션 | 약 330 MiB(−108; 방법: 162 MiB → 약 50 MiB) | 트리거 없음. hk 5754 사유 코드는 유지 |
| `market_events` | 348 | 387,631행(dart 222k, naver_disclosure 60k …) [S7] | `raw_payload_json`의 `rcept_dt`·`time`·`impact_hint`·`symbol_resolution_reason` 등(`arm_comparison.py:84`, `event_direction.py:433`) | 읽음 (필드 일부) | **유지** | — | 수시 | 유지 | 변경 없음 | — |
| `market_event_revisions` | 187 | benzinga `news_reaction` 40,458행(79 MiB) + `option_activity` 31,890행(27 MiB) 등 [S8] | `retro_symbol_events`·`us_mover_causes`가 읽음(`option_activity`) | `news_reaction`은 비공개 opt-in이라 읽는 코드 없음 [C] | **삭제 일부**(`news_reaction` 계열) | — | 이미 `RETIRE-candidate`(레지스트리 `at-benzinga-news-quantified-*`) | — | `news_reaction` 개정 + 이벤트 3,976 + 값 약 7만 행 제거 약 **−118 MiB**(방법: 79 MiB 페이로드 + 인덱스 몫 + 값 행 12.8% × 115 MiB) | hk 6513·7188. 개정 표 `append_only` 트리거 [S16] → 우회 마이그레이션 + 운영자 결정 |
| `market_event_values` | 115 | 557,566행 | `query_service`, `event_direction.py` | 해당 없음 | **유지**(위 `news_reaction` 값만 정리) | — | — | — | 위 −118에 포함 | — |
| `invest_kr_fundamentals_snapshots` | 170 | 약 4,300행/일(tvscreener_kr 293,196행/68일) [S8] | `screener_service`·`kr_fundamentals_tv_screener` 컬럼들 | `raw_payload`: 읽는 코드 없음(`builder.py:213`, `repository.py:45`는 쓰기). 합계 39 MiB [S8] | **축소** | `raw_payload` 생략 | 일 | 120세션 | 약 131 MiB(−39) | 트리거 없음 |
| `review.candidate_scoring_runs` | 158 | 하루 약 425회(12-09) × 116 KiB = **약 48 MiB/일**. `change` 회차가 개수·바이트의 90% 이상(KR 361/22, US 490/12, upbit 239/39 [S13]) | `payload` 안 `buy/sell/…` 보드(`candidate_outcomes/readers.py:52`, `routers/candidate_scoring.py:133`) | 해당 없음 | **축소** | 변경 회차에 최소 간격(시장 시간 30분)을 둠. 점수·계획 규칙은 그대로 | 현재 `change` 변경 감지 5분/15분 | 무제한(트리거로 삭제 불가) | **추정** 하루 60회 이하 × 116 KiB = 약 6.8 MiB/일(−86%). 레벨 플랜 생성도 같은 횟수로 줄어듦 | hk 7911·8012. `trg_candidate_scoring_append_only` [S16] → 이미 저장분은 못 줄임, 앞으로만 |
| `public.level_plans` | 108 | 12-10 부분일 8,704행, 12-09 12,090행 이상, 약 10 MiB/일(58,719행/9일 [S8]) | 레벨 플랜 v2 필드, `inputs`(57 MiB)의 `scoring_*`·`held` | `inputs` 일부 읽음 | **유지** | — | 2시간 배치 + 변경 회차 | 유지 | 변경 없음. 위 `candidate_scoring_runs` 간격을 줄이면 함께 감소 | hk 8003 "같은 버전도 새 행" 규칙, `insert_only` 트리거 [S16] |
| `news_articles` | 156 | 약 6,200건 쓰기(통계 기준) [S10] | `title,url,published_at,…` | 본문 컬럼 `article_content` 길이 0 [S8] | **유지** | — | 5분 | 유지 | 변경 없음. 정지된 `http_naver_stock_aggregate` 31,223행은 보류 피드라 운영자 결정 대상(hk 5751) | hk 5751 삭제 목록 |
| `investor_flow_snapshots` | 124 | 약 3,700행/일(마지막 12-07) [S8] | `foreign_net,institution_net,individual_net,close,…` | 해당 없음 | **유지** | — | 평일 18:10 KST | 유지 | 변경 없음 | — |
| `public.krx_official_daily` | 122 | 약 2,800행/일, 0.5 MiB/일 | `close_price,market_cap,trade_value,listed_shares,…` | 해당 없음 | **유지** | — | 평일 08:30 KST | 유지 | 변경 없음 | hk 6586 `insert_only` [S16] |
| `research.toss_sector_ranking_rows` | 103 | 약 9.8만 행/일, 약 11 MiB/일 [S10] | `sector_id,rank,change_rate,trading_amount` | 해당 없음 | **축소** | 14일 전체, 이후 시간당 1건 | 10분 | 14일 전체 + 시간당 | 14일 약 160 MiB에서 정체(추정: 11 MiB/일 × 14) | hk 7826 `append_only` 트리거 [S16] → 우회 마이그레이션 |
| `research.toss_investor_ranking_rows` | 76 | 약 9.3만 행/일, 약 8.5 MiB/일 [S10] | `symbol,rank,amount_krw` | 해당 없음 | **축소** | 위와 같음 | 10분 | 14일 전체 + 시간당 | 14일 약 120 MiB에서 정체(추정) | hk 7826 |
| `invest_screener_snapshots` | 72 | 약 9,400행/일(47,028행/5일 [S8]) | 스크리너 컬럼 | `closes_window` 20 MiB 읽음(`consecutive_up_days`) | **유지** | — | 일 | 5거래일(`--keep-trading-days`) | 변경 없음 | hk 5752 |
| `upbit_exec_candidate_rows` | 54 | 25,038행 | `payload` 등 | 읽음 | **유지** | — | 15·30분 | 유지 | 변경 없음 | hk 7356 `insert_only` |
| `kr_short_selling_daily`·`kr_securities_lending_daily`·`kr_credit_trades_daily` | 7·6·15 | 일 1회 | `kr_short_credit/reader.py` | 해당 없음 | **유지** | — | 평일 19:30 KST | 유지 | 변경 없음 | hk 7288 |
| `research.kr_signal_*`·`kr_screener_*`·`kr_grade_*`·`kr_market_temperature`·`kr_swing_*` | 각 0–1 | 거의 없음 [S15] | — | — | **유지**(새 기능, 아직 거의 비어 있음) | — | 일 | — | 변경 없음 | hk 8600·8614·8615·8231·8611 |
| `kr_market_*`·`kofia_*`·`kr_program_trading_observations` | 0 | 행 없음 [S14] | — | — | **유지** | — | — | — | 변경 없음 | hk 6786·8200·8035 |

### 합산 (표 3의 숫자만 더한 것)

| 항목 | 현재 | 조치 후 | 차이 | 계산 |
|---|---|---|---|---|
| 일회성 크기 | `fnguide_values` 4,234 + `fnguide_snapshots` 352 + 모멘텀 1,234 + 공매도 잔고 596 + `kr_candles_1m_toss` 315 + `market_valuation_snapshots` 438 + `invest_kr_fundamentals_snapshots` 170 + `news_reaction` 계열 118 = 7,457 MiB | 290 + 79 + 659 + 213 + 0 + 330 + 131 + 0 = 1,702 MiB | **−5,755 MiB (약 5.6 GiB)** | 위 표의 칸별 값 |
| 하루 증가량 | 847(fnguide_values) + 70(fnguide_snapshots) + 148(모멘텀) + 79+40+8(분봉) + 48(점수 회차) + 12(valuation) + 20(Toss 랭킹) + 10(레벨 플랜) = **약 1,282 MiB/일** | 46 + 5(스냅샷 헤더) + 79(7일 전체 구간; 정상 상태 13.7 + KR 포함) + 압축 전 분봉 127 + 7 + 8 + 20 + 10 = **약 300 MiB/일**. 분봉은 압축 정책 측정 후 별도 감소 | 약 −980 MiB/일 | 분봉 압축은 추정이 없어 0으로 둠 |

주의: 위 증가량은 FnGuide가 5일치만 쌓여 있어 하루 값이 같다고 본 근사다. 분봉 압축률은 측정하지 않아 숫자에 넣지 않았다.

---

## 표 4. 보드 노출 (board.robinco.dev)

보드 코드 기준은 `factortrail@db15aa7`(`~/work/factortrail.fthk8399-movers-live`) 라우트 목록(`internal/board/board.go:178–193`)이다. 기본 체크아웃 `~/work/factortrail`은 `4e111bf`(#3)로 오래되어 쓰지 않았다. 이 커밋이 main인지는 확인하지 못했다.

현재 보드가 PG에서 직접 읽는 테이블: `research.kr_candles_1m`, `us_candles_1m`, `kr_rsi_5m`, `public.invest_momentum_event_snapshots`, `kr_candles_1d`, `us_candles_1d`, `krx_official_daily`, `symbol_sectors`, `kr_symbol_universe`, `us_symbol_universe`, `toss_ai_signals`, `research.toss_investor_ranking_*`, `toss_sector_*` [C: factortrail@db15aa7 `rg "FROM|JOIN"` 결과].

| 데이터 | 보드 화면 | 읽기 경로 | 필요한 grant·작업 |
|---|---|---|---|
| 급등·급락(모멘텀) | 기존 `GET /movers` | PG 직접(grant hk 8203 있음) | 없음. 티켓 2 뒤에도 같은 컬럼만 읽으므로 호환 |
| 분봉·종가 | 기존 `GET /symbol` | PG 직접(hk 7788) | 없음 |
| Toss AI 신호·Toss 랭킹·업종 | 기존 `/symbol`·보드 | PG 직접(hk 7826 grant 있음) | 없음. 티켓 9(보존 정리) 뒤에도 최근 14일은 그대로 |
| Quantus식 신호(52주·거래량·RS) | **새** 화면 `/signals` | AT HTTP `/trading/api/kr-signals`(코드 있음) 또는 PG | PG라면 `research.kr_signal_runs`·`kr_signal_events`·`kr_signal_definitions` SELECT. hk 8600 마이그레이션이 이미 부여한다(그룹·로그인 역할이 있을 때만). 현재 행 1,280개로 작음 |
| 스크리너 프리셋·등급 | **새** `/screener` | AT HTTP `/trading/api/kr-screener/*`, 테이블은 현재 **행 0** [S15] | 먼저 `build`가 돌아야 함(Dagu 사본 미등록). PG라면 `research.kr_screener_runs/rows`, `kr_grade_runs/rows` SELECT. hk 8614·8615 마이그레이션이 이미 부여한다(역할 조건부) |
| 기술 등급 | **새** `/technicals` | AT HTTP `/trading/api/technical-rating` | pi에 테이블 없음 [S15]. 마이그레이션 적용 뒤. PG라면 `research.technical_rating` SELECT. hk 8628 마이그레이션이 부여한다(역할 조건부) |
| 시장 온도 | **새** `/` 머리말 | AT HTTP `/trading/api/kr-market-temperature` | 표 비어 있음 |
| 후보 점수·레벨 플랜 | 기존 `/`(후보 보드) | PG 직접 `review.candidate_scoring_runs`(hk 7788 grant) + AT HTTP `/trading/api/level-plans` | 없음 |
| 재무·컨센서스(FnGuide) | **새** `/symbol` 하단 카드 | **AT HTTP 권장**(요약 JSON 하나로 응답). PG 직접이면 `public.fnguide_values/snapshots/reports` SELECT가 새로 필요 | 읽기 grant 없음. 티켓 1 뒤 값 행이 작아져 직접 읽기도 가능. 요약 엔드포인트는 새 개발 |
| 밸류에이션·종목별 수급 | **새** `/symbol` 카드 | AT HTTP(`get_valuation` 계열은 MCP만) 또는 PG | PG라면 `public.market_valuation_snapshots`, `investor_flow_snapshots` SELECT 새로 필요 |
| 공매도·대차·신용 | **새** `/symbol` 카드 | PG | `public.kr_short_selling_daily`, `kr_securities_lending_daily`, `kr_credit_trades_daily` SELECT 새로 필요 |
| KRX 공매도 잔고 | 노출하지 않음(읽는 코드 없음) | — | — |

---

## 구현 티켓 제안 (구현하지 않음, 절감량 ÷ 노력 순)

등급/티어는 제안값이다(DB 쓰기·정리 마이그레이션은 T2, 설정·읽기만이면 T1).

1. **FnGuide 저장 축소** (A/T2): ① Finance 페이지가 직전 스냅샷과 해시가 같으면 쓰지 않는다 ② 코드가 읽는 섹션·항목만 쓴다(`inputs.py:126`, `non_price.py:19`, `query.py:199`의 목록) ③ `raw_embedded`를 쓰지 않는다(`raw_reason` 사용) ④ 기존 5일치 중복 정리 마이그레이션. 절감 약 4.2 GiB(−3,944 − 273), 하루 847 → 46 MiB. reader 변경 없음. 1b(후속): 값 단위 변경 저장(reader를 "키별 `observed_date <=` 최신 값"으로 바꿈) 하루 2.3 MiB.
2. **모멘텀 `raw_payload` 중단 + 단계 보존** (A/T2): 쓰기 중단, 기존 행 `raw_payload` 정리, US 8일 이상 지난 행은 최초 포착만 남기는 정리 잡(Dagu 사본 미등록). 절감 약 575 MiB + 하루 148 → 79 MiB, 30일 정상 상태 약 0.85 GiB. 보드 `/movers`와 retro reader는 컬럼 그대로.
3. **분봉 하이퍼테이블 압축·보존** (A/T2): 먼저 청크 1개 압축으로 압축률과 `ON CONFLICT DO NOTHING`·첫 수신 의미를 측정한 뒤 `research.us/kr_candles_1m`에 압축(7일 후) + 180일 보존 정책. 절감량은 측정 후 확정(하루 약 119 MiB 증가분에 직접 작용).
4. **후보 점수 변경 회차 최소 간격** (A/T2): 시장 시간 30분. 하루 48 → 약 7 MiB(추정). 이미 저장된 회차는 트리거로 못 줄임. 레벨 플랜 생성량도 같이 감소.
5. **KRX 공매도 잔고 정리** (A/T2): 최근 252 세션만 남기는 정리 마이그레이션(트리거 우회 포함), 운영자 결정. 절감 약 383 MiB.
6. **`kr_candles_1m_toss` 내보내기 후 삭제** (A/T2, 운영자 결정): 쓰기 중단된 연구 표. 절감 315 MiB.
7. **valuation·fundamentals `raw_payload` 축소** (A/T2): `market_valuation_snapshots` 두 키만, `invest_kr_fundamentals_snapshots` 생략. 절감 약 147 MiB.
8. **`news_reaction` 계열 폐기** (A/T2, 운영자 결정): 수집 중단(레지스트리 `RETIRE-candidate`) + 개정·이벤트·값 정리(트리거 우회). 절감 약 118 MiB.
9. **Toss 랭킹 14일 전체 + 시간당 보존** (A/T2, 트리거 우회 필요): 업종·투자자 행. 약 20 MiB/일(11.4 + 8.5) 증가를 14일 약 280 MiB로 고정(추정).
10. **보드 새 화면과 읽기 경로** (A/T2, Factortrail 쪽): 우선순위 `signals` → `screener`(빌드가 돌아야 함) → `technicals`(마이그레이션 필요) → FnGuide 요약 카드. 필요한 grant는 표 4. 새 PG grant는 하드룰 18 형식(조건부, 객체별)으로 추가형 마이그레이션.
11. **멈춘 수집 점검** (A/T1): `fnguide_snapshots` 12-03 이후, `investor_flow_snapshots` 12-07 이후 적재가 없다. 작업 상태(Dagu 실행 기록)를 확인한다. 저장소 영향 없음, 데이터 최신성 문제.
12. **Toss aside 측정 반영** (A/T1): Toss 스크리너·AI 신호의 측정 댓글이 오면 표 1의 5·7행 `unknown (aside 대기)` 칸을 채운다.

---

## 부록 A. pi DB 읽기 전용 조회 (모두 `SET default_transaction_read_only=on`, UTC 2026-12-10)

DB는 `ssh pi` → `at-pg` 컨테이너 `psql -p 25432 -d auto_trader`. `pg_stat_statements`는 설치되어 있지 않다(`count(*)=0`, S10), 그래서 실제 쿼리 빈도는 측정하지 못했고 reader 판정은 코드 grep을 근거로 했다.

| 코드 | 시각 | 내용 |
|---|---|---|
| S1 | 07:58:59 | 50 MiB 이상 테이블 `pg_total_relation_size`, 데이터베이스 크기 11 GB |
| S2 | 07:59:04 | `hypertable_size`, 20–120 MiB 테이블 |
| S3 | 07:59:16 | FnGuide 컬럼·스냅샷 일자·페이지별 건수·`raw_embedded` 크기 |
| S4 | 07:59:33 | FnGuide 표본 100종목 일별 값 수(약 14만/일) |
| S5 | 07:59:46 | 12-02 → 12-03 값 변화: Consensus 543/14,096, Finance 0/91,520, Invest 1,724/34,255 |
| S6 | 07:59:59 | 모멘텀 범위·소스별 건수·`raw_payload` 크기·일별 행수 |
| S7 | 08:00:49 | 공매도 잔고·valuation·`market_events` 소스별 |
| S8 | 08:01:26 | 개정·점수 회차·레벨 플랜·펀더멘털·수급·스크리너·공식 일별·뉴스 |
| S9 | 08:01:40 | 하이퍼테이블 보존 정책·범위·일별 행수 |
| S10 | 08:02:58 | `pg_stat_user_tables`, Toss 랭킹 스냅샷 건수 |
| S11 | 08:03:24 | FnGuide 코드가 읽는 항목 비중 16,159/139,943 |
| S12 | 08:06:27 | 모멘텀 인덱스 크기, 12-09 고유 (심볼,면,방향): US 137,501행 → 14,029, KR 11,700 → 449 |
| S13 | 08:06:46 | 점수 회차 종류(`schedule`/`change`)별 건수·바이트 |
| S14 | 08:07:09 | 작은 테이블 크기·`pg_database` 합계 |
| S15 | 08:08:33 | 신규 테이블(`kr_signal_*` 등) 행수, `technical_rating` 존재 여부, `alembic_version=20261209_hk8639_retro_indexes` |
| S16 | 08:09:04 | 비내부 트리거 목록(append-only 대상 확인) |
| S17 | 08:09:25 | FnGuide 페이지별 읽는 항목 행수(Consensus 1,215·Finance 8,964·Invest 5,980) |
| S18 | 08:09:41 | valuation `raw_payload` 키별 크기(KR 12개 키, `_missing_reasons` 133 B) |
| S19 | 08:10:17 | `us_candles_1d_revisions` 일별 건수, 연도별 행수 |

## 부록 B. 직접 측정한 익명 GET (UTC 2026-12-10 08:04–08:05, 이 맥에서 `curl`, 쿠키 없음, 1초 간격)

| 코드 | 대상 | 횟수 | 결과 |
|---|---|---|---|
| M1 | `GET wts-api.tossinvest.com/api/v2/system/trading-hours/integrated` | 5 | 200, 5,048 B, TTFB 35.3–43.7 ms, 총 35.5–43.9 ms, `Server: nginx`, 캐시 헤더 없음 |
| M2 | `GET wts-info-api.tossinvest.com/api/v4/stock-prices/main-session?productCodes=US19801212001&localizedCurrency=KRW` | 5 + 본문 확인 1 | 400 `{"error":{"statusCode":400,"code":"invalid-client-state","message":null}}`, 73 B, TTFB 37.7–51.6 ms, `x-cache: Error from cloudfront` |
| M3 | `GET www.quantus.kr/signal` | 3 | 200, 899,425 B, TTFB 0.152–0.348 s, 총 0.195–0.394 s, `cache-control: private, no-cache, no-store, max-age=0, must-revalidate`, `server: Vercel`, `x-powered-by: Next.js`, `x-vercel-cache: MISS`, `age: 0`. HTML에서 `/api/` 데이터 경로는 `/api/og`만 보임 |

합계: Toss 11회, Quantus 3회, 그 외 사이트 요청 없음. TradingView는 문서화된 호출이 POST뿐이라 직접 측정하지 않았다. 로그인 aside 측정은 이 머신에서 `ssh m1`이 풀리지 않아(ESC 후 C안) 설계 세션이 mbp에서 실행했고, 결과는 hk 8652 댓글 49162·49163에서 옮겼다(Toss 쪽 댓글은 문서 작성 시점에 없었음).

## 부록 C. 이 문서가 확인하지 못한 것

- Toss 스크리너·AI 신호 화면의 실제 데이터 호출(엔드포인트, 응답 시간, 캐시 헤더, 폴링·WebSocket). 표 1 5·7행에 `unknown (aside 대기)`로 남겼다. Quantus `screener/run` 응답 헤더(쿼터 때문에 열지 않음)와 TradingView WS 프레임 내용(소켓이 훅 주입 전에 생성됨)도 unknown이다.
- 참조 저장소에는 응답 시간·캐시 헤더 측정이 없다(`grep -i "cache-control|etag|max-age|latency"` 결과 문서 안내문뿐).
- 분봉 하이퍼테이블 압축률, `us_candles_1d_revisions`가 하루 1.5만 행씩 바뀌는 원인, `fnguide` 적재가 12-03에 멈춘 원인.
- Factortrail main의 정확한 커밋(`db15aa7` 워크트리 기준으로 표 4를 작성).
