## 목표
`GET /trading/api/research-minutes/latest-context`의 각 파트가 항목 유무, 원천이 확인한 빈 결과, 조회 실패·미실행, 실패한 최신 조회 뒤 저장 행을 사용한 stale 결과를 구분하고, 종목별 증거와 시장 전체 참고를 혼동하지 않도록 한다. 기존 응답 필드는 유지하고 상태·범위·기준시각 근거만 추가한다.

## 데이터 형태
라우터는 `LatestResearchContext`의 기존 market/symbol/read_at/news/disclosures/calendar_events/investor_flows/provider_calls 필드를 보존한다. 각 `LatestContextPart`에는 기존 status/items/error_class와 함께 source 및 basis time을 추가한다. `not_confirmed`에는 실패 원인 클래스, stale cache에는 `stale` 표지와 저장 시각을 둔다. flow item은 `symbol` 또는 `market` scope를 명시하고, basis time·단위·provisional 표지를 보존한다. 데이터는 기존 뉴스·공시·이벤트·KR 시장 일별 수급 reader와 읽기 전용 provider 호출에서만 온다.

## 닫힌 Acceptance
1. `uv run pytest <latest-context tests> -q` → 파트별 stale-cache / not_confirmed / confirmed_none 구분과 market-scope flows 표기를 포함해 통과.
2. 변경 Python 파일의 Ruff 검사 clean, 새 테스트 파일이 `ci_shards`에 정확히 한 번 등록.
3. 기존 응답 필드를 유지하면서 상태·범위·basis-time 계약을 문서화한다. 새로운 수집기·예약·쓰기 경로는 추가하지 않는다.

## 플레이북
Feature: 데이터 형태를 고정하고 가장 얇은 endpoint 경로를 확장한 뒤 각 원천의 실패·빈 결과·stale 경계를 검증한다.

## #2952에서 이관된 리뷰 finding (13)
모두 PR #2952의 GitHub 리뷰 comment이며 기존 처분은 hk 8266으로 defer였다.

- r4781331157 (medium): 실패한 최신 뉴스 조회가 cached headlines를 `ok`로 내고 freshness/failure 정보를 버린다. stale copy를 보존하되 실패와 저장 시각을 노출한다.
- r4781331164 (medium): 이벤트 SELECT 0건만으로 `confirmed_none`이라 하며, ingestion partition이 실패했거나 실행되지 않은 경우를 구분하지 않는다. 시장·범주·기간별 coverage를 확인한다.
- r4781331168 (medium): KIS 구조화 빈 결과 `{buyers: [], sellers: []}`를 truthy 데이터로 처리하며 `investor_groups_missing`/`intraday_missing`을 무시한다.
- r4781331176 (medium): 종목 필터 없는 Toss 랭킹을 `symbol_flow_source`로 내보내 다른 종목의 값이 요청 종목 evidence가 된다. 시장 범위로 표기하고 종목 상태 판정에서 제외한다.
- r4781331180 (medium): 주말·휴일에는 직전 intraday snapshot이 사라진다. 해당 날짜 이하 최신 저장 snapshot과 원천 시각을 사용한다.
- r4781331184 (medium): whitespace-only symbol이 정규화 후 빈 문자열이 되어 전체 시장 이벤트를 읽을 수 있다. 서비스 조회 전에 거부하고 조회가 없음을 테스트한다.
- r4781331189 (low): `provider_calls`가 실제 provider 시도가 아니라 wrapper/block 개수다. 실제 경계 시도 수로 집계한다.
- r4781331365 (medium): stale/degraded 뉴스 경로가 `ok`가 되어 실패 및 freshness evidence를 잃는다. r4781331157과 같은 수정 단위.
- r4781331379 (medium): whitespace-only symbol로 전체 이벤트가 노출된다. r4781331184와 같은 수정 단위.
- r4781331386 (medium): 구조화 KIS 빈 결과와 시장 전체 Toss 랭킹이 종목 evidence가 된다. r4781331168/1176과 같은 수정 단위.
- r4781331396 (medium): `provider_calls`가 실제 시도 수와 다르며 DART 빈 조회 확인용 두 번째 요청도 누락한다. r4781331189와 같은 수정 단위.
- r4781331410 (medium): 6자리 숫자가 아닌 유효 KR short code는 flow handler 입력 검증에서 실패해 이미 읽은 일별/장중 DB evidence까지 버린다. 종목 provider 조회를 DB evidence와 분리한다.
- r4781331419 (medium): 장중 확인 경계 전 직전 세션 고정 조회가 이전 확정 일별 값을 놓친다. 저장된 최신 확정 group을 tentative/intraday와 독립적으로 선택한다.

## 진행 메모
초기 상태: branch `wk/athk8283-latest-context-fixes`, 시작 head `8b2f17a34befa31af6c435023d242ecc171d50e0`. 구현과 검증 후 이 파일을 기준으로 `report.md`를 작성한다.
