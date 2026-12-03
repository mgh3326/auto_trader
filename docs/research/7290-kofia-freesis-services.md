# 7290 / 8200 — 금융투자협회 FreeSIS 통계 서비스 조사

대상: 금융투자협회 종합통계 포털 `https://freesis.kofia.or.kr` (공개 페이지, 로그인 없음)
작업: hk 7290(조사, 병합됨) → hk 8200(이 문서를 갱신하고 수집기를 만듦)
조사 시각: hk 7290 = 2026-12-03 KST 02:00–02:06, hk 8200 = 2026-12-03 KST 12:00 전후
결론: **일반 데스크톱 Chrome `User-Agent` 를 붙인 평문 Python HTTP 요청(`httpx`, `requests`)으로 FreeSIS 의 JSON 서비스가 응답한다.** 증시자금추이·신용공여 잔고 추이·대차거래추이 세 시계열은 수집기(`scripts/collect_kofia_freesis.py`)로 만들었다. 공매도 통계는 FreeSIS 메뉴에 없다.

## 1. hk 7290 결론의 정정

hk 7290 은 `curl` 형 요청이 `/stat/main.do` 에서 빈 본문과 `X-BotManager-Location`(봇 탐지 차단)을 받는 것을 보고 「평문 요청으로 데이터가 돌아오는 시계열이 없다」고 결론냈다. 그 관찰은 맞지만 결론은 요청 방식에 한정된 것이었다.

- 같은 요청을 일반 데스크톱 Chrome `User-Agent` 의 Python 클라이언트로 보내면 차단되지 않는다(아래 §2 표). 쿠키·JavaScript·도전 응답 해결은 필요 없다.
- 데이터는 HTML 이 아니라 JSON POST 서비스로 온다. 화면(`/stat/FreeSIS.do`)은 eXBuilder6 앱(`/ui/app/com/main/Main.clx.js`)을 띄우고, 앱이 `/meta/*.do` 서비스를 호출한다.
- 우회는 하지 않았다: BotManager 도전 해결, 봇 탐지 스크립트 실행, 브라우저 쿠키 수집, TLS 핑거프린트 위장 라이브러리는 쓰지 않았다. 일반적인 브라우저 `User-Agent` 와 사이트 앱이 보내는 `Referer` 만 보낸다.
- 같은 정지 규칙은 유지된다: 어느 요청이든 리다이렉트나 BotManager 로 돌려지면 수집기는 그것을 닫힌 실패(`redirect_refused`, `bot_denied`, `empty_body`)로 보고하고 다른 방식으로 다시 시도하지 않는다.

## 2. 평문 요청 증거 (HTTP 상태)

조건: Python `requests` 2.32 와 `httpx` 0.28, 쿠키 없음, 리다이렉트 자동 추적 없음, 요청 사이 1초 이상. 클라이언트 헤더는 §3.1.

| 요청 | HTTP 상태 | 콘텐츠 | 비고 |
|---|---|---|---|
| `GET /stat/main.do` (Chrome UA) | 200 | text/html · 약 48 KB | 메뉴 링크가 있는 본문. 리다이렉트 없음 |
| `GET /stat/FreeSIS.do?parentDivId=MSIS10000000000000&serviceId=STATSCU0100000060` | 200 | text/html · 약 3 KB | `Main.clx.js` 를 로드하는 부트스트랩 |
| `GET /ui/app/com/main/Main.clx.js`, `/ui/cpr-lib/user-modules.js` | 200 | JavaScript · 111 KB, 460 KB | 서비스 호출 규칙이 들어 있는 앱 코드(읽기만 했다) |
| `POST /meta/getMenuData.do` | 200 | application/json · 약 58 KB | 메뉴 노드 152개 |
| `POST /meta/getSrvData.do` (서비스마다) | 200 | application/json · 15–17 KB | 서비스 메타데이터 |
| `POST /meta/getMetaDataList.do` (060·070·140) | 200 | application/json | 행 데이터 |
| 같은 POST, `httpx` 기본 `User-Agent` | 200 | 본문 0 B | 봇 탐지 거부. 데이터 없음 |
| `GET /stat/main.do` (hk 7290 의 `curl`) | 200 | 본문 0 B + `X-BotManager-Location` | hk 7290 기록. 이 수집기는 이 모양을 `bot_denied`/`empty_body` 로 닫는다 |

## 3. 요청·응답 형태

### 3.1 클라이언트 규칙

- `httpx.AsyncClient`, `follow_redirects=False`, `trust_env=False`, 타임아웃 60초, HTTP/1.1.
- 헤더: `User-Agent`(데스크톱 Chrome 131), `Content-Type: application/json; charset=UTF-8`, `Referer: https://freesis.kofia.or.kr/ui/`, `Accept: application/json, text/javascript, */*; q=0.01`.
- 요청 사이 1.1초 이상(`MIN_REQUEST_INTERVAL_SECONDS`).
- 닫힌 URL 하나만 쓴다: `https://freesis.kofia.or.kr/meta/getMetaDataList.do`. 서비스 메타데이터(`getSrvData.do`)와 메뉴(`getMenuData.do`)는 발견 때만 쓰고 수집기는 호출하지 않는다.

### 3.2 메뉴와 서비스 메타데이터

`POST /meta/getMenuData.do` — 본문 `{"dmSearchData":{"strSvrId":"MSIS00000000000000","strDivId":["MSIS10000000000000","MSIS20000000000000", …],"app_peron_yn":"Y","language_gb":"KOR","strGetCode":"N"}}`. 응답 `dsMainMenu` 에 `DIVISION_ID`·`DIVISION_NM`·`PARENT_DIVID`·`SERVICE_ID` 가 있다(`strSvrId` 에 서비스 ID 를 넣고 `strDivId` 를 단일 분류 문자열로 보내면 빈 목록이 온다 — 앱은 `MSIS00000000000000` 과 최상위 분류 13개 목록을 보낸다).

`POST /meta/getSrvData.do` — 본문 `{"dmSearchData":{"strSvrId":"<serviceId>","strDivId":"<parentDivId>","app_peron_yn":"Y","language_gb":"KOR","strGetCode":"N"}}`. 응답 필드: `dsGridSQL`(`OBJ_NM` 서블릿 이름, `OUTPUT_SQLKEY`), `dsSearch`(검색 조건과 `SRCH_METAVAR` 변수 이름), `dsGrid`(열 정의 `HEADER_ID`·`HEADER_NM`·`PARENT_HDRID`), `dsGridInfo`(`BASIC_UNIT`·`BASIC_UNITDSP`·`PRINCIPLE_ATC` 각주), `dsLatestDate`, `dsListAppDt`. 이것은 메타데이터이고 행 데이터가 아니다.

### 3.3 행 데이터

앱 코드(`user-modules.js` 의 `registerDataSubmission`)가 서비스마다 같은 서브미션을 등록한다. 행 데이터는 서비스 이름이 아니라 메타의 `OBJ_NM` 으로 부른다.

```
POST /meta/getMetaDataList.do
{"dmSearch":{"OBJ_NM":"STATSCU0100000060BO","tmpV1":"D","tmpV45":"20261125","tmpV46":"20261201","tmpV40":"1"}}
```

- `tmpV1` 자료 주기(`D` 일별), `tmpV45`/`tmpV46` 시작·종료일 `YYYYMMDD`(양 끝 포함).
- `tmpV40`, `tmpV41` 단위 **나눗수**: `1` = 원/주(정확한 원 단위), `1000000` = 백만원. 🔴 `tmpV40` 를 보내지 않으면 금액 열이 `null` 로 온다(값이 없는 것이 아니라 단위 미선택). 코드값 `06` 같은 공통코드를 보내면 6으로 나눈 값이 온다 — 반드시 `1`.
- 응답 `{"unit":"","ds1":[{"TMPV1":"YYYYMMDD","TMPV2":…},…],"dsmHeader":""}`. 열 `TMPV<n>` 은 메타의 `H00<n>` 과 같은 번호다. 행은 최신 날짜 먼저다. 한 번에 보낼 수 있는 기간은 확인한 범위 안에서 제한이 없었다(전 기간 약 1 MB, 7천여 행도 한 응답). 수집기는 366일 창으로 나눠 부른다.
- 대차거래추이 응답에는 `합계`·`평균` 요약 행이 날짜 행 뒤에 붙는다(`TMPV1` 이 날짜가 아님). 수집기는 이를 건너뛴다.

### 3.4 합성 응답 예시(값은 지어낸 것)

```json
{"unit":"","ds1":[{"TMPV1":"20300104","TMPV2":50000000000001,"TMPV3":12000000000000,"TMPV4":70000000000000,"TMPV5":900000000000,"TMPV6":1500000000,"TMPV7":0.3}],"dsmHeader":""}
```

## 4. 시계열별 상세

### 4.1 증시자금추이 — `market_funds`

| 항목 | 값 |
|---|---|
| serviceId / 메뉴 | `STATSCU0100000060` · 주식 > 증시자금 > 증시자금추이 |
| 서블릿 `OBJ_NM` | `STATSCU0100000060BO` |
| 요청 JSON | `{"dmSearch":{"OBJ_NM":"STATSCU0100000060BO","tmpV1":"D","tmpV45":"<시작>","tmpV46":"<종료>","tmpV40":"1"}}` |
| 응답 열 | `TMPV1` 날짜, `TMPV2` 투자자예탁금(장내파생상품 거래예수금 제외), `TMPV3` 장내파생상품 거래예수금, `TMPV4` 대고객 환매조건부채권(RP) 매도잔고, `TMPV5` 위탁매매 미수금, `TMPV6` 위탁매매 미수금 대비 실제 반대매매금액, `TMPV7` 미수금 대비 반대매매비중 |
| 단위 | `TMPV2`–`TMPV6` 원(`tmpV40=1`), `TMPV7` 퍼센트(공급자가 소수 첫째 자리로 반올림) |
| 가장 이른 날짜 | 1998-06-18 (각주 「증시자금은 1998.6.18부터」; 실측 첫 행 `19980618`) |
| 최신 날짜 | 조회일 전 영업일(`dsLatestDate` 의 `RD`) |
| 평문 요청 결과 | 메타·행 데이터 모두 200 JSON |
| 주의 | 실제 반대매매금액(`TMPV6`)·비중(`TMPV7`)은 각주상 2006-04-14 이후만 집계된다. 그 전 값은 공급자가 0 을 보낸다(실측: 2006-04-13 까지 0). 수집기는 이 0 을 NULL(`before_provider_coverage`)로 저장한다. 각주: 2023-10-25 자료부터 반대매매 체결금액으로 집계 |

### 4.2 신용공여 잔고 추이 — `credit_balance`

| 항목 | 값 |
|---|---|
| serviceId / 메뉴 | `STATSCU0100000070` · 주식 > 신용공여현황 > 신용공여 잔고 추이 |
| 서블릿 `OBJ_NM` | `STATSCU0100000070BO` |
| 요청 JSON | `{"dmSearch":{"OBJ_NM":"STATSCU0100000070BO","tmpV1":"D","tmpV45":"<시작>","tmpV46":"<종료>","tmpV40":"1"}}` |
| 응답 열 | `TMPV2`/`TMPV3`/`TMPV4` 신용거래융자 전체/유가증권/코스닥, `TMPV5`/`TMPV6`/`TMPV7` 신용거래대주 전체/유가증권/코스닥, `TMPV8` 청약자금 대출, `TMPV9` 예탁증권담보융자. KOSPI/KOSDAQ 구분이 있다 |
| 단위 | 원(`tmpV40=1`) |
| 가장 이른 날짜 | 1998-07-01 (각주 「신용공여는 1998.7.1부터」). 서버는 1998-01-30 부터 0 행을 내지만 문서화된 시작 이전이라 수집기는 저장하지 않는다 |
| 날짜 기준 | 각주: 자료는 **결제일 기준**이다. 최신 날짜가 증시자금보다 하루 늦을 수 있다 |
| 평문 요청 결과 | 메타·행 데이터 모두 200 JSON |
| 주의 | 각주: 2002-05-02 이후 유가증권·코스닥 신용융자가 모두 집계된다(그 전 `TMPV4` 의 0 은 NULL(`before_provider_coverage`)로 저장). 2007-07-02 이후 ETF 신용공여가 포함된다. 그 밖의 0(예: 청약자금 대출)은 공급자가 보고한 값으로 둔다 |

### 4.3 대차거래추이 — `securities_lending`

| 항목 | 값 |
|---|---|
| serviceId / 메뉴 | `STATSCU0100000140` · 주식 > 대차거래 > 대차거래추이 |
| 서블릿 `OBJ_NM` | `STATSCU0100000140BO` |
| 요청 JSON | `{"dmSearch":{"OBJ_NM":"STATSCU0100000140BO","tmpV1":"D","tmpV45":"<시작>","tmpV46":"<종료>","tmpV40":"1","tmpV41":"1"}}` (종목 선택 `tmpV72` 를 비우면 시장 전체) |
| 응답 열 | `TMPV1` 날짜, `TMPV2` 종목명(시장 전체 = `전체`), `TMPV3` 체결(주수), `TMPV4` 상환(주수), `TMPV5` 잔고 주수, `TMPV6` 잔고 금액 |
| 단위 | 주수는 주(`tmpV41=1`), 금액은 원(`tmpV40=1`). 각주: 잔고금액은 잔고주수에 해당일 종가를 곱한 금액 |
| 가장 이른 날짜 | 2008-10-20 (각주 「2008년 10월 20일부터」) |
| 날짜 기준 | 최신 날짜는 조회일(당일 값이 있을 수 있다). 2021-04-01 부터 제출 기준이 일부 바뀌었다는 각주가 있다 |
| 평문 요청 결과 | 메타·행 데이터 모두 200 JSON |
| 수집 범위 | 시장 전체 합산 행만. 종목별 `대차거래내역`(`STATSCU0100000130`), 참여자별(`…150`), 상위 10종목(`…180`)은 수집하지 않았다 |

### 4.4 공매도 통계

FreeSIS 메뉴(최상위 13개 분류, 노드 152개)에서 `공매도`가 들어간 서비스 이름을 찾지 못했다. 주식 분류의 하위는 증시동향·증시자금·신용공여현황·대차거래 넷뿐이다. **FreeSIS 에는 공매도 통계가 없다**(공매도는 이미 hk 7302 `krx_short_daily`, hk 7347 `kr_krx_short_balance_daily` 가 KRX 에서 받는다).

### 4.5 찾았지만 수집하지 않은 서비스

`STATSCU0100000080`(신용거래 체결주수 추이), `STATSCU0100000130`/`150`/`180`(대차거래 내역·참여자별·상위 10종목)과 일자별 주요 증시 현황·CMA·RP 등 다른 메뉴. 이 작업의 범위 밖이며 같은 요청 형태가 통하는지 확인하지 않았다.

## 5. 수집기

- 코드: `app/services/kofia_freesis/`(client·parse·collector·store·series), 모델 `app/models/kofia_freesis.py`, 마이그레이션 `20261203_hk8200_kofia_freesis`, CLI `scripts/collect_kofia_freesis.py`, 미등록 Dagu 사본 `deploy/dagu/at-kofia-freesis/`.
- 테이블: `kofia_market_funds_daily`, `kofia_credit_balance_daily`, `kofia_securities_lending_daily`. 키는 `trade_date`(공급자 날짜 그대로), 값은 정확한 `Numeric`, NULL 은 `null_reasons` 에 닫힌 사유(`provider_null`, `not_provided`, `unparsable`, `before_provider_coverage`)를 가진다.
- PIT: `first_received_at` 은 그 날짜를 처음 받은 응답의 수신 시각이며 다시 쓰지 않는다. 같은 날짜 재수집은 `ON CONFLICT DO NOTHING` 으로 0행이다. 🔴 한계: 공급자가 이미 저장한 날짜의 값을 나중에 고쳐도(예: 반대매매 체결금액) 이 표는 최초 값을 유지한다. 개정 이력은 이 작업의 범위 밖이다.
- 전체 이력 실측(dry-run, 2026-12-03): 증시자금 7,249행(29요청), 신용공여 7,238행(29요청), 대차거래 4,486행(19요청, 요약 행 38개 건너뜀). 모두 NULL 셀 0개.
- 기존 표와의 관계: hk 6786 의 네이버 예탁금·신용잔고(`kr_market_deposit_credit`, 단위 억원)는 건드리지 않았다. FreeSIS 값은 별도 소스·별도 표이며 두 정의가 같은지는 확인하지 않았다.
- 스케줄은 등록하지 않았다. 점수·전략·주문에 연결하지 않았다.
