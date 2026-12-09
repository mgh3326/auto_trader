# hk 8639 보드 요청의 PostgreSQL 타임아웃

2026-12-09 14:00–16:40 KST의 pi `at-pg` 로그에서 statement timeout 12건과 사용자 요청 취소 11건을 확인했다. 이 PR이 다루는 SQL은 타임아웃 5건을 일으킨 세 가지 SELECT다. 당시 로그는 PostgreSQL PID와 SQL 템플릿을 보존했다. `log_parameter_max_length_on_error=0`이고 `log_line_prefix='%m [%p] '`였으므로 일부 바인드와 요청 단위의 정확한 연결은 복원할 수 없다. `pg_stat_statements`와 `hypopg`는 설치되어 있지 않았다.

## 요청과 SQL

| KST와 PID | 로그의 SQL 조건 및 순서 | AT 코드와 HTTP |
| --- | --- | --- |
| 16:23:55.207 · 384745 | `review.trade_journals` ORM 전 열. `status = $1::varchar AND account_type = $2::varchar AND exit_date >= $3::timestamptz AND exit_date < $4::timestamptz AND instrument_type = $5::instrument_type ORDER BY exit_date, id LIMIT $6::integer` | `retro_trades.py::read_retro_trades.journals_read` · `GET /trading/api/retro/v1/retro_trades` |
| 16:37:10.995 · 385434, 16:37:15.238 · 384745 | `review.decision_evidence`의 `DECISIONS` projection. `market IN ($5::varchar) AND decided_at >= $1::timestamptz AND decided_at < $2::timestamptz AND symbol = $3::varchar ORDER BY decided_at, id LIMIT $4::integer` | `retro_decisions.py::_load_decision_data.read_decisions` · `GET /trading/api/retro/v1/retro_decisions` |
| 16:37:26.844 · 384745, 16:37:27.287 · 385687 | `SELECT id, decision_id, rung_index, kind, price, asof FROM review.decision_reference_prices WHERE decision_id IN ($2::uuid, $3::uuid, $4::uuid, $5::uuid) ORDER BY decision_id, id LIMIT $1::integer` | 같은 reader의 `read_prices` · 같은 `retro_decisions` 경로 |

`retro_trades`의 액세스 로그는 16:23:57.938에 `from=2026-12-09&to=2026-12-09&market=kr&limit=30`이었다. `retro_decisions` 두 종료 로그는 16:37:10.999, 16:37:15.251에 같은 `from=2026-11-10&to=2026-12-09&market=kr&symbol=004020&limit=500`을 보였다. 세 SELECT 모두 `read_snapshot`의 SQL별 8초 제한 아래 실행된다. 소스 SELECT가 타임아웃되어도 `guarded`가 unknown을 담으면 HTTP 200으로 종료할 수 있다.

Factortrail의 `internal/board/first_screen.go::decisionLine`은 종목 첫 화면에 최근 판단을 표시하려고 `retro_decisions`를 페이지와 기간별로 호출한다. `internal/board/orders.go`의 실주문 화면도 `retro_day`를 읽고 행의 판단과 체결을 보강하는 데 `retro_decisions`를 쓴다. 두 호출자가 같은 경로를 사용하므로 당시 두 화면 중 어느 요청인지 시간만으로 확정할 수 없다. 조사한 Factortrail checkout `7b81624`에는 `internal/board`에서 `RetroTrades`를 직접 호출하는 곳이 없고, `internal/mcp/retro.go::registerRetroTrades`에 해당 도구 경로가 있다. 당시 `retro_trades` 요청을 보드 화면에 귀속할 근거는 없다. `/strategies`의 `strategiesPage`는 목록을 받은 뒤 전략마다 활동 상세를 별도 호출한다. 그 경로와 세 타임아웃 SQL 사이의 직접 연결은 확인되지 않았다.

## 변경 전 기준

blue 및 green API 액세스 로그에서 05:00–07:40 UTC에 완료 상태가 기록된 GET을 합산했다. 액세스 로그에는 경과 시간이 없고 헤더 전 취소나 200 안의 unknown도 집계할 수 없다. 따라서 p50·p95와 경로별 취소 건수는 미관측이다.

| AT 경로 (`/trading/api/` 뒤) | HTTP 200 | 관측된 HTTP 실패 | 해당 코드 경로의 DB timeout |
| --- | ---: | ---: | ---: |
| `retro/v1/retro_decisions` | 52 | 0 | 4 |
| `retro/v1/retro_trades` | 1 | 0 | 1 |
| `retro/v1/retro_day` | 4 | 0 | 관측 없음 |
| `strategy-registry/strategies` | 2 | 0 | 관측 없음 |
| `strategy-registry/strategies/{strategy_id}/activity` | 2 | 0 | 관측 없음 |

## 인덱스와 실행 계획

`pg_indexes`에 있던 B-tree 키 목록이다. 별표는 UNIQUE다.

| 테이블 | 이름과 키 |
| --- | --- |
| `decision_evidence` | `decision_evidence_pkey (id)*`, `decision_evidence_decision_id_key (decision_id)*` |
| `decision_reference_prices` | `decision_reference_prices_pkey (id)*`, `uq_decision_reference_prices (decision_id, COALESCE(rung_index,-1), kind)*` |
| `trade_journals` | `pk_trade_journals (id)*`, `ix_trade_journals_account_type (account_type)`, `ix_trade_journals_correlation_id (correlation_id)`, `ix_trade_journals_created (created_at)`, `ix_trade_journals_paperclip_issue_id (paperclip_issue_id)`, `ix_trade_journals_symbol_status (symbol,status)` |

pi에서 원래 projection과 조건을 유지한 `EXPLAIN (ANALYZE, BUFFERS)`를 각각 1회 실행했다. 세 쿼리는 모두 `Limit → Sort → Seq Scan`으로 완료했다.

| 쿼리 | 실행 시간 | 실행 버퍼 hit/read | 결과 / 필터 제외 |
| --- | ---: | ---: | ---: |
| 판단 | 0.319 ms | 37 / 0 | 6 / 560 |
| 참조 가격 | 0.725 ms | 6 / 1 | 1 / 91 |
| 거래 저널 | 1.705 ms | 6 / 15 | 1 / 219 |

판단에는 UTC `[2026-11-09 15:00, 2026-12-09 15:00)`, `equity_kr`, `004020`, 5000을 썼다. 거래 저널에는 UTC `[2026-12-08 15:00, 2026-12-09 15:00)`, `closed`, `live`, `equity_kr`, 5000을 썼다. 참조 가격은 같은 판단 날짜 창에서 `316140`의 네 저장 판단 UUID와 20000을 썼다. 이는 타임아웃 로그의 인자 개수를 만족하는 재현 표본이며 당시 UUID와 일치하는지 확인할 수 없다.

이 표본은 평상시 스캔 비용을 보여 준다. 당시에는 16:39:51에 끝난 체크포인트가 쓰기에 269.885초를 기록했고, 다른 테이블과 `SELECT 1`에도 타임아웃이 있었다. 인덱스가 스캔 범위와 정렬 작업을 줄일 수 있으나 당시 8초 지연 중 각 요인의 비중은 미확인이다.

마이그레이션은 `(market, symbol, decided_at, id)`, `(decision_id, id)`, `(account_type, status, exit_date, id)`를 추가한다. 거래 저널의 시장·전략은 선택 조건이라 범위와 정렬 키 앞에 두지 않았다. 인덱스 사용은 기존 테이블 권한을 따르므로 별도의 GRANT가 필요하지 않다. 적용 후 계획은 미측정이다. 작업자에게 허용된 pi 작업은 읽기 전용이며 인덱스 적용은 설계 세션 소관이다.

인덱스 적용 전 동일한 판단 범위에서 새 첫 화면의 최신 판단 SELECT도 읽기 전용으로 1회 확인했다. 기존 상세 응답 전체에 대한 배포 후 비교는 아니다.

```text
Limit  (cost=42.27..42.28 rows=1 width=124) (actual time=25.757..25.759 rows=1 loops=1)
  Buffers: shared hit=6 read=31
  I/O Timings: shared read=25.206
  ->  Sort  (cost=42.27..42.28 rows=3 width=124) (actual time=25.754..25.755 rows=1 loops=1)
        Sort Key: decided_at DESC, id DESC
        Sort Method: top-N heapsort  Memory: 25kB
        Buffers: shared hit=6 read=31
        I/O Timings: shared read=25.206
        ->  Seq Scan on decision_evidence  (cost=0.00..42.26 rows=3 width=124) (actual time=13.450..25.579 rows=6 loops=1)
              Filter: ((decided_at >= '2026-11-09 15:00:00+00'::timestamp with time zone) AND (decided_at < '2026-12-09 15:00:00+00'::timestamp with time zone) AND (market = 'equity_kr'::text) AND (symbol = '004020'::text))
              Rows Removed by Filter: 560
              Buffers: shared read=31
              I/O Timings: shared read=25.206
Planning:
  Buffers: shared hit=457 read=17
  I/O Timings: shared read=13.471
Planning Time: 18.737 ms
Execution Time: 25.991 ms
```

## hk 8640 연동

- 모든 AT 요청에 `X-Request-ID`를 보낸다. 추적용으로 새 UUID를 권장한다. AT는 허용 형식의 값을 그대로 응답하며, 비어 있거나 잘못된 입력에는 UUID를 발급한다. 로그와 PostgreSQL에서는 `at-` 뒤에 응답 ID의 SHA-256 소문자 hex 앞 32자를 붙인 `db_tag`로 연결한다.
- 종목 첫 화면의 판단 줄은 `GET /trading/api/retro/v1/latest_decision?market=kr&symbol=005930&from=2025-12-10&to=2026-12-09`를 사용한다. 기존 `X-Retro-Read-Token`이 필요하며 `data`는 저장 판단 0건 또는 1건이다. 회고 탭에서 `retro_decisions`와 `retro_trades`의 상세를 조회한다.
- `/strategies` 첫 화면은 `GET /trading/api/strategy-registry/strategies`로 저장 레지스트리 요약을 받는다. `GET /trading/api/strategy-registry/strategies/{strategy_id}/activity`는 해당 전략의 상세를 열 때 호출한다.
- 실주문 탭은 `retro_day`, 모의 주문 탭은 `manual_paper_orders`를 사용한다. 판단과 체결 연결의 보강 호출은 선택한 주문 상세에서 수행한다.

## 배포 후 비교

1. 설계 세션에서 평일 20:30 KST 이후 마이그레이션을 적용하고 `pg_indexes`로 세 키를 확인한다. 인덱스는 autocommit에서 `CREATE INDEX CONCURRENTLY IF NOT EXISTS`와 5초 `lock_timeout`으로 생성한다. 실패로 INVALID 인덱스가 남으면 온라인 마이그레이션 재실행 시 해당 인덱스만 `DROP INDEX CONCURRENTLY IF EXISTS`로 제거한 뒤 재생성한다. 동일한 SQL projection, 바인드, LIMIT으로 `EXPLAIN (ANALYZE, BUFFERS)`를 다시 실행해 위 표에 after 실행 시간·버퍼·행 수와 계획 노드를 추가한다. 참조 가격 UUID는 위의 KST 창과 종목으로 조회해 준비한다. 실행 횟수, 시각, I/O 상황을 기록하고, 작은 표에서 여전히 순차 스캔을 선택하면 그 계획도 기록한다.
2. PostgreSQL 로그에 연결하려면 배포 설정에서 `log_line_prefix`에 `%a`를 포함한다. 실행 중인 연결은 `SELECT pid, application_name FROM pg_stat_activity WHERE application_name LIKE 'at-%'`로 확인한다.
3. 같은 거래일 14:00–16:40 KST에 blue/green API의 `request route=...` 로그를 집계한다. 경로별 수, 4xx/5xx, total·db_wait·sql ms의 p50/p95를 기록한다. 시간대별 `at-pg` statement timeout과 사용자 취소를 `db_tag`로 조인한다. HTTP 200 안의 retro `unknowns`도 재현 요청에서 확인한다.
4. 종목 첫 화면이 `latest_decision`만 호출하는지, `/strategies`가 활동 상세를 연 뒤에만 호출하는지 확인한다. 보드 변경 시점과 인덱스 배포 시점을 함께 기록한다. 쿼리별 실행 계획과 보드 fan-out 감소를 각각 관찰할 수 있다.

noticed but not touched · 후보 점수 목록, momentum snapshot, valuation freshness, FnGuide 탐색 및 기타 클라이언트 취소.


### 최대 코호트 적용 전 기준과 재실행

사고일을 끝으로 허용되는 가장 긴 366일 KST 창(UTC `[2025-12-08 15:00, 2026-12-09 15:00)`)을 사용했다. 거래 저널의 최대 단일 live 계좌 코호트는 KR 15건, 판단의 최대 단일 시장·종목·계좌 모드 코호트는 KR `041510` 12건(모드 NULL)이었다. 실제 SELECT에는 해당 루트에 없는 계좌 필터를 추가하지 않았다.

| 적용 전 계획 노드 | 실행 ms | 실행 shared hit/read | 결과 행 |
| --- | ---: | ---: | ---: |
| 거래 저널 · Limit → Sort → Seq Scan | 0.231 | 18 / 0 | 30 |
| 판단 · Limit → Sort → Seq Scan | 0.242 | 31 / 0 | 31 |
| 참조 가격 · Limit → Sort → Seq Scan | 0.076 | 1 / 0 | 21 |

위 숫자는 같은 스크립트의 마지막 1회 결과다. 앞선 실행은 각각 0.308 / 0.561 / 0.684 ms였고 참조 가격은 shared read 1을 기록했다. 적용 후 결과와 함께 페이지 캐시·디스크 부하의 차이를 기록한다.

다음 SQL을 `8639-representative.sql`로 저장한다. `pin_cohorts`가 없으면 현재 데이터에서 코호트를 다시 고르고, 지정하면 적용 전과 같은 입력 시장·종목을 사용한다. 적용 뒤 같은 날짜에 소급 데이터가 들어왔으면 결과 건수 차이를 함께 기록한다.

```bash
ssh pi 'sudo -n docker exec -i -u postgres at-pg psql -X -p 25432 -d auto_trader -v pin_cohorts=1 -At' < 8639-representative.sql | tee 8639-after-plans.txt
```

```sql
\set ON_ERROR_STOP on
\set lo '2025-12-08 15:00:00+00'
\set hi '2026-12-09 15:00:00+00'

-- Widest permitted KST window ending on the incident date. Rank within the
-- route's live/closed scope, and never print the stored account identifier.
SELECT instrument_type AS journal_market, count(*) AS journal_cohort_rows
FROM review.trade_journals
WHERE account_type = 'live' AND status = 'closed'
  AND exit_date >= :'lo'::timestamptz AND exit_date < :'hi'::timestamptz
GROUP BY instrument_type, account
ORDER BY count(*) DESC, instrument_type, account NULLS LAST
LIMIT 1 \gset
\echo journal_market :journal_market journal_cohort_rows :journal_cohort_rows

-- Match the symbol-scoped request. The actual reader includes all account
-- modes for that market and symbol.
SELECT market AS decision_market, symbol AS decision_symbol,
       COALESCE(account_mode, '<NULL>') AS largest_decision_mode, count(*) AS decision_cohort_rows
FROM review.decision_evidence
WHERE market IN ('equity_kr', 'equity_us', 'crypto')
  AND decided_at >= :'lo'::timestamptz AND decided_at < :'hi'::timestamptz
GROUP BY market, symbol, account_mode
ORDER BY count(*) DESC, market, symbol, account_mode NULLS LAST
LIMIT 1 \gset
\echo decision_market :decision_market decision_symbol :decision_symbol account_mode :largest_decision_mode decision_cohort_rows :decision_cohort_rows
\if :{?pin_cohorts}
  \set journal_market equity_kr
  \set decision_market equity_kr
  \set decision_symbol 041510
\endif

EXPLAIN (ANALYZE, BUFFERS) SELECT review.trade_journals.id, review.trade_journals.symbol, review.trade_journals.instrument_type, review.trade_journals.side, review.trade_journals.entry_price, review.trade_journals.quantity, review.trade_journals.amount, review.trade_journals.thesis, review.trade_journals.strategy, review.trade_journals.target_price, review.trade_journals.stop_loss, review.trade_journals.min_hold_days, review.trade_journals.hold_until, review.trade_journals.indicators_snapshot, review.trade_journals.metadata, review.trade_journals.status, review.trade_journals.trade_id, review.trade_journals.exit_price, review.trade_journals.exit_date, review.trade_journals.exit_reason, review.trade_journals.pnl_pct, review.trade_journals.buy_fx_rate, review.trade_journals.sell_fx_rate, review.trade_journals.fx_pnl_krw, review.trade_journals.security_pnl_usd, review.trade_journals.security_pnl_krw, review.trade_journals.total_pnl_krw, review.trade_journals.fx_rate_source, review.trade_journals.fx_pnl_accuracy, review.trade_journals.account, review.trade_journals.account_type, review.trade_journals.paper_trade_id, review.trade_journals.paperclip_issue_id, review.trade_journals.correlation_id, review.trade_journals.notes, review.trade_journals.created_at, review.trade_journals.updated_at
	FROM review.trade_journals
	WHERE review.trade_journals.status = 'closed'::VARCHAR AND review.trade_journals.account_type = 'live'::VARCHAR AND review.trade_journals.exit_date >= :'lo'::TIMESTAMP WITH TIME ZONE AND review.trade_journals.exit_date < :'hi'::TIMESTAMP WITH TIME ZONE AND review.trade_journals.instrument_type = :'journal_market'::instrument_type ORDER BY review.trade_journals.exit_date, review.trade_journals.id
	 LIMIT 5000::INTEGER;

EXPLAIN (ANALYZE, BUFFERS) SELECT review.decision_evidence.id, review.decision_evidence.decision_id, review.decision_evidence.decision_kind, review.decision_evidence.decided_at, review.decision_evidence.decided_by, review.decision_evidence.market, review.decision_evidence.account_mode, review.decision_evidence.symbol, review.decision_evidence.side, review.decision_evidence.strategy, review.decision_evidence.sleeve_id, review.decision_evidence.candidate_call_id, review.decision_evidence.candidate_symbol, review.decision_evidence.candidate_link_basis, review.decision_evidence.currency, review.decision_evidence.stop_price, review.decision_evidence.stop_basis, review.decision_evidence.stop_source, review.decision_evidence.target_price, review.decision_evidence.horizon_sessions, review.decision_evidence.forecast_ids, review.decision_evidence.report_item_uuid, review.decision_evidence.policy_version, review.decision_evidence.policy_content_hash
	FROM review.decision_evidence
	WHERE review.decision_evidence.market IN (:'decision_market'::VARCHAR) AND review.decision_evidence.decided_at >= :'lo'::TIMESTAMP WITH TIME ZONE AND review.decision_evidence.decided_at < :'hi'::TIMESTAMP WITH TIME ZONE AND review.decision_evidence.symbol = :'decision_symbol'::VARCHAR ORDER BY review.decision_evidence.decided_at, review.decision_evidence.id
	 LIMIT 5000::INTEGER;

-- Use the same decision population and ORDER BY / limit as the reader.
-- Generate the IN-list so EXPLAIN measures the price read alone.
WITH selected AS (
    SELECT decision_id
    FROM review.decision_evidence
    WHERE market = :'decision_market' AND symbol = :'decision_symbol'
      AND decided_at >= :'lo'::timestamptz AND decided_at < :'hi'::timestamptz
    ORDER BY decided_at, id
    LIMIT 5000
)
SELECT format(
    'EXPLAIN (ANALYZE, BUFFERS) SELECT id, decision_id, rung_index, kind, price, asof
     FROM review.decision_reference_prices WHERE decision_id IN (%s)
     ORDER BY decision_id, id LIMIT 20000',
    string_agg(format('%L::uuid', decision_id), ', ' ORDER BY decision_id)
)
FROM selected
HAVING count(*) > 0
\gexec
```

### 배포 전후 장 구간 집계

`pg_stat_statements`가 있으면 각 거래일 14:00 KST와 16:40 KST에 아래 SQL을 같은 인스턴스에서 실행한다. `stats_reset`이 같고 카운터가 감소하지 않은 경우에만 구간 종료값에서 시작값을 뺀다. `queryid`별 `Δtotal_exec_time / Δcalls`로 평균을 구한다. 서버 측 누적 카운터이므로 요청별 지연이나 실패 건수를 대신하지 않는다.

```sql
SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements') AS has_stats \gset
\if :has_stats
SELECT now() AS captured_at, info.stats_reset, s.queryid, s.calls,
       s.total_exec_time, s.rows, s.shared_blks_hit, s.shared_blks_read
FROM pg_stat_statements AS s
CROSS JOIN pg_stat_statements_info AS info
WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND s.query ~* '^select'
  AND s.query ~ 'FROM review\.(decision_evidence|decision_reference_prices|trade_journals)([^a-z_]|$)'
ORDER BY s.queryid;
\endif
```

요청 비교는 두 창 모두 액세스 로그로 HTTP 상태를 집계하고 추적 로그로 지연을 집계한다. 인증 단계에서 중단된 요청도 액세스 로그 집계에 포함한다. 날짜별 동일 창의 API 로그 파일을 준비한 뒤 실행한다. 첫 창은 `2026-12-09T05:00:00Z`–`2026-12-09T07:40:00Z`이고 다음 창도 KST 14:00–16:40이다. `BEFORE`와 `AFTER`에는 준비한 파일 경로를 넘긴다. `log_line_prefix`에 `%a`를 반영한 후에는 `at-pg` 로그의 `db_tag`별 statement timeout도 합산한다.

```bash
# FROM과 TO는 해당 거래일의 UTC 경계다.
ssh pi "for c in shiftgate-at-api-blue shiftgate-at-api-green; do
  sudo -n docker logs --timestamps --since '$FROM' --until '$TO' "\$c" 2>&1
done" > "$WINDOW_LOG"
ssh pi "sudo -n docker logs --since '$FROM' --until '$TO' at-pg 2>&1" > "$WINDOW_PG_LOG"

python3 - "$BEFORE" "$BEFORE_PG" "$AFTER" "$AFTER_PG" <<'PY_COMPARE'
from collections import Counter, defaultdict
from math import ceil
import re
import sys

trace = re.compile(
    r"request route=(\S+) status=(\d+) total_ms=(\S+) db_wait_ms=(\S+) "
    r"sql_ms=(\S+) db_tag=(at-[0-9a-f]{32})"
)
access = re.compile(r'"GET (/trading/api/[^? ]+)(?:\?[^ ]*)? HTTP/[^"]+" (\d+)')
operations = {"retro_decisions", "retro_trades", "retro_day", "latest_decision",
              "strategies", "activity", "manual_paper_orders"}
for label, api, pg in (("before", *sys.argv[1:3]), ("after", *sys.argv[3:5])):
    counts = defaultdict(Counter)
    durations = defaultdict(list)
    routes_by_tag = defaultdict(set)
    with open(api) as lines:
        for line in lines:
            if match := trace.search(line):
                route, status, *values, tag = match.groups()
                if route.rsplit("/", 1)[-1] in operations:
                    routes_by_tag[tag].add(route)
                    durations[route].append(tuple(map(float, values)))
            elif match := access.search(line):
                route, status = match.groups()
                if route.rsplit("/", 1)[-1] in operations:
                    route = re.sub(r"/strategies/[^/]+/activity$", "/strategies/{strategy_id}/activity", route)
                    counts[route][int(status)] += 1
    timeouts = Counter()
    tagged = False
    with open(pg) as lines:
        for line in lines:
            if tag_match := re.search(r"\bat-[0-9a-f]{32}\b", line):
                tagged = True
                if "canceling statement due to statement timeout" in line:
                    routes = routes_by_tag.get(tag_match[0], set())
                    route = next(iter(routes)) if len(routes) == 1 else "<unmatched>"
                    timeouts[route] += 1
    for route, statuses in sorted(counts.items()):
        quantiles = []
        for column in zip(*durations[route]):
            ordered = sorted(column)
            quantiles.append(tuple(ordered[ceil(p * len(ordered)) - 1] for p in (0.5, 0.95)))
        print(label, route, dict(statuses), "failures",
              sum(n for status, n in statuses.items() if status >= 400),
              "p50/p95 total,wait,sql", quantiles or "unobserved",
              "tagged_timeouts", timeouts[route] if tagged else "unobserved")
    print(label, "unmatched_tagged_timeouts", timeouts["<unmatched>"])
PY_COMPARE
```

설계 세션이 배포 뒤 실제 인덱스 사용 계획과 동일 장 구간 비교를 실행해 hk 8639에 남긴다.

## PostgreSQL 로그의 SELECT 원문

**trade_journals**

```sql
SELECT review.trade_journals.id, review.trade_journals.symbol, review.trade_journals.instrument_type, review.trade_journals.side, review.trade_journals.entry_price, review.trade_journals.quantity, review.trade_journals.amount, review.trade_journals.thesis, review.trade_journals.strategy, review.trade_journals.target_price, review.trade_journals.stop_loss, review.trade_journals.min_hold_days, review.trade_journals.hold_until, review.trade_journals.indicators_snapshot, review.trade_journals.metadata, review.trade_journals.status, review.trade_journals.trade_id, review.trade_journals.exit_price, review.trade_journals.exit_date, review.trade_journals.exit_reason, review.trade_journals.pnl_pct, review.trade_journals.buy_fx_rate, review.trade_journals.sell_fx_rate, review.trade_journals.fx_pnl_krw, review.trade_journals.security_pnl_usd, review.trade_journals.security_pnl_krw, review.trade_journals.total_pnl_krw, review.trade_journals.fx_rate_source, review.trade_journals.fx_pnl_accuracy, review.trade_journals.account, review.trade_journals.account_type, review.trade_journals.paper_trade_id, review.trade_journals.paperclip_issue_id, review.trade_journals.correlation_id, review.trade_journals.notes, review.trade_journals.created_at, review.trade_journals.updated_at
	FROM review.trade_journals
	WHERE review.trade_journals.status = $1::VARCHAR AND review.trade_journals.account_type = $2::VARCHAR AND review.trade_journals.exit_date >= $3::TIMESTAMP WITH TIME ZONE AND review.trade_journals.exit_date < $4::TIMESTAMP WITH TIME ZONE AND review.trade_journals.instrument_type = $5::instrument_type ORDER BY review.trade_journals.exit_date, review.trade_journals.id
	 LIMIT $6::INTEGER
```

**decision_evidence**

```sql
SELECT review.decision_evidence.id, review.decision_evidence.decision_id, review.decision_evidence.decision_kind, review.decision_evidence.decided_at, review.decision_evidence.decided_by, review.decision_evidence.market, review.decision_evidence.account_mode, review.decision_evidence.symbol, review.decision_evidence.side, review.decision_evidence.strategy, review.decision_evidence.sleeve_id, review.decision_evidence.candidate_call_id, review.decision_evidence.candidate_symbol, review.decision_evidence.candidate_link_basis, review.decision_evidence.currency, review.decision_evidence.stop_price, review.decision_evidence.stop_basis, review.decision_evidence.stop_source, review.decision_evidence.target_price, review.decision_evidence.horizon_sessions, review.decision_evidence.forecast_ids, review.decision_evidence.report_item_uuid, review.decision_evidence.policy_version, review.decision_evidence.policy_content_hash
	FROM review.decision_evidence
	WHERE review.decision_evidence.market IN ($5::VARCHAR) AND review.decision_evidence.decided_at >= $1::TIMESTAMP WITH TIME ZONE AND review.decision_evidence.decided_at < $2::TIMESTAMP WITH TIME ZONE AND review.decision_evidence.symbol = $3::VARCHAR ORDER BY review.decision_evidence.decided_at, review.decision_evidence.id
	 LIMIT $4::INTEGER
```

**decision_reference_prices**

```sql
SELECT review.decision_reference_prices.id, review.decision_reference_prices.decision_id, review.decision_reference_prices.rung_index, review.decision_reference_prices.kind, review.decision_reference_prices.price, review.decision_reference_prices.asof
	FROM review.decision_reference_prices
	WHERE review.decision_reference_prices.decision_id IN ($2::UUID, $3::UUID, $4::UUID, $5::UUID) ORDER BY review.decision_reference_prices.decision_id, review.decision_reference_prices.id
	 LIMIT $1::INTEGER
```
