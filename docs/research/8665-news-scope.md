# 8665 — 뉴스 데이터 범위: 무엇을 저장할 가치가 있는가

작성: 2026-12-11 (hk 8665). 종류: 조사 문서. 코드·마이그레이션·수집기·스케줄은 바꾸지 않는다.

## 0. 결론

1. **뉴스 본문은 어디에도 필요 없다.** `news_articles.article_content`는 51,791행 전부 NULL이고 `author`·`source_document_ids`·`user_id`·`is_analyzed`도 전부 비어 있다 [S10]. `article_content`를 읽는 곳은 보드 피드의 tvscreener 행 발췌(`auto_trader@57e0589da app/services/invest_view_model/feed_news_service.py:111`) 하나뿐이고 그 값도 전부 NULL이다(§1.5).
2. **저장 용량의 대부분은 읽는 곳이 없는 것이다.** `news_articles` 156 MB(힙 68 + 인덱스 88) [S2] 중 인덱스 `ix_news_articles_keywords`(43 MB, 조회 0회)와 `ix_news_articles_url`(14 MB, `uq_news_article_url`과 같은 열, 조회 0회)이 57 MB다 [S7]. 행 기준으로는 수집이 이미 끝난 피드(`http_naver_stock_aggregate`·`research_on_demand_*`·`rss_*`)가 36,014행(69.5%)이고 행 바이트의 79%다 [S3][S4].
3. **현재 살아 있는 뉴스 소비는 "판정 없는 연결"뿐이다.** `symbol_news_relevance`는 15,109행이 `pending`이고 마지막 판정은 2026-09-01이다 [S11]. 점수의 `news_direction` 요인은 `news_analysis_results`(0행, 쓰는 코드 없음)와 inner join이라 구조적으로 값이 나오지 않는다(§1.5 R2). 일일 계획·점수·회고가 쓰는 것은 기사의 제목이 아니라 **발행·최초 수신 시각과 연결 상태**다(R1·R4·R5·R6).
4. **기준 서비스 셋은 "종목에 묶인, 몇 주 깊이의, 라벨 없는 헤드라인 목록"이다.** Quantus는 언론 뉴스가 아예 없고 DART 공시 20건(약 9일)과 공시 AI 요약뿐이다. Toss 종목 뉴스는 무한 스크롤로 약 9일, TradingView 종목 뉴스는 30건 노출에 약 24일 깊이다. 세 곳 뉴스 목록 모두 감성·중요도가 없고 유사 기사를 합치지 않으며 폴링 없이 열 때 읽는다 `[A-8665]`. 방향은 Toss AI 신호(별도 상품, 신호당 근거 뉴스 평균 7.8건)에만 있다 [S15]. 그래서 AT의 방향 0건은 뉴스 목록 기준의 격차가 아니고, 30일 보존은 세 서비스의 목록 깊이(9~24일)를 덮는다.
5. **제안(§3·§4):** 기사는 "시각이 증명된 헤드라인 포인터"(제목·url·출처·발행/수신 시각·연결)만 남기고, 종목 범위는 보유·워치·점수 후보·최초 포착으로 한정하며, 보존은 30일(KR 시장 전체 `mainnews`만 90일, 판정이 있는 연결은 보호)로 한다. 세 단계(인덱스 2개 제거 → 수집 종료 피드 삭제 → 보존 정책)를 모두 하고 힙을 다시 쓰면 `news_articles`는 156 MB에서 오늘 데이터 기준 약 10–15 MB로 줄 것으로 추정한다(§3.4, 방법·가정 명시).

## 근거 표기

- 코드: `auto_trader@57e0589da <경로>:<줄>` (origin/main, 2026-12-11). 줄 번호는 이 커밋 기준이다.
- DB: pi 운영 DB 읽기 전용 SELECT. 실행 시각은 2026-12-10 19:16–19:36 UTC(= 12-11 04:16–04:36 KST). SQL 원문과 ID는 부록 A. `[S#]`가 그 ID다.
- 참조 repo: `finance-ref-analysis@619a3dd` (`~/work/finance-ref-analysis-ro`). `[R-…]` 태그는 부록 B.
- 읽음 횟수: `pg_stat_statements`는 `stats_reset = 2026-12-10 08:03:17 UTC`부터라 약 11.5시간 분량이다 [S16]. `pg_stat_user_tables`/`pg_stat_user_indexes`의 누적치(seq_scan·idx_scan)는 `pg_stat_database.stats_reset`이 NULL이라 **누적 구간이 unknown**이다 [S8].
- m1 aside 측정(2026-12-11 04:00–04:40 KST)은 hk 8665 댓글 49256에 올라왔고 §2에 반영했다 `[A-8665]`. 이 문서의 초판(PR #3054)은 그 측정 전이라 해당 칸이 `unknown (aside pending)`이었다. 측정하지 못한 칸은 `unknown`이라 쓴다.

---

## 1. AT 현황

### 1.1 표별 크기와 증가

| 표 | 행 | 총 크기(인덱스 포함) | 증가 속도 | 보존 | 근거 |
|---|---:|---:|---|---|---|
| `news_articles` | 51,791 | 156 MB (힙 68 + 인덱스 88) | 14일 평균 약 468행/일(§1.2, 316+119+17+16) | 없음(수동 CLI `scripts/prune_nonprice_history.py`만, hk 5751 허용 목록) | [S1][S2][S5] |
| `symbol_news_relevance` | 17,204 | 5.2 MB | unknown(미측정). 연결은 기사 수집 속도를 따른다 | 없음 | [S1][S11] |
| `news_article_related_symbols` | 14,864 | 12 MB | 2026-11-26 이후 1,698행(전부 `mainnews`) | 없음 | [S1][S12] |
| `news_analysis_results` | 0 | 48 kB | 쓰는 코드 없음 | — | [S1], §1.5 R2 |
| `news_ingestion_runs` | 7,129 | 2.7 MB | 2026-09-30 이후 0 | 없음 | [S1][S17] |
| `news_issue_lab_results` / `_runs` | 24 / 0 | 0.1 MB / 0.1 MB | 수동 실험 도구 | 없음 | [S1][S17] |
| `toss_ai_signals` | 916 | 2.8 MB | 약 0.28 MB/일 | 없음 | [S1][S15] |
| `toss_ai_signal_news` | 6,893 | 2.6 MB | 약 0.26 MB/일 | 없음 | [S1][S15] |
| `market_events` 뉴스류 | §1.4 | §1.4 | §1.4 | 없음 | [S14] |

`news_articles`의 힙은 68 MB인데 모든 행의 바이트 합(`pg_column_size`)은 29.1 MB다 [S20]. 차이 약 39 MB의 원인(갱신으로 인한 빈 공간인지 TOAST가 아닌 다른 것인지)은 **unknown**이다(`pgstattuple` 확장이 없다 [S20]). 삭제만으로는 이 공간이 운영체제에 돌아가지 않는다. 행을 지운 뒤 `VACUUM FULL`/`pg_repack`이 필요하다(§4 T3).

### 1.2 `news_articles` 피드별

피드 이름은 `feed_source`다. 크기는 행 바이트 합(`pg_column_size`)이고 인덱스·힙 여유를 뺀다 [S4]. 속도는 `scraped_at` 최근 14일 [S5]. 보존 창 열은 발행 시각(없으면 `article_published_at`) 기준 최근 7/30/90일 행 수 [S6].

| 피드 | 시장 | 행 | 행 바이트 | 수집 기간(`scraped_at`) | 최근 14일 | 7/30/90일 행 | 수집 주체 |
|---|---|---:|---:|---|---:|---|---|
| `http_naver_stock_aggregate` | kr | 31,223 | 21.05 MB (72.3%) | 2026-06-11 ~ 09-30 | 0 | 0/0/0 (`published_at` NULL 31,211행, `article_published_at` NULL 9,942행) | 수집기 없음(종료) |
| `naver_item_news` | kr | 9,692 | 2.79 MB | 2026-06-10 ~ 12-10 | 4,425 (316/일) | 2,369/4,983/7,110 | `kr_news_collector`(보유 ∪ 워치 ∪ 최초 포착, 상한 30종목) `auto_trader@57e0589da app/services/kr_news_collector.py:34,509`; Dagu `at-kr-news-timing`(평일 07–19시 5분 간격 + 20시) `config/collection_registry.yaml:824-846` |
| `finnhub_company_news` | us | 3,527 | 1.75 MB | 2026-06-11 ~ 12-10 | 221 (15.8/일) | 96/469/1,732 | **`get_news` 호출 때 저장**(읽는 길에 쓰기) `app/services/symbol_news_service.py:419` |
| `research_on_demand_finnhub` | us | 1,993 | 1.04 MB | 2026-05-06 ~ 06-01 | 0 | 0/0/0 | 쓰는 코드 없음(삭제 목록 `scripts/prune_nonprice_history.py`에만 남음) |
| `http_naver_mstock_mainnews` | kr(시장 전체) | 1,675 | 1.02 MB | 2026-11-26 ~ 12-10 | 1,670 (119/일) | 828/1,675/1,675 | `kr_news_collector` `app/services/kr_news_collector.py:30,34`(hk 6674) |
| `research_on_demand_naver` | kr | 2,735 | 0.87 MB | 2026-05-06 ~ 06-01 | 0 | 0/0/0 | 쓰는 코드 없음 |
| `finnhub_general_news` | crypto | 883 | 0.56 MB | 2026-06-11 ~ 12-10 | 234 (16.7/일) | 93/566/808 | `get_news`(crypto) 저장 |
| `rss_cointelegraph` / `rss_coindesk` | crypto | 30 / 33 | 0.03 / 0.02 MB | ~ 2026-07-22 | 0 | 0/0/0 | 쓰는 코드 없음 |

열별 사실 [S10][S9]:
- `article_content`·`author`·`source_document_ids`·`user_id`: 51,791행 모두 NULL. `is_analyzed=true` 0행.
- `keywords`: 36,014행에만 있고 전부 수집 종료 피드(`http_naver_stock_aggregate` 31,223 + `research_on_demand_*` 4,728 + `rss_*` 63). 현재 수집되는 4개 피드는 0행.
- `summary`: `naver_item_news`는 0행(모두 NULL), `mainnews` 평균 120자, `finnhub_company_news` 214자, `finnhub_general_news` 677자 [S3][S10b].
- `provider_article_id`: 6,706행.

### 1.3 연결 표 둘

`symbol_news_relevance`(종목 × 기사 판정 연결; `status` pending/confirmed/excluded) [S11]:

| 시장 | pending | confirmed | excluded | 판정자 |
|---|---:|---:|---:|---|
| kr | 11,019 | 766 | 421 | 마지막 판정 2026-09-01 |
| us | 2,935 | 520 | 303 | 마지막 판정 2026-08-31 |
| crypto | 1,155 | 50 | 35 | 마지막 판정 2026-09-01 |

판정자는 `hermes-news-relevance` 2,094건(2026-06-10 ~ 09-01, 세 시장 합계)과 `operator-smoke` 1건이다 [S11]. 레포 안에는 판정기가 없다(MCP·분석 계약: 외부 Job).

- 피드별 연결: `naver_item_news` 10,546행 / 176종목, `finnhub_company_news` 3,758 / 281, `mainnews` 1,660 / 215, `finnhub_general_news` 1,240 / 21 [S11].
- 최근 30일 `naver_item_news` 연결 5,833행은 62종목이고 **전부 pending**이다 [S18]. 판정기는 2026-09-01에 멈췄다. 새로 들어오는 연결은 판정되지 않는다.
- 크기: 열 바이트 합 3.03 MB 중 `hints` 0.43 MB, `reason` 0.47 MB [S11].

`news_article_related_symbols`(기사에 이름이 직접 나온 종목; 사전 매칭) [S12]:
- 14,864행 = `kr_symbol_universe_name` 9,405(7,707 + 1,698) + `candidate_metadata` 5,459. 피드별로는 `http_naver_stock_aggregate` 13,166행(8,754기사)과 `mainnews` 1,698행(957기사)뿐이다. `naver_item_news`·`finnhub_*`는 이 표에 행이 없다(연결은 `symbol_news_relevance`만 쓴다).
- 기사 대비 연결 비율: `mainnews` 1,675기사 중 관련 종목 있음 957, 판정 연결 있음 1,036 [S13].

### 1.4 `market_events`와 Toss AI의 뉴스류

`market_events` 뉴스류(공시·실적 일정은 `8652-data-needs-inventory.md`가 다루므로 뉴스로 보이는 범주만) [S14]:

| source / category | 행 | 행 바이트 | 14일 속도 | 비고 |
|---|---:|---:|---:|---|
| `benzinga` / `wiim` | 24 | 38 kB | 1.7/일 | 읽는 곳: `us_mover_causes`·`retro_symbol_events`(MCP·분석 계약) |
| `benzinga_pro` / `breaking_news` | 0 | — | — | 수집 없음 |
| `benzinga` / `news_reaction` | 0 | — | — | hk 8657로 정리 완료 |
| `upbit_notice`·`bithumb_notice` / `crypto_exchange_notice` | 233 + 62 | 210 kB | 21/일 | 거래소 공지 |
| `benzinga` / `analyst_insight`·`analyst_rating` | 356 + 62 | 0.6 MB | 30/일 | 방향 입력 `event_direction`이 읽음 |
| `dart`·`naver_disclosure` / `disclosure` | 222,258 + 59,634 | 111 + 27 MB | 615 + 4,260/일 | **뉴스 범위 밖**(공시). 이 문서는 건드리지 않는다 |

Toss AI [S15]:
- `toss_ai_signals` 916행(2026-11-30~12-10, 105종목). 모든 행에 `signal_direction`이 있다(+1/−1). 행 바이트 합 2.17 MB 중 `issue_payload` 0.71 MB + `related_payload` 1.13 MB = 1.84 MB(85%)는 **읽는 코드가 없다**(쓰기만: `auto_trader@57e0589da app/services/toss_ai_signals/parsing.py:242-243`; 읽기는 `app/services/toss_ai_signals/reader.py:75`와 `app/services/candidate_scoring/event_direction.py:74`가 `signal_direction` 등 다른 열만 선택).
- `toss_ai_signal_news` 6,893행 = 서로 다른 `news_id` 1,950개. 같은 기사가 평균 3.5개 신호에 반복된다.

### 1.5 읽는 코드

`auto_trader@57e0589da`. 읽음 횟수는 `pg_stat_statements` 11.5시간 분량 [S16](호출 수는 해당 칸에 `n=`로 적었다). MCP 도구 호출 통계(`collection_usage` Redis 표지)는 이 조사에서 읽지 않았다 → 사용 빈도는 **unknown**.

| ID | 소비자 | 읽는 표·필드 | 창·한도 | 실제 값이 나오나 |
|---|---|---|---|---|
| R1 | 점수 `pending_news` — `app/services/candidate_scoring/non_price.py:62` (`_PENDING_NEWS`) | `symbol_news_relevance`(status, first_seen_at, updated_at, judged_at) + `news_articles`(first_received_at, published_at). **제목·url·본문 안 읽음** | 컷오프 전 7일(`news_params` `floor`) | 있음. 종목별 pending 건수 → 준비도 설명용(`config/candidate_scoring_v1.toml:3-4`) |
| R2 | 점수 `news_direction` — `non_price.py:45` (`_NEWS`) | `news_articles` ⨝ `symbol_news_relevance` ⨝ **`news_analysis_results`**(sentiment) | 7일 | **없음**. `news_analysis_results` 0행이고 `NewsAnalysisResult`를 쓰는 코드가 앱에 없다(읽는 코드만: `app/services/llm_news_service.py:285`, `app/services/invest_view_model/feed_news_service.py:494`). 질의 3종 11회 호출(5+4+2) 모두 0행 [S16]. 가중치 요인은 `config/candidate_scoring_v1.toml:48`에 남아 있다 |
| R3 | 점수 변경 감지 — `app/services/candidate_scoring/changes.py:91` | `symbol_news_relevance.updated_at`만 | 최근 수신 창 | 있음 |
| R4 | 후보 가격·이벤트 팔 비교 — `app/services/candidate_scoring/arm_comparison.py:108` | link(first_seen_at, status, judged_at) + article(id, feed_source, published_at, published_precision, first_received_at, revised_at). 제목 안 읽음 | 결정 시각 전후 창 | 있음(연구용) |
| R5 | 일일 계획 입력 번들 — `app/services/daily_plan/bundle_reader.py:310`, `bundle_builder.py:875` | R4와 같은 시각·상태 필드. 방향은 저장되지 않아 `direction_unclassified`로 읽힌다(`bundle_builder.py:12`) | `first_seen_at` 최근 며칠(`facts.stale_before`) | 있음. 방향 없음 |
| R6 | 회고 후보일 — `scripts/retro_candidates_day.py:105` | 시각 필드 + status | 그날 | 있음 |
| R7 | MCP `get_news` — `app/mcp_server/tooling/fundamentals/_news.py:208` → `app/services/symbol_news_service.py:503` | **제공자를 매번 새로 읽고**(Naver/Finnhub) 같은 기사를 저장(`symbol_news_service.py:419`), 저장본 읽기는 `app/services/symbol_news_store.py:737`: title, url, source, summary, 발행·수신 시각, provider_article_id, 관련도 블록 | `limit` 기본 10, 최대 50(`_news.py:211,226`). 신선도 180분(`symbol_news_service.py:97`) | 있음. n=25 [S16] |
| R8 | MCP `get_market_news`·`get_market_issues`·`get_holdings_news`·뉴스 레이더·장전 대시보드 — `app/services/llm_news_service.py:219`(`get_news_articles`) | id, title, url, source, feed_source, market, published_at, keywords, stock_symbol/name, summary(잘림) `app/mcp_server/tooling/news_handlers.py:29`; 이슈 군집은 title+summary+keywords, 최대 500행 `app/services/news_issue_clustering_service.py:91-102,447` | `hours` 기본 24시간(`news_handlers.py:85`) | 있음(브리핑용, "NOT investment-decision evidence" 문구 `news_handlers.py:208`). 호출 수 unknown |
| R9 | 보드 뉴스 피드 — `app/services/invest_view_model/feed_news_service.py:455` | article 전 필드 + 관련 종목 + 별칭 매칭(title/summary) + 분석 요약 join(`:494`, 항상 빈 값) | 발행 내림차순, 페이지 | 있음. 호출 수 unknown |
| R10 | KR 마감 요약 — `app/services/kr_market_close_summary/sources.py:538-554` | 관련 종목 연결 + 관련도 ≠ excluded, 그날 KR 기사 title/url/source/발행 시각 | 하루, 상한 50 | 있음 |
| R11 | 급등 원인 귀속 — `app/services/spike_attribution/materials.py:261` | `news_article_related_symbols` ⨝ article(title, url, source, feed_source, 정밀도, 시각) ⨝ relevance. 피드별 시계 등록 `materials.py:102-117`(`http_naver_stock_aggregate`·`mainnews` = KR 초 정밀) | 사건일 ±1일 | 있음. 행이 있는 피드는 `mainnews`(+종료된 aggregate) 둘뿐 [S12] |
| R12 | 행동 리포트 수집기·분석 단계 — `app/services/action_report/snapshot_backed/collectors/news.py:67`, `app/analysis/stages/news_stage.py:75` | `fetch_symbol_news` 호출(R7의 길). `app/analysis/stages/news_stage.py:69` 주석: 넓은 `news_articles` DB는 더 이상 읽지 않는다 | 24시간, 20건 | R7과 같음 |
| R13 | 커버리지 화면 — `app/services/invest_coverage_service.py:598` | `news_ingestion_runs` 시장별 최신 1행 + `news_articles.article_published_at` 최댓값 | 최신 | 있음 |
| R14 | 방향 입력 — `app/services/candidate_scoring/event_direction.py:74` | `toss_ai_signals`(symbol, base_date, signal_direction, observed_at, first_received_at, ingested_at). **뉴스는 안 읽음** | 컷오프 | 있음 |
| R15 | MCP `get_toss_ai_signals` — `app/services/toss_ai_signals/reader.py:75` | 신호 + 중첩 뉴스(id, source, agency, title, time), 키워드·`reasoning_description` | 최근 수신순 | 있음 |

읽음 횟수의 대부분은 소비자가 아니라 **쓰는 쪽의 중복 확인**이다. 같은 11.5시간에 `news_articles`를 url로 찾는 조회가 10종 질의, 호출 합계 5,916회·실행시간 합계 약 743초이고 소비자 질의는 질의 종류마다 2–25회다 [S16]. `news_articles`는 `seq_scan` 351,209회, 읽은 튜플 11,813,397,283개(약 118억)다 [S8](구간 unknown). 이 문제의 수정은 hk 8664 소관이라 여기서 다루지 않는다(문서 작성 중 `auto_trader@3f3fc5aed`로 병합).

**종합.** 기사 행의 쓰임은 셋이다. (a) **시각 증거** — 이 기사가 언제 발행되고 우리가 언제 처음 받았는지(R1·R4·R5·R6). (b) **종목 연결** — 어느 종목에 pending/confirmed/excluded로 묶였는지(R1·R5·R7·R10). (c) **표시용 헤드라인** — 제목·url·출처(R7–R11). 본문과 키워드는 쓰이지 않는다. 방향·중요도는 어떤 표에도 없다(R2·R5).

---

## 2. 벤치마크: 기준 서비스가 보여주는 뉴스

화면 값은 m1 aside 측정(2026-12-11 04:00–04:40 KST, 읽기 전용, 기준 종목 A005930 삼성전자, hk 8665 댓글 49256)이다 `[A-8665]`. 한 시점·한 종목의 관측이라 일반화하지 않는다. Toss AI 신호 근거 뉴스는 AT가 저장한 값이다 [S15]. 참조 repo의 2026-11-20 캡처는 보조로만 쓴다.

### 2.1 화면에서 측정한 뉴스

| 항목 | Quantus (`quantus.kr`) | Toss 종목 뉴스 (`/stocks/A005930/news`) | Toss 피드 뉴스 (`/feed/news`) | TradingView 종목 뉴스 | TradingView `/news/` |
|---|---|---|---|---|---|
| 위치 | **언론 뉴스 피드 없음.** 종목 `공시` 탭과 시장 "오늘의 공시" 스캐너만. `/news` 계열 URL은 404 | 종목 페이지 "뉴스·공시" → 뉴스/공시 | 홈 `피드` → 뉴스 탭(보유주식·관심주식·주요·최신·급상승) | 종목 페이지 "뉴스" 탭 | 마켓 홈 뉴스(마켓/기업 활동/상위 제공업체) |
| 초기 개수·페이징 | 종목 공시 20건 고정(페이징 없음). 스캐너 300건 1일치 단일 렌더 | 첫 화면 9행, API 1페이지 20건. **무한 스크롤**(스크롤마다 20건). 정렬 최신순/관련도순 | 10건/페이지, 숫자 페이저. 주요 50건·최신 20·급상승 20 | 30건 노출 + "뉴스 플로우 더보기"(전체를 한 번에 받아 가상 스크롤) | 14/15/9건 + "계속 읽기" → **정확히 30행**, 페이징 없음 |
| 시간 범위 | 종목 2026-12-01~12-09(약 9일, "전체 이력 아님"). 스캐너 12-10 하루 | 최신 21분 전 → 약 9일(12월 2일)까지 계속 로드, 끝 표시 없음. 관련도순은 약 800건(12/04까지) | 주요 50분~12시간, 최신 18분~3시간, 급상승 2~20시간 | 행마다 상대시간. 플로우 바닥 11/16까지 약 24일 | **타임스탬프 없음**(기사 나이 판별 불가) |
| 출처 | DART 전자공시 원문 링크(언론사 없음) | 머니투데이·파이낸셜뉴스·이데일리·뉴스1·뉴스핌·조선비즈·연합뉴스 등 11곳(언론사명 + 상대시간) | 위 계열 + 아시아경제·연합인포맥스·벤징가 등 | Reuters·Hankyung·TradingView·CoinNess(상세에 Refinitiv) | TradingView(자체 목표가 기사 다수)·Reuters·CoinNess |
| 종목 연결 | 페이지가 종목 스코프(API `stock_code`). 스캐너는 종목명 컬럼 | 페이지가 종목 스코프 + API `stockCodes`(최대 20여 개)·`stockInfo`로 태그 | 기사마다 종목 태그 1~2개 + 실시간 등락률. **주요뉴스 탭은 태그 없음** | 행마다 관련 종목 아이콘, 패널에 티커+등락률 | 목록에는 없음(상세에서 티커) |
| 라벨(감성·중요도·AI) | 감성·중요도 없음. **공시 AI 요약**(무료 하루 5건·계정 15건, "일부 내용이 빠질 수 있다" 캡션), 카테고리 칩(지분·계약·기타) | 목록에 감성·중요도·AI 요약 없음(`newsType` NORMAL/BREAKING_STOCK, 메타 라벨 빈 배열). AI 요약은 홈 순위표 컬럼에만 | 없음 | 없음(간혹 토픽 태그 "인수합병") | 없음 |
| 갱신 | SSR, 폴링 없음(시세 20초만). 목록 API는 `cache-control: public` | **폴링 없음**(45초 유휴 동안 호출 3건 그대로). 20건 = 105 KB decoded / 29 KB transfer | 탭 전환 시 1회, 폴링 없음 | SSR, XHR 없음 | SSR, 폴링 없음 |
| 중복 병합 | 없음(rcept_no 단위) | 목록에서 병합 안 함. API `relatedNews`(17~20건)로 유사기사 묶음을 따로 제공하나 목록에 미적용 | 관측 안 됨 | 안 함(같은 시황을 Reuters·Hankyung 각각) | 안 함(보일러플레이트 15건 연속) |

### 2.2 Toss AI 신호가 붙이는 근거 뉴스 (AT 저장분)

화면의 뉴스 탭과 다른 상품이다(신호 하나에 방향 +1/−1을 붙이고 근거 뉴스를 단다). 값은 AT가 15분마다(`7,22,37,52분`) 캡처해 저장한 것이다 [S15].

| 항목 | 값 |
|---|---|
| 건수 | 신호당 평균 7.8, 중앙 6, 최대 27 (879 신호) |
| 시간 | 뉴스 발행 → 신호 관측 간격 P10 0.7시간 · 중앙 4.1시간 · P90 9.9시간 |
| 방향·중요도 | **있음**: 신호 방향 +1/−1(916행 모두), 카테고리·투자유형. 뉴스 자체에는 라벨 없음 |
| 출처 | Tipranks, Benzinga, Reuters, 뉴스핌, MT Newswires, 뉴스1, 연합뉴스, 이투데이 등(6,893건 기준 상위) |
| 본문 | 없음(제목·출처·시각) + 신호의 짧은 `reasoning_description` |

보조(참조 repo 2026-11-20 캡처): TradingView 종목 뉴스 텍스트 추출은 헤드라인 16건(Hankyung 13·Reuters 3)이었고 aside는 30건 노출이었다. 두 값이 다른 이유(캡처 범위 또는 시점)는 unknown이다. 이 문서는 aside 값을 쓴다 `[R-TV]`. Naver 증권은 뉴스·공시 탭이 카테고리별 실시간이고 감성 점수가 없다 `[R-COV]`.

### 2.3 "의미 있는 뉴스"의 기준(위에서 뽑은 것)

| ID | 기준 | 벤치마크 근거 | AT 현재 |
|---|---|---|---|
| M1 | **종목에 묶여 있다** — 보유·워치·점수 후보·최초 포착 종목의 기사만 | 세 서비스의 종목 화면은 모두 종목 스코프. 시장 전체 목록은 Toss 피드(태그 있음, 주요뉴스는 없음)와 TV `/news/`(종목 연결 없음)뿐 | `naver_item_news`는 충족(30일간 62종목 [S18]). `finnhub_company_news`는 `get_news` 호출 종목만. `mainnews`는 시장 전체(종목 연결 57%) [S13] |
| M2 | **창이 몇 주 안이다** — 종목 목록의 깊이가 일(日) 단위다 | Quantus 약 9일(공시 20건), Toss 약 9일+(무한 스크롤, 관련도순 800건), TV 약 24일(30건 노출) | AT 소비자의 최장 창은 7일(R1)·며칠(R5)·24시간(R8). 보존은 무제한. **30일 보존은 세 서비스의 종목 목록 깊이(9~24일)를 덮는다** |
| M3 | **뉴스 목록에는 방향·중요도가 없다** — 방향은 별도 신호 상품에만 | 세 서비스 뉴스 목록 모두 감성·중요도 없음. 방향은 Toss AI 신호(+1/−1)에만, Quantus는 공시 AI 요약 | **0건**(판정기 2026-09-01 중단, R2). 뉴스 목록 기준으로는 격차가 아니다. 방향 입력은 `toss_ai_signals`(R14)가 이미 맡는다 |
| M4 | **시각이 보인다** — 상대시간 또는 일자 | Toss·TV 종목 목록은 상대시간(오래되면 절대). Quantus는 공시 일자. TV `/news/`는 시각 없음 | R1·R4–R6이 소비하는 유일한 기사 속성. `first_received_at`이 있는 행: `mainnews` 1,675/1,675, `naver_item_news` 4,713/9,692, `finnhub_company_news` 221/3,527, `finnhub_general_news` 250/883 [S6b]. 없는 행은 R1·R2·R4의 `first_received_at < 컷오프` 조건에서 빠진다 |
| M5 | **본문이 없다** — 헤드라인·출처·url | Toss·TV 목록은 헤드라인과 출처. Quantus는 원문 링크 + 자동 요약(횟수 제한) | 본문 NULL 100% [S10] |
| M6 | **유사 기사를 저장 단계에서 합치지 않는다** — 중복 제거는 url 단위 | 세 곳 모두 목록에서 병합 안 함(Toss만 API에 `relatedNews` 묶음 제공) | url 단위 dedupe(`uq_news_article_url`). 이벤트 키 병합(`news_event_key`)은 읽는 쪽 계산 |
| M7 | **요청 시 읽는다** — 폴링 없음 | 다섯 화면 모두 폴링 없이 화면을 열 때 로드 | `get_news`는 요청 시 제공자를 읽는다(R7). 5분마다 도는 상시 수집(`at-kr-news-timing`)의 정당화는 **발행·최초 수신 시각 증거(M4)** 뿐이다 |

---

## 3. keep / trim / drop

### 3.1 피드별 (`news_articles`)

"이후 행"은 §3.4의 보존 규칙(30일, `mainnews` 90일, `confirmed`/`excluded` 연결이 있는 기사는 보호)을 **오늘 데이터에 적용한 값**이다 [S19]. 정상 상태(오늘의 14일 수집 속도 유지)는 §3.4.

| 피드 | 결정 | 남길 필드 | 종목 범위 | 창·보존 | 행 바이트 (현재 → 이후) | 이유 |
|---|---|---|---|---|---|---|
| `http_naver_stock_aggregate` | **drop** | — | — | 즉시 | 21.05 MB → 0 | 수집 종료(2026-09-30). 정밀 발행 시각 `published_at` NULL 31,211행 [S6b]. 읽는 곳은 급등 원인 귀속(R11)과 보드(R9)뿐이고 해당 기간은 6–9월 사건뿐이다. hk 5751 계약이 급등 귀속의 KR 정확 시각 근거(`KR_EXACT`)이자 backfill 대상으로 보고 보류한 피드이므로 **운영자 결정** 필요(`docs/runbooks/nonprice-history-prune.md`) |
| `research_on_demand_naver`, `research_on_demand_finnhub` | **drop** | — | — | 즉시 | 1.91 MB → 0 | 쓰는 코드 없음, 최근 발행 24시간 창에 걸릴 수 없음(발행 2019~2026-06), 관련도 연결 7행뿐 [S3][S13] |
| `rss_coindesk`, `rss_cointelegraph` | **drop** | — | — | 즉시 | 0.05 MB → 0 | 수집 종료 2026-07-22, 63행 |
| `naver_item_news` | **keep + trim** | title, url, source, published_at/_raw/_offset/_precision, first_received_at, revised_at, provider_article_id, feed_source, market (+ 연결). **summary·keywords·author·content 저장 안 함** | 보유 ∪ 워치 ∪ 최초 포착(수집기 현행 규칙 유지, 상한 30) | 발행 후 30일. `confirmed`/`excluded` 연결이 있는 기사는 보호(1,187행) | 2.79 MB → 1.84 MB | 시각 증거(M4)와 연결(R1·R5)이 쓰임의 전부. `summary`는 이미 NULL |
| `http_naver_mstock_mainnews` | **keep** | 위 + summary(평균 120자) | 시장 전체(종목 연결은 `news_article_related_symbols`) | **90일** | 1.02 MB → 1.02 MB | 현역 유일의 KR 초 정밀 시장 뉴스(R10·R11). 30일이 아니라 90일인 이유는 사건 귀속 연구가 과거 사건을 다시 볼 수 있어서다 — **이 숫자의 근거가 가장 약하다**(읽는 코드의 창은 ±1일). 30일로 줄이면 `mainnews`의 정상 상태 몫이 3분의 1 |
| `finnhub_company_news` | **keep + trim** | title, url, source, summary(≤300자), 시각, provider_article_id | `get_news`를 부른 종목(결과를 저장하는 지금 방식 유지) | 30일, 판정 연결 보호(823행) | 1.75 MB → 0.62 MB | `get_news`는 호출마다 제공자를 다시 읽는다(R7). 저장본은 180분 신선도 폴백과 연결 용도 |
| `finnhub_general_news` | **keep + trim** | 위와 같음 | crypto 시장 전체 | 30일, 판정 연결 보호(85행) | 0.56 MB → 0.40 MB | R8의 crypto 브리핑 |

### 3.2 표·열별

| 대상 | 결정 | 이유 | 크기 효과 |
|---|---|---|---|
| `news_articles.keywords` + GIN `ix_news_articles_keywords` | **drop 인덱스, 열은 새 행에 쓰지 않음** | 값이 있는 행은 전부 종료 피드. 조회(`keyword` 필터, `llm_news_service.py:256`)는 현역 피드에 맞는 값이 없어 결과가 항상 비어 있고 인덱스 조회 0회 [S7][S9] | −43 MB (인덱스) |
| `ix_news_articles_url` | **drop** | `uq_news_article_url`과 같은 열의 btree. 둘 다 조회 0회이지만 유일성은 `uq_`가 맡는다 [S7]. hk 8664(`auto_trader@3f3fc5aed`, 이 문서를 쓰는 중 main에 병합됨)는 `ix_news_articles_url_c`(`url COLLATE "C"`, `alembic/versions/20261211_hk8664_news_url_c_index.py`)를 **추가**했다. 이 인덱스와 `uq_news_article_url`은 남기고 기본 정렬의 `ix_news_articles_url`만 지운다. 새 인덱스의 크기는 측정 전(측정 시점 DB에 적용되었는지 unknown)이다 | −14 MB (새 인덱스 크기만큼 일부 상쇄될 수 있음) |
| 그 밖의 `news_articles` 인덱스 | keep | `uq_news_article_url`(7,943회)·`pk`(4,150,489회)는 사용됨 [S7]. `stock_symbol`·`user_id`·`feed_source`·`market` 인덱스는 합계 3.5 MB라 효과가 작아 이번 범위 밖 | — |
| `article_content`, `author`, `source_document_ids`, `user_id`, `is_analyzed` 열 | trim(새 행에 안 씀). 열 삭제는 마지막 | 전부 NULL/false [S10] | 0 (NULL은 용량이 없다) |
| `symbol_news_relevance` | **keep + trim** | 기사와 같은 보존 창 + 판정된 연결 보호. `hints`(0.43 MB)·`reason`(0.47 MB)는 판정기가 쓴 것이라 보존 대상 | 5.2 MB → 약 1.5–2 MB (행 비례 추정) |
| `news_article_related_symbols` | **drop 대부분** | 13,166행(89%)이 종료 피드. 남는 것은 `mainnews` 1,698행 | 12 MB → 약 1.5 MB (행 비례 추정) |
| `news_analysis_results` | keep(0행, 48 kB) | 쓰는 코드가 없는 빈 표. 지우면 R2·R9가 깨지고 이득이 없다. 대신 `news_direction` 요인의 운명을 결정해야 한다(§4 T8) | 0 |
| `news_ingestion_runs` | **trim** | 마지막 실행 2026-09-30. 읽는 곳은 시장별 최신 1행(R13)뿐. 시장별 최신 1행만 남기고 30일 보존 | 2.7 MB → <0.1 MB |
| `news_issue_lab_*` | keep | 24행, 수동 실험 | — |
| `toss_ai_signals.issue_payload`·`related_payload` | **trim**(새 행에 NULL) | 읽는 코드 없음. 행 바이트 합의 85% [S15] | 약 −0.18 MB/일 (연 약 −67 MB 추정, §3.4) |
| `toss_ai_signal_news` | **trim(후순위)** | 같은 `news_id`가 평균 3.5개 신호에 반복: 6,893행 / 1,950개 [S15]. `news_id` 기준 한 번 저장하고 신호 연결은 id만 | 약 −1.8 MB/현재 규모 (관계 크기 × 중복률 71.7%, 추정) |
| `market_events` `wiim`·`crypto_exchange_notice`·`analyst_*` | keep | 합계 1 MB 안쪽 [S14]. 쓰는 곳 있음 | — |

### 3.3 "저장하지 않는다"로 갈 수 있는가

`get_news`·행동 리포트는 이미 제공자를 직접 읽는다(R7·R12). 그래도 기사 행을 지울 수 없는 이유는 두 가지다: (1) 점수·계획·회고가 **이 기사가 언제 처음 보였는지**를 나중에 재현해야 한다(R1·R4–R6). (2) 판정 연결이 기사 id를 가리킨다. 이 둘이 필요로 하는 것은 제목·url·시각 정도라서, 본문·키워드·요약·긴 보존이 정리 대상이다.

### 3.4 크기 추정 (방법과 가정)

현재(2026-12-10): `news_articles` 156 MB = 힙 68 + 인덱스 88 [S2].

**오늘 데이터에 보존 규칙 적용 후** [S19]:
- 남는 기사 행 = 6,170 (`naver_item_news`) + 1,243 (`finnhub_company_news`) + 624 (`finnhub_general_news`) + 1,675 (`mainnews`) = **9,712행**(현재의 18.8%), 행 바이트 3.88 MB(현재 29.13 MB의 13.3%).
- 힙은 행 바이트 29.1 MB가 68 MB로 부풀어 있다 [S20]. 다시 쓰면 **하한** = 행 바이트 × 1.15(튜플·페이지 여유 가정) ≈ 4.5 MB, **상한** = 행 바이트 × 2.33(현재 힙/행 바이트 비율이 그대로라는 가정) ≈ 9.0 MB.
- 인덱스: 키워드 GIN·중복 url 제거 후 남는 31 MB(88 − 43 − 14)를 행 비율로 줄이면 약 5.8 MB.
- 합계 **약 10–15 MB**(힙 4.5–9.0 + 인덱스 5.8). 이 추정은 새 행이 들어오지 않는다고 가정한다.

**정상 상태**(14일 수집 속도 유지: `naver_item_news` 316/일, `mainnews` 119/일, `finnhub_company_news` 15.8/일, `finnhub_general_news` 16.7/일 [S5]): 30일 창 × 3피드 + 90일 × `mainnews` + 판정 보호 2,095행으로 약 23,300행, 행 바이트 약 10.6 MB(=316×30×288 + 119×90×608 + 15.8×30×498 + 16.7×30×637 + 보호분 ≈ 2.73 + 6.51 + 0.24 + 0.32 + 0.8). 같은 방식으로 힙 12.2–24.7 MB(행 바이트 × 1.15 ~ × 2.33), 인덱스 약 14 MB(31 MB × 23,300/51,791) → **약 26–39 MB**. `mainnews`를 30일로 줄이면 행 바이트가 약 4.7 MB로 내려간다.

Toss AI: 두 표 합계 5.4 MB가 10일 동안 쌓였다(2026-12-01~12-10) [S1][S15] → 약 0.54 MB/일 ≈ 연 약 190 MB(**현재 뉴스류에서 가장 빨리 느는 것**). 페이로드 두 열을 저장하지 않으면 행 바이트 기준 약 0.18 MB/일이 빠진다(1.84 MB ÷ 10일).

**관련 연결 표**(행 비례): `news_article_related_symbols` 12 MB → `mainnews` 1,698행 비중(11.4%)으로 약 1.4 MB, `symbol_news_relevance` 5.2 MB → 남는 기사에 걸린 연결 비중으로 약 1.5–2 MB. 연결 행 수는 이번에 측정하지 않았다 → 추정.

총계(오늘 데이터, 세 표): 현재 173 MB(156 + 12 + 5.2) → 약 13–18 MB(10–15 + 1.4 + 1.5–2). 이 숫자는 §4의 T1–T4가 모두 끝나고 힙을 다시 쓴 뒤의 값이다.

---

## 4. 티켓 (한 PR에 하나, 가치/노력 순)

등급·티어는 제안이다. 설계 세션이 확정한다. 기본 가정: 모든 삭제는 `scripts/prune_nonprice_history.py`의 허용 목록 방식(미리보기 기본, `--commit`만 쓰기)을 따르고 스케줄을 등록하지 않는다(하드룰 6). 의존성: T1은 병합된 hk 8664의 인덱스(`ix_news_articles_url_c`)를 남긴다.

| # | 제목 | 내용 | 효과 | 등급/티어 |
|---|---|---|---|---|
| T1 | 미사용 인덱스 2개 제거 | `ix_news_articles_keywords`(GIN)·`ix_news_articles_url` 삭제 마이그레이션. 삭제 직전에 `pg_stat_user_indexes`를 다시 읽어 `ix_news_articles_url`의 조회가 여전히 0회인지, 병합된 hk 8664의 `ix_news_articles_url_c`가 쓰이는지 확인. `ix_news_articles_url_c`·`uq_news_article_url`은 건드리지 않는다. 되돌림 = `CREATE INDEX`(사본 SQL을 PR 본문에 남김) | −57 MB, 데이터 삭제 없음, 위험 최소 | B / T2 (마이그레이션은 `deploy_approval` 대상 `docs/agent-contracts/developer-reference-contracts.md`) |
| T2 | 수집 종료 피드 삭제 | `scripts/prune_nonprice_history.py`에서 `http_naver_stock_aggregate`·`research_on_demand_*`·`rss_*`를 삭제 목록으로 옮기고, 의존 행(`symbol_news_relevance`·`news_article_related_symbols`·`news_analysis_results`)을 같은 배치에서 지운다. **`http_naver_stock_aggregate`는 hk 5751이 운영자 결정으로 남긴 보류 피드** → 운영자 결정 hk를 PR 본문에 인용해야 한다 | 기사 36,014행(69.5%, 행 바이트 23.0 MB), 연결 약 13.2k행 | B / T2 (운영 DB 삭제 도구 변경) |
| T3 | 공간 회수 | T1·T2 뒤 `news_articles`·`news_article_related_symbols`·`symbol_news_relevance`를 `pg_repack`(없으면 `VACUUM FULL`)로 다시 쓰는 운영자 절차 문서와 사전 확인(락 시간 예측). 코드 변경 없음 | 힙 68 MB → 약 4.5–9 MB(§3.4 추정; 삭제만으로는 줄지 않는다) | C / T1 (런북) |
| T4 | 보존 정책 | 기사 30일(`mainnews` 90일), `confirmed`/`excluded` 연결이 있는 기사 보호, `news_ingestion_runs` 시장별 최신 1행 + 30일. 위 CLI의 새 모드로 구현하고 미등록 Dagu 사본만 둔다. 결정이 필요한 숫자: `mainnews` 90일 vs 30일 | 정상 상태 용량을 26–39 MB로 묶음(§3.4) | B / T2 |
| T5 | Toss AI 페이로드 미저장 | `app/services/toss_ai_signals/parsing.py:242-243`의 `issue_payload`·`related_payload`를 새 행에 NULL로 저장(열은 유지, 마이그레이션 없음). 기존 행은 건드리지 않는다(삽입 전용 표) | 연 약 −67 MB(1.84 MB ÷ 10일 × 365, 추정) | C / T2 |
| T6 | 새 행 열 정리 | 새 기사에 `article_content`·`author`·`keywords`·`source_document_ids`·`user_id`·`is_analyzed`를 쓰지 않는 쓰기 경로 정리(`app/services/symbol_news_store.py`, `kr_news_collector`). 열 삭제 마이그레이션은 포함하지 않음 | 용량 변화 없음(NULL). 읽는 쪽 혼란 제거 | C / T2 |
| T7 | `toss_ai_signal_news` 정규화 | `news_id` 1행 + 신호 연결을 id만으로. `get_toss_ai_signals` 응답 모양은 유지 | 현재 약 −1.8 MB, 연 약 −68 MB(0.26 MB/일 × 중복률 71.7%, 추정) | B / T2 (표 추가형 마이그레이션 + 읽기 변경) |
| T8 | `news_direction` 운명 결정 | 판정기(`hermes-news-relevance`)를 되살려 방향을 쓰게 할지, 요인을 `config/candidate_scoring_v1.toml:48`에서 빼고 `non_price.py:45`의 `_NEWS`를 지울지. **앱 안에 LLM을 넣지 않는다**(하드룰 1: 판정은 out-of-process). 세 벤치마크 뉴스 목록 모두 방향이 없어(M3) 우선순위는 낮고, 방향 입력은 `toss_ai_signals`가 이미 맡는다 | 코드/정책 정합성. 용량 효과 없음 | A / T1 (결정 hk), 이후 구현은 별도 |

권장 순서: **T1 → T2(결정 후) → T3 → T4 → T5 → T6 → T7**, T8은 병행해 결정만 받는다.

---

## 5. unknown과 확인하지 못한 것

- aside 측정(`[A-8665]`)은 삼성전자 한 종목·약 40분 관측이다. 종목·시간대에 따른 건수·깊이 차이, 로그인 여부에 따른 차이, 서비스 서버의 실제 보관 기간은 **unknown**. TradingView 종목 뉴스의 16건(참조 repo 캡처) 대 30건(aside) 차이의 이유도 unknown이다.
- MCP·보드 소비자 호출 빈도(R7–R10, R15): `collection_usage` Redis 표지를 읽지 않았다 → **unknown**. 11.5시간 `pg_stat_statements`에서 `get_news` 저장본 읽기는 25회였다 [S16].
- `news_articles` 힙이 행 바이트의 2.3배인 원인 [S20].
- `pg_stat_user_tables`·`pg_stat_user_indexes` 누적 구간 [S8].
- 점수 후보 종목 집합 대비 `kr_news_collector` 종목 집합(보유 ∪ 워치 ∪ 최초 포착, 상한 30)의 덮임 정도. 점수 후보가 이 집합 밖이면 그 종목의 `pending_news`는 0이 아니라 "수집 안 됨"인데 현재 코드는 구분하지 않는다 — 측정하지 않았다.
- `get_news`가 저장하는 US 종목 수와 `finnhub_company_news` 증가 상한: 호출이 만드는 행이라 정상 상태 추정(§3.4)에 불확실성이 있다.

noticed but not touched:
- `symbol_news_relevance` pending 연결 15,109행이 판정되지 않고 늘고 있다 [S11][S18]. T8의 결정이 없으면 계속 쌓인다.
- 점수 `news_direction` 요인은 구조적으로 값이 없다(R2). 가중치 설정만 남아 있다.
- `ix_news_articles_url`이 `uq_news_article_url`과 같은 열이다. 병합된 hk 8664는 `LIKE` 접두 조회([S16])를 위해 별도의 `ix_news_articles_url_c`를 만들었으므로 T1은 그것을 지우지 않는다. 이 문서의 인덱스 크기·추정은 그 마이그레이션 적용 전 값이다.
- `news_ingestion_runs`는 뉴스 인제스터의 HTTP 경로(`app/services/llm_news_service.py:362`)가 쓰며 2026-09-30 이후 호출이 없다. 경로 자체의 정리는 이 조사 범위 밖이다.

---

## 부록 A. SQL 근거

모두 읽기 전용(`ssh pi "sudo docker exec -u postgres at-pg psql -p 25432 -d auto_trader -At -c ..."`). 실행: 2026-12-10 19:16–19:36 UTC(개별 질의 시각은 기록하지 않았고 구간으로만 표기한다. 기록된 시각: S1 약 19:16, pg_stat_statements 재설정 확인 19:31, S19 19:36:04). 같은 값을 다시 얻으려면 같은 SQL을 실행하되 `now()` 기준 값(S5·S6·S18·S19)은 실행 시각에 따라 달라진다.

```sql
-- S1 (19:16) 표 크기·행
SELECT relname, n_live_tup, pg_size_pretty(pg_total_relation_size(relid)), pg_total_relation_size(relid)
FROM pg_stat_user_tables WHERE relname ~ 'news|toss_ai|market_event' ORDER BY 4 DESC;
-- S2
SELECT pg_size_pretty(pg_relation_size('news_articles')), pg_size_pretty(pg_indexes_size('news_articles')),
       pg_size_pretty(pg_total_relation_size('news_articles'));   -- 68 MB | 88 MB | 156 MB
-- S3
SELECT feed_source, count(*), min(article_published_at)::date, max(article_published_at)::date,
       min(scraped_at)::date, max(scraped_at)::date, round(avg(length(title))),
       round(avg(coalesce(length(summary),0))), round(avg(coalesce(length(article_content),0)))
FROM news_articles GROUP BY 1 ORDER BY 2 DESC;
-- S4
SELECT feed_source, round(sum(pg_column_size(n.*))::numeric/1e6,2) mb,
       round(100*sum(pg_column_size(n.*))::numeric/(SELECT sum(pg_column_size(m.*)) FROM news_articles m),1) pct,
       round(100*count(*)::numeric/(SELECT count(*) FROM news_articles),1) pct_rows
FROM news_articles n GROUP BY 1 ORDER BY 2 DESC;
-- S5
SELECT feed_source, count(*) FILTER (WHERE scraped_at >= now()-interval '14 days') r14,
       round(count(*) FILTER (WHERE scraped_at >= now()-interval '14 days')/14.0,1) per_day
FROM news_articles GROUP BY 1 ORDER BY 2 DESC;
-- S6
SELECT feed_source, count(*) total,
       count(*) FILTER (WHERE coalesce(published_at, article_published_at AT TIME ZONE 'Asia/Seoul') >= now()-interval '7 days') d7,
       count(*) FILTER (WHERE coalesce(published_at, article_published_at AT TIME ZONE 'Asia/Seoul') >= now()-interval '30 days') d30,
       count(*) FILTER (WHERE coalesce(published_at, article_published_at AT TIME ZONE 'Asia/Seoul') >= now()-interval '90 days') d90,
       count(*) FILTER (WHERE article_published_at IS NULL) nullpub
FROM news_articles GROUP BY 1 ORDER BY 2 DESC;
-- S6b
SELECT feed_source, count(*) FILTER (WHERE published_at IS NULL), count(*) FILTER (WHERE published_precision IS NOT NULL),
       count(*) FILTER (WHERE first_received_at IS NOT NULL) FROM news_articles GROUP BY 1 ORDER BY 1;
-- S7
SELECT indexrelid::regclass, pg_size_pretty(pg_relation_size(indexrelid)), idx_scan, idx_tup_read
FROM pg_stat_user_indexes WHERE relid IN ('news_articles'::regclass,'symbol_news_relevance'::regclass,'news_article_related_symbols'::regclass)
ORDER BY pg_relation_size(indexrelid) DESC;
-- S8
SELECT relname, seq_scan, seq_tup_read, idx_scan, n_tup_ins, n_tup_upd, n_tup_del, n_dead_tup FROM pg_stat_user_tables
WHERE relname IN ('news_articles','symbol_news_relevance','news_article_related_symbols','news_analysis_results','toss_ai_signals','toss_ai_signal_news','news_ingestion_runs');
SELECT stats_reset FROM pg_stat_database WHERE datname='auto_trader';   -- NULL
-- S9
SELECT feed_source, count(*) FILTER (WHERE keywords IS NOT NULL), round(avg(pg_column_size(keywords))) FROM news_articles GROUP BY 1 ORDER BY 2 DESC;
-- S10
SELECT count(author), count(article_content), count(summary), count(source_document_ids), count(provider_article_id), count(user_id),
       count(*) FILTER (WHERE is_analyzed) FROM news_articles;   -- 0|0|29360|0|6706|0|0
-- S10b
SELECT feed_source, count(summary), round(avg(length(summary))) FROM news_articles
WHERE feed_source IN ('finnhub_company_news','finnhub_general_news','http_naver_mstock_mainnews') GROUP BY 1;
-- S11
SELECT market, status, relevance, count(*) FROM symbol_news_relevance GROUP BY 1,2,3 ORDER BY 1,2,3;
SELECT feed_source, market, count(*), count(DISTINCT symbol), min(first_seen_at)::date, max(first_seen_at)::date FROM symbol_news_relevance GROUP BY 1,2;
SELECT judged_by, count(*), min(judged_at)::date, max(judged_at)::date FROM symbol_news_relevance WHERE status<>'pending' GROUP BY 1;
SELECT feed_source, status, count(*), max(judged_at)::date FROM symbol_news_relevance GROUP BY 1,2 ORDER BY 1,2;
SELECT pg_size_pretty(sum(pg_column_size(s.*))), pg_size_pretty(sum(pg_column_size(s.hints))), pg_size_pretty(sum(coalesce(pg_column_size(s.reason),0))) FROM symbol_news_relevance s;
-- S12
SELECT market, relation_type, source, count(*), count(DISTINCT symbol), min(created_at)::date, max(created_at)::date FROM news_article_related_symbols GROUP BY 1,2,3;
SELECT n.feed_source, count(*), count(DISTINCT r.article_id), pg_size_pretty(sum(pg_column_size(r.*)))
FROM news_article_related_symbols r JOIN news_articles n ON n.id=r.article_id GROUP BY 1;
-- S13
SELECT n.feed_source, count(*) total, count(*) FILTER (WHERE EXISTS (SELECT 1 FROM symbol_news_relevance s WHERE s.article_id=n.id)) with_rel,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM news_article_related_symbols r WHERE r.article_id=n.id)) with_rel_sym,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM symbol_news_relevance s WHERE s.article_id=n.id AND s.status='confirmed')) with_confirmed
FROM news_articles n GROUP BY 1 ORDER BY 2 DESC;
-- S14
SELECT source, category, market, count(*), min(event_date), max(event_date), pg_size_pretty(sum(pg_column_size(m.*))),
       round(count(*) FILTER (WHERE first_received_at >= now()-interval '14 days')/14.0,1) FROM market_events m GROUP BY 1,2,3 ORDER BY sum(pg_column_size(m.*)) DESC;
SELECT source, category, count(*) FROM market_events WHERE category IN ('news_reaction','breaking_news','call_summary','wiim') GROUP BY 1,2;  -- wiim 24 만
-- S15 Toss AI
SELECT count(*), min(base_date), max(base_date), min(first_received_at)::date, max(first_received_at)::date, count(DISTINCT symbol), count(*) FILTER (WHERE signal_direction IS NOT NULL) FROM toss_ai_signals;
SELECT pg_size_pretty(sum(pg_column_size(reasoning_description))), pg_size_pretty(sum(pg_column_size(issue_payload))), pg_size_pretty(sum(pg_column_size(related_payload))), pg_size_pretty(sum(pg_column_size(keywords))), pg_size_pretty(sum(pg_column_size(t.*))) FROM toss_ai_signals t;
SELECT count(*), count(DISTINCT trace_id), count(DISTINCT news_id), min(provider_created_at)::date, max(provider_created_at)::date, pg_size_pretty(sum(pg_column_size(n.*))) FROM toss_ai_signal_news n;
SELECT count(*), min(c), percentile_cont(0.5) WITHIN GROUP (ORDER BY c), max(c), round(avg(c),1) FROM (SELECT trace_id, count(*) c FROM toss_ai_signal_news GROUP BY 1) x;  -- 879|1|6|27|7.8
SELECT percentile_cont(ARRAY[0.1,0.5,0.9]) WITHIN GROUP (ORDER BY extract(epoch from (s.observed_at - n.provider_created_at))/3600)
FROM toss_ai_signal_news n JOIN toss_ai_signals s ON s.trace_id=n.trace_id WHERE n.provider_created_at IS NOT NULL AND s.observed_at IS NOT NULL;  -- 0.69|4.09|9.94
SELECT agency_name, count(*) FROM toss_ai_signal_news GROUP BY 1 ORDER BY 2 DESC LIMIT 8;
-- S16 pg_stat_statements (stats_reset 2026-12-10 08:03:17 UTC)
SELECT calls, round(total_exec_time::numeric/1000,1) sec, rows, left(regexp_replace(substr(query, strpos(query,' FROM ')),'\s+',' ','g'),210)
FROM pg_stat_statements WHERE query ~* '(news_articles|symbol_news_relevance|news_article_related_symbols|news_analysis_results|toss_ai_signal)' AND query ~* '^ *SELECT'
AND query !~* 'pg_stat|information_schema|pg_column_size|keywords IS NOT NULL' ORDER BY calls DESC LIMIT 25;
SELECT stats_reset FROM pg_stat_statements_info;
-- S17
SELECT count(*) FROM news_ingestion_runs;  -- 7129
SELECT feed_set, status, count(*), min(started_at)::date, max(started_at)::date FROM news_ingestion_runs GROUP BY 1,2 ORDER BY 3 DESC;
-- S18
SELECT count(DISTINCT symbol), count(*), count(*) FILTER (WHERE status='pending'), count(*) FILTER (WHERE status='confirmed'), count(*) FILTER (WHERE status='excluded')
FROM symbol_news_relevance WHERE feed_source='naver_item_news' AND first_seen_at >= now()-interval '30 days';   -- 62|5833|5833|0|0
-- S19 (19:36:04 UTC) §3.4 보존 규칙을 오늘 데이터에 적용
SELECT feed_source, count(*), round(sum(pg_column_size(n.*))/1e6,2) FROM news_articles n
WHERE feed_source IN ('naver_item_news','finnhub_company_news','finnhub_general_news','http_naver_mstock_mainnews')
  AND ((feed_source<>'http_naver_mstock_mainnews' AND coalesce(published_at, article_published_at AT TIME ZONE 'Asia/Seoul') >= now()-interval '30 days')
    OR (feed_source='http_naver_mstock_mainnews' AND coalesce(published_at, article_published_at AT TIME ZONE 'Asia/Seoul') >= now()-interval '90 days')
    OR EXISTS (SELECT 1 FROM symbol_news_relevance s WHERE s.article_id=n.id AND s.status IN ('confirmed','excluded')))
GROUP BY 1 ORDER BY 1;   -- fin_company 1243|0.62, fin_general 624|0.40, mainnews 1675|1.02, naver_item 6170|1.84
-- S20
SELECT sum(pg_column_size(n.*)) FROM news_articles n;  -- 29,132,017 (힙 68 MB)
SELECT extname FROM pg_extension WHERE extname ~ 'pgstattuple';  -- 없음
```

## 부록 B. 참조 repo 인용

`finance-ref-analysis@619a3dd` (`~/work/finance-ref-analysis-ro`).

- `[R-TV]` `extracted/tradingview-sections.json:53-58` — `symbol_samsung_news`(url `/symbols/KRX-005930/news/`, 캡처 `scraped_at` 2026-11-20 14:00 KST, 파일 `:3`). 헤드라인 16건: Hankyung 13·Reuters 3, 말미 "계속 읽기". 시각·감성 없음.
- `[R-COV]` `comparison/data-coverage.md:130-137` — 뉴스 분류(Toss Basic, Naver 상세 "특징주·공시·해외 등", TradingView 헤드라인만), 감성(Toss AI 요약, Naver 없음, TradingView 없음).
- `[A-8665]` hk 8665 댓글 49256(작성 mac-personal, 2026-12-11 04:00–04:40 KST, m1 aside 측정, 읽기 전용, 세션 s5EVjIQovTUscMWV). §2.1의 모든 화면 값의 출처. 원문은 hk 댓글에 있다.
