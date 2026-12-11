# pi CPU 부하 점검과 데스크톱 이동 계획 (hk 8678)

작성: 2026-12-11 KST, 기준 커밋 origin/main `add69706b`(hk 8674 반영 후).
범위: 문서 한 개. 이동·Dagu 편집·타이머·컨테이너·DB 쓰기는 하지 않았다. 모든 수치는 아래 「측정 조건」의 명령과 시각에서 나왔다.

## 요약

- 2026-12-11 11:15–11:22 KST 기준 pi(4 vCPU, RAM 8 GB, swap 512 MB)의 loadavg는 2.8에서 6.0 사이이고, swap은 509/512 MB를 쓰고 있다(가용 메모리는 약 2.8 GB). 5분 경계에서 컨테이너 여러 개가 동시에 CPU 50% 안팎을 쓰고, 경계 밖에서는 CPU 유휴가 58–95%다.
- Dagu 기록(12-04 00:00 ~ 12-10 24:00 KST)은 전체 45,475건 중 pi 20,926건이다. 12-10 pi 잔여 부하는 1,652건, 148,571 벽시계 초(wall-s)다. 이 중 세 잡(`at-session-minutes-us` 42,356 · `at-toss-fill-poll` 23,303 · `at-session-minutes-kr` 19,116)이 84,775초로 57%를 차지한다.
- **이미 이동됨**: 선택자 `host: desktop`인 DAG가 50개이고, 12-10에 desktop 쪽 실행이 2,146건(73,973 wall-s)이다. `at-upbit-1m`(12-09 15:29 이동, 12-10 desktop 1,061건), `at-crypto-notices`, `at-kr-news-timing`, `at-naver-disclosures`, `at-rsi-5m`, `at-upbit-intraday-shadow`, `at-upbit-squeeze-shadow`, `at-upbit-exec-candidates`는 12-04에 이동됐다.
- **다음 이동 1순위**: `at-session-minutes-us`와 `at-session-minutes-kr`. 두 잡은 12-10 pi 부하의 41%(61,472 wall-s)이며 DB 쓰기를 하고 KIS 읽기를 한다. 전제는 (a) 데스크톱의 KIS 키와 DB DSN 확인, (b) 데스크톱이 pi Redis의 KIS 페이싱 플래그(hk 7436)를 볼 수 있는지 확인 — 둘 다 미확인이다.
- **이동하면 안 되는 것**: 브로커 세션(`at-toss-fill-poll`, `at-batch2-execution-ledger-reconcile`, `at-terminal-reconcile`, 실계좌 파일럿 P2/P4/P6), pi 로컬 파일을 읽는 잡(`at-toss-ai-signals`), pi 로컬 백업·헬스 체크.
- **이동 전에 고칠 것**: `at-us-intraday-movers`(7일 성공률 2%), `at-naver-research`(pi 145/145 실패), `at-session-minutes-us`(7일 실패율 18%). 실패하는 잡을 옮기면 실패 비용만 옮겨진다.
- **미확정**: 잡별 CPU 초(벽시계와 다름, 측정 샘플 2회뿐), 데스크톱 용량(`ssh desktop` 별칭이 없다), 데스크톱→pi DB의 직접 도달 확인, pi DB 테이블별 쓰기량. 각 항목에 확인 명령을 적었다(§5).

## 0. 측정 조건과 한계

- **pi 실시간 샘플**: `ssh pi`(읽기 전용) — `date -Is`, `/proc/loadavg`, `uptime`, `vmstat 5 3`, `top -b -n1`, `sudo docker ps`, `sudo docker stats --no-stream`, `sudo docker inspect`(Cmd만), `systemctl list-timers`, `systemctl list-units`.
- **Dagu 실행 기록은 pi에 없다.** pi의 `dagu-worker.service`(id `pi`, `coordinator: 100.70.58.72:50055`, `max_active_runs: 6`)는 코디네이터(OCI, `ssh oci`)에 붙는다. pi의 `/root/.local/share/dagu/data`에는 `contexts`·`auth`뿐이다. OCI 쪽 `~/.local/share/dagu/data/dag-runs/<dag>/dag-runs/YYYY/MM/DD/*/status.jsonl`의 마지막 줄을 읽는 표준 라이브러리 스크립트로 집계했다(읽기 전용, 파일 쓰기 없음). `dagu history` CLI는 OCI의 `config.yaml`에 basic auth가 불완전해서(`basic auth requires both username and password`) 쓰지 않았다. 설정은 건드리지 않았다.
- **`desktop` 별칭이 없다.** `~/.ssh/config`에는 `pi`·`oci`·`m1b`·`robin3326`만 있다. `m1b`와 `robin3326`은 모두 `mbp-server`(macOS x86_64, 16 CPU, 32 GB, Docker 없음)로 응답했다. Dagu 기록의 `workerId: desktop`은 `/home/mgh3326/at-secrets/`와 `/home/mgh3326/at-run/`을 쓰는 Linux 호스트를 가리키는데, 이 호스트는 접속하지 못했다. 데스크톱의 용량과 Docker 상태는 **미확인**이다.
- **벽시계 vs CPU**: 모든 "wall-s"는 Dagu 시작~종료 차이다. 잡 내부 대기(네트워크·DB·sleep)가 포함된다. CPU 초는 샘플 2회(11:15:05, 11:22:29 KST)만 있어 추정하지 않는다. 이상치 한 건(`at-candidate-scoring-follower` 53,197 s, 종료 시각이 오래된 기록)은 집계에서 3시간을 넘는 실행으로 제외했다.
- 집계 기준일: 날짜는 KST 시작 시각 기준이다. 12-04는 이동 전 날, 12-10은 이동 후 날이다.

## 1. pi 스냅샷 (2026-12-11 KST)

| 시각(KST) | 명령 | 결과 |
|---|---|---|
| 11:14:49 | `uptime`(ssh pi) | load 2.77 / 5.76 / 7.23, 4 vCPU |
| 11:15:05 | `sudo docker stats --no-stream` | 아래 표 |
| 11:15:19 | `vmstat 5 3` | us 20→19→3%, sy 2→2→1%, id 58→78→95%, wa 20→2→1% |
| 11:19:25 | `top -b -n1` | load 6.04 / 6.11 / 7.02, Mem 8063 MB 중 가용 2819 MB, Swap 512 MB 중 509 MB 사용 |
| 11:22:29 | `sudo docker stats --no-stream`(2차) | 대부분 idle. 새 Dagu 컨테이너 `jolly_heisenberg` 12% |

11:15 샘플의 컨테이너는 Dagu가 `docker run --rm`으로 띄운 **이름이 임의로 붙은 컨테이너**다. `docker inspect`의 Cmd로 잡을 식별했다.

| 컨테이너(11:15) | CPU% | RAM | Cmd(모듈) | 잡 |
|---|---|---|---|---|
| optimistic_booth | 58.4 | 71 MiB | `reconcile_execution_ledger --broker kis --markets us --commit` | at-batch2-execution-ledger-reconcile |
| stupefied_thompson | 52.1 | 72 MiB | 〃 `--markets kr --commit` | 〃 |
| exciting_clarke | 56.6 | 62 MiB | 〃 `--broker upbit --commit` | 〃 |
| busy_franklin | 44.1 | 25 MiB | `collect_session_minutes --market kr` | at-session-minutes-kr |
| ecstatic_sanderson | 54.9 | 26 MiB | `binance_usdm_live_pilot run-once --confirm` | at-pilot-live-p4-15m |
| dazzling_mendeleev | 0.0 | 198 MiB | `kis_us_daymarket_pilot run-once --symbol SMH --confirm`(시작 10:01 KST) | at-pilot-live-p6 |

상시 컨테이너(11:15): `at-pg`(DB, 11.2% CPU, 1.27 GiB, 누적 블록 IO 101 GB 읽기/42.9 GB 쓰기), `at-redis`(527 MB), `shiftgate-at-api-green`(414 MB), `shiftgate-at-mcp-green`(202 MB), `at-lpm-kr`·`at-lpm-binance`·`at-lpm-us2`(170–232 MB), `fillwire-*`(17–31 MB), `factortrail`(19 MB), `gatewayd`·`broker-edge`(14–19 MB). 타이머는 `pi-link-guard`·`pi-heartbeat`·`ft-board-follow`·`at-follow`·`protected-p-lever`·`broker-edge-canary`·`dpkg-db-backup`·`logrotate`·`apt-daily`·`broker-edge-backup`·`man-db`·`e2scrub_all`·`fstrim`이다(`list-timers --all`, 15개). Dagu 잡 스케줄은 타이머가 아니라 코디네이터의 cron이다.

**관찰**: `dazzling_mendeleev`(p6 SMH)는 10:01 KST에 시작해 11:15에도 실행 중이며 CPU 0%, 과거 중앙값 9,005 s다(2.5시간 근처). 실계좌 러너이므로 건드리지 않는다. 타임아웃 설정이 실제로 끊는지는 §5에 적었다.

## 2. 잡별 측정: 12-10 pi 잔여 부하 (이동 후 기준)

12-10 한 날의 pi 실행만 집계했다(`2026-12-10`, KST 시작 기준). `성공%` = 상태 4 비율. DB 쓰기는 명령 인자(`--commit`)와 모듈 내 기본값으로 판정했다.

| 순위 | DAG (코디네이터 파일) | 12-10 pi 건수 | 12-10 pi wall-s | 중앙값 s | 성공% | 스케줄(KST) | DB 쓰기 | 근거·판정 |
|---|---|---|---|---|---|---|---|---|
| 1 | at-session-minutes-us | 281 | 42,356 | 135 | 69 | ET 평일 04–19시 2-59/5분, ET 20–23시 0-5 일–금 | 예(기본값, `--dry-run` 없음) | 이동 1순위 |
| 2 | at-toss-fill-poll | 248 | 23,303 | 29 | 95 | KST 월 09–23시, 화–금 매시 4-59/5분 | 예(`--commit`) | 브로커 세션 — 보류 |
| 3 | at-session-minutes-kr | 141 | 19,116 | 114 | 80 | 평일 08:00–19:55 */5, 20:00–20:10 | 예(기본값) | 이동 2순위 |
| 4 | at-pilot-live-p6 | 1 | 9,000 | 9,005 | 0 | 평일 10:01 KST | 아니오(run-once --confirm) | 실계좌 파일럿 — 보류 |
| 5 | at-pilot-live-p4-15m | 95 | 8,232 | 29 | 95 | 15분 간격(타임존 미지정, 코디네이터 기본값) | 예(라이브 저널) | 실계좌 파일럿 — 보류 |
| 6 | at-toss-ai-signals | 96 | 7,786 | 22 | 99 | 매시 7·22·37·52분 | 예(`--commit`) | pi 로컬 캡처 디렉터리 입력 — 보류 |
| 7 | at-upbit-exec-candidates-15m | 95 | 6,814 | 24 | 94 | 매시 7·22·37·52분 | 예(스냅샷 저장) | 이동 3순위 |
| 8 | at-batch2-execution-ledger-reconcile | 48 | 6,687 | 36 | 100 | 15·45분 UTC | 예(게이트 on 시) | 브로커 읽기+원장 — 보류 |
| 9 | at-perp-xvenue-snapshot | 24 | 3,855 | 42 | 88 | 매시 5분 | 확인 필요 | 이동 4순위(서명 엔드포인트 여부 확인) |
| 10 | at-candidate-scoring-crypto | 12 | 3,059 | 100 | 83 | 2시간 17분 | 예(`--commit`) | 브로커 잔고 읽기 포함 — 분리 후 검토 |
| 11 | at-toss-rankings-capture | 76 | 2,844 | 12 | 82 | */10 08–20시 | 아니오(캡처 파일) | Toss 공개 랭킹 — 망 허용 확인 후 검토 |
| 12 | at-pg-backup | 1 | 2,259 | 2,259 | 100 | 매일 04:30 KST | 아니오 | pi 로컬 — 보류 |
| 13 | at-pi-node-alive | 285 | 2,095 | 2 | 100 | */5 | 아니오 | pi 헬스 — 보류 |
| 14 | fillwire-daily-candles-us | 1 | 1,819 | 1,819 | 0 | 평일 22:30 UTC | 예 | 실패 — 먼저 고침 |
| 15 | fillwire-daily-candles-kr | 2 | 1,814 | 1,092 | 50 | 평일 16:50, 화–토 07:30 | 예 | 실패 빈도 높음 — 먼저 고침 |
| 16 | at-candidate-scoring-us | 4 | 1,554 | 307 | 50 | ET 평일 07:13, 09:43·12:43·15:43 | 예(`--commit`) | 브로커 잔고 포함 — 분리 후 검토 |
| 17 | at-terminal-reconcile | 2 | 1,442 | 1,033 | 100 | 01:40·11:40 UTC | 예(게이트) | 브로커 — 보류 |
| 18 | at-candidate-scoring-kr | 6 | 1,305 | 211 | 83 | 평일 07:52, 09:33 등 | 예(`--commit`) | 브로커 잔고 포함 — 분리 후 검토 |
| 19 | at-naver-capture-breadth | 143 | 1,269 | 4 | 100 | 평일 08–19시 */5 | 예 | 이동 5순위(건수 많음) |
| 20 | data-plane-crypto | 1 | 268 | 268 | 0 | 코디네이터 cron | 아니오(수집 파티션) | 12-10 1건 실패 — 먼저 원인 확인. data-plane-kr/us는 12-10 기록 없음(7일 기준 4–5건, 중앙값 수천 초) |

12-10 pi 합계: 148,571 wall-s, 1,652건. 상위 3개 = 84,775(57%), 상위 3개 중 이동 후보 2개 = 61,472(41%).

**이미 데스크톱으로 옮겨진 잡**(코디네이터 DAG 파일의 `worker_selector: host: desktop`과 `Moved to desktop` 주석, 50개):
- 12-04 이동(첫 desktop 실행이 12-04 11:01–11:35 KST 사이): `at-crypto-notices`, `at-kr-news-timing`, `at-naver-disclosures`, `at-rsi-5m`, `at-upbit-intraday-shadow`, `at-upbit-squeeze-shadow`, `at-upbit-exec-candidates`.
- 12-09 이동: `at-upbit-1m`(12-09 15:29, 12-10 desktop 1,061건, 성공 98.5%), `at-futures-minutes-day`(15:28–15:33), `at-level-plans-binance`(17:23), `at-kr-trading-flags-intraday`(15:30), `at-economic-calendar-hourly`(20:00), `at-batch1-*`, `at-batch2-*-candles/kr-valuation/upbit-universe`.
- 12-10 이동: `at-intraday-movers`(12-10 09:06), `at-benzinga-calendars-intraday`(12-09 23:00).

이동 후 desktop 쪽 실패율: `at-upbit-1m` 1.5%(pi 0.8%), `at-naver-disclosures` 8.7%(pi 21.1%), `at-upbit-intraday-shadow` 0.2%, `at-kr-news-timing` 0.2%, `at-rsi-5m` 0.2%. 즉 desktop에서 DB 쓰기 잡이 성공하고 있다는 **간접 증거**가 있다. 직접 확인은 §5.

## 3. 피크 구간

**7일 평균(12-04~12-10 중 평일 5일: 12-04, 12-07~12-10. pi 실행의 15분 슬롯별 평균 동시 실행 수, KST)** — 12-04는 이동 전이라 포함된다.

| 구간 | 평균 동시 실행 | 슬롯 최대 |
|---|---|---|
| 08:00–09:40 | 2.52 | 3.30 (09:00) |
| 15:30–16:30 | 1.59 | 2.47 |
| 20:00–20:15 | 1.98 | 1.98 |
| 23:00–24:00 (US 개장 09:30 ET = 23:30 KST) | 1.46 | 1.52 |
| 하루 전체 | 1.89 | 3.49 (04:30) |

**12-10 단독(이동 후, 평일)** — 피크가 요청하신 창에서 저녁으로 옮겨졌다.

| 슬롯(KST) | 평균 동시 실행 | 주요 pi 잡(슬롯 겹침 비율 순) |
|---|---|---|
| 20:30–20:45 | 4.32 | at-candidate-scoring-crypto 1.00, at-session-minutes-us 0.79, at-toss-fill-poll 0.65, at-pilot-live-p4-15m 0.61, at-toss-ai-signals 0.49, at-upbit-exec-candidates-15m 0.37 |
| 22:45–23:00 | 4.03 | at-batch2-execution-ledger-reconcile 1.00, at-session-minutes-us 0.80, at-pilot-live-p4-15m 0.68, at-toss-fill-poll 0.66, at-toss-ai-signals 0.53, at-upbit-exec-candidates-15m 0.33 |
| 19:30–19:45 | 4.00 | (12-10 상위 15분 슬롯, 상세 생략) |

결론: 요청한 세 창(08:00–09:40, 15:30–16:30, 20:00)은 7일 평균에선 바쁘지만, 이동 후 12-10에선 **18:30–21:00과 22:45–23:45 KST**가 가장 바쁘다. 다음 이동은 이 창을 만드는 `session-minutes`와 `toss-fill-poll`·`upbit-exec-candidates-15m`을 중심으로 해야 한다.

## 4. 이동 순위와 변경 방법

변경 방법의 공통 형식(이미 이동된 DAG와 같다, 예: `at-upbit-1m.yaml`): 코디네이터 `~/.config/dagu/dags/<이름>.yaml`에서 `worker_selector:`의 `host: pi`를 `host: desktop`으로 바꾸고, 첫 줄 주석에 결정 참조를 적는다. 롤백은 같은 파일의 선택자를 `host: pi`로 되돌리는 것이다. 다음 스케줄부터 적용되므로 실행 중인 잡은 그대로 끝난다. DAG 파일 편집과 Dagu 재로드는 운영자(설계 세션) 권한이다.

데스크톱 전제(이미 이동된 잡으로 확인된 것): `docker run --rm --init --network host --env-file /home/mgh3326/at-secrets/.env.api "$(cat /home/mgh3326/at-run/deployed-digest)" …`. 즉 데스크톱에는 같은 env 파일과 digest 마커가 있다. **단** 잡이 쓰는 KIS 키와 DB DSN이 그 파일에 있는지는 확인하지 않았다(§5의 키 이름 확인 명령).

| 순위 | 대상 | 12-10 pi 부하 | 변경 | 위험 | 롤백 |
|---|---|---|---|---|---|
| 1 | at-session-minutes-us | 42,356 s / 281건, DB 쓰기 | 선택자 `host: desktop` | (a) KIS 해외 분봉 쿼터를 pi와 같은 키로 쓰면 합산 한도에 닿을 수 있다. (b) 페이싱 플래그 `kis:p2:active`(hk 7436)는 Redis에 있다. 데스크톱이 pi Redis를 보지 못하면 P2 파일럿 중에 페이싱이 안 걸린다. (c) 실패율 18%(7일)라 실패가 옮겨진다. | 선택자를 `host: pi`로 복원, 다음 틱부터 적용 |
| 2 | at-session-minutes-kr | 19,116 s / 141건, DB 쓰기 | 선택자 `host: desktop` | 1순위와 같다(KIS 국내 분봉, P2 페이싱). 실패율 20%. | 〃 |
| 3 | at-upbit-exec-candidates-15m | 6,814 s / 95건, 스냅샷 저장 | 선택자 `host: desktop` | 공개 GET과 DB 스냅샷 쓰기, 같은 프로젝트의 `at-upbit-exec-candidates`(hourly)가 이미 데스크톱에서 성공 중이다. 위험 낮음. | 〃 |
| 4 | at-perp-xvenue-snapshot | 3,855 s / 24건 | 선택자 `host: desktop` | 서명 엔드포인트가 있으면 키가 필요하다. `commit=0`으로 보이지만 모듈 확인 필요(§5). | 〃 |
| 5 | at-naver-capture-breadth, at-naver-capture-flow | 1,269 s / 143건 + 312 s / 26건 | 선택자 `host: desktop` | wall은 작지만 컨테이너 기동이 하루 약 170회다. 공개 Naver, 위험 낮음. | 〃 |
| 6 | at-toss-rankings-capture | 2,844 s / 76건 | 선택자 `host: desktop` | Toss API 자격증명과 망 허용(IP)이 데스크톱에서 통하는지 미확인. | 〃 |
| 7 | at-candidate-scoring-kr/us/crypto | 1,305 + 1,554 + 3,059 s | 선택자 분리 후 이동 | 점수 계산이 DB를 넓게 읽는다(네트워크 지연). 계정 잔고(`account_value_snapshot`, 브로커 읽기)도 같은 DAG 안에 있다. 위험 중간. | 〃 |

**이동하지 않는 것**(근거 포함):
- `at-toss-fill-poll`(23,303 s): Toss 브로커 세션과 체결 조회. 호스트를 바꾸면 Toss 접속 IP가 바뀐다. 허용 IP 목록을 확인하기 전에는 옮기지 않는다.
- `at-pilot-live-p2-*`, `at-pilot-live-p4-15m`, `at-pilot-live-p6`: 실계좌 파일럿. 저널과 kill 스위치를 한 호스트에서 다루는 쪽이 안전하다(추정, 운영 규칙은 AGENTS.md의 "파일럿" 절).
- `at-batch2-execution-ledger-reconcile`, `at-terminal-reconcile`: 브로커 읽기와 원장 쓰기. 게이트(`EXECUTION_LEDGER_COMMIT_ENABLED`)가 켜졌을 때만 쓴다.
- `at-toss-ai-signals`: 컨테이너가 pi의 캡처 디렉터리를 읽기 전용으로 마운트한다. 캡처가 pi에 남는 한 옮기면 입력이 끊긴다.
- `at-pi-node-alive`, `at-pg-backup`, `at-pi-created-gc`, `at-pi-shiftgate-prune`, `gocache-trim-pi`: pi 자신의 상태를 보는 잡이라 pi에 있어야 한다.

**먼저 고칠 것**(옮기기 전에 원인부터):
- `at-us-intraday-movers`: 7일 성공률 2%(pi 98.3% 실패, desktop 99.2% 실패). 12-11 00:58 KST 최신 실패의 stderr에 `us movers Benzinga fetch failed error=HTTPStatusError` 경고가 있었고 `record` 단계가 상태 2로 끝났다. 경고가 실패 원인인지는 확정하지 못했다(§5). 이 잡은 매 5분 실행이라 이동하면 실패 비용만 옮긴다.
- `at-naver-research`: pi에서 145/145 실패(12-04~12-10). 최신 실패 기록의 stderr 파일이 없어 원인을 확정하지 못했다(§5).
- `at-session-minutes-us`: 7일 실패율 18%, 12-10 69%. 실패 원인을 먼저 잡으면 이동 후 실패가 줄어든다.
- `at-toss-ai-signals`: 7일 실패율 56%였지만 12-10 99%라서 최근에 바뀐 것으로 보인다. 원인 확인은 §5.
- `at-level-plan-mock`(7일 실패 32%), `at-level-plan-mock-us`(27%): 실패가 많다. 원인 확인 필요.

**코드·쿼리로 고칠 후보**(이동이 아니라 빈도·구조):
- `at-upbit-1m`(매분 `docker run`, 7,554건): 시작 비용이 실제 작업보다 클 수 있다. 상시 프로세스(fillwire의 Upbit 레코더, `fillwire-upbit.service`)로 옮기는 쪽이 낫다. 이미 데스크톱에 있으므로 우선순위는 낮다.
- `at-toss-fill-poll`(하루 248건, 중앙값 29 s): 폴링을 상시 루프로 바꾸면 컨테이너 기동 비용이 사라진다. Go 재작성 또는 루프 모드가 필요하다.
- `at-naver-capture-breadth`(하루 143건, 중앙값 4 s): 기동 비용이 실제 작업보다 크다. 루프 모드 검토.
- `at-session-minutes-*`: 대상 수를 줄이는 것은 설정 값(`SESSION_MINUTES_MAX_SYMBOLS_*`)의 운영자 결정이다. 이번 문서는 값을 제안하지 않는다.

## 5. 미확정 항목과 확인 명령

| 항목 | 현재 상태 | 확인 명령 |
|---|---|---|
| 잡별 CPU 초 | 벽시계만 있다. 컨테이너 CPU%는 샘플 2회(11:15, 11:22)뿐 | 5분 경계 직전·직후 `ssh pi 'sudo docker stats --no-stream'`을 여러 번 남기고 Dagu 시작·종료와 맞춘다. 또는 실행 중 컨테이너 cgroup `cpu.stat`(root) |
| 데스크톱 용량·Docker | 별칭 없음, 접속 불가 | `ssh <desktop 실제 호스트> 'nproc; free -m; docker stats --no-stream'`. 실제 호스트 이름은 운영자 확인 |
| 데스크톱의 DB 도달 | 간접 증거만(`at-upbit-1m` desktop 98.5% 성공, DB 쓰기) | `ssh <desktop> 'grep -oE "^[A-Z0-9_]+" /home/mgh3326/at-secrets/.env.api'`(키 이름만) 후 데스크톱에서 `SELECT 1` 읽기 |
| 데스크톱의 KIS 키·Redis 공유 | 미확인 | 같은 방식으로 `KIS_`·`REDIS_` 키 이름 확인. Redis가 pi(`at-redis`)라면 데스크톱에서 도달 가능한지 `redis-cli -u`로 확인(값 출력 금지) |
| pi DB 테이블별 쓰기량 | 미확인 | 읽기 전용 SELECT 허용 범위는 브리프에 명시되지 않음 → 운영자 승인 후 `sudo docker exec at-pg psql -p 25432 -d auto_trader -At -c "SELECT relname, n_tup_ins, n_tup_upd FROM pg_stat_user_tables ORDER BY n_tup_ins DESC LIMIT 20"` |
| `dagu history` 실패 원인 | OCI `config.yaml`의 basic auth 불완전 | 운영자가 OCI 설정을 확인(이 작업은 설정을 바꾸지 않음) |
| `at-us-intraday-movers` 실패 원인 | Benzinga `HTTPStatusError` 경고 확인, 종료 원인 미확정 | OCI `~/.local/share/dagu/data/dag-runs/at-us-intraday-movers/dag-runs/2026/12/*/…/status.jsonl`의 `nodes[].stderr`와 로그 파일 전체 |
| `at-naver-research` 실패 원인 | stderr 파일 없음 | 같은 경로의 `status.jsonl`에서 `nodes[].stdout`/`error` 필드 |
| `at-candidate-scoring-follower` 53,197 s | 종료 시각 이상치 | 해당 run의 `status.jsonl`의 `finishedAt`과 `pid` 확인 |
| 실계좌 p6 9,000 s 실행 | 0% CPU, 타임아웃 동작 미확인 | `ssh pi 'sudo docker inspect dazzling_mendeleev --format "{{.State.StartedAt}}"'`와 DAG의 `timeout_sec` 값 |
| 메모리 압박 원인 | swap 509/512 MB, 프로세스별 swap 미확인 | `sudo awk '/VmSwap/' /proc/<pid>/status`를 RSS 상위 프로세스에 |

## 측정 명령과 시각 (인수 기준)

- `ssh pi 'uptime; nproc; free -m; date'` — 11:14:49 KST.
- `ssh pi 'sudo docker ps --format …'`, `sudo docker stats --no-stream --format …`, `sudo docker inspect <name>`(Cmd/StartedAt만) — 11:15:05, 11:15:xx KST.
- `ssh pi 'vmstat 5 3'` — 11:19:15 KST. `top -b -n1 -o %CPU` — 11:19:25 KST.
- `ssh pi 'sudo docker stats --no-stream'`(2차) — 11:22:29 KST.
- `systemctl list-timers --all`, `systemctl list-units --type=service` — 11:15 KST.
- `ssh oci` 에서 `~/.config/dagu/dags/*.yaml`의 `schedule`·`worker_selector`·`host=` 라벨을 grep(값 수정 없음) — 11:23–11:31 KST.
- `ssh oci` 에서 `python3 -`(표준 라이브러리) — 12-04 00:00 ~ 12-10 24:00 KST 시작분의 `status.jsonl` 마지막 줄 45,475건을 읽어 `/private/tmp/claude-501/s/151959595630/scratchpad/runs_7d.json`에 저장(약 15 MB, 저장소 밖). 집계 스크립트는 같은 폴더의 `agg.py`·`placement.py`·`conc.py`.
- 데스크톱 후보 접속: `ssh m1b`·`ssh robin3326`(둘 다 mbp-server 응답) — 11:14:55 KST.

## noticed but not touched

- 실패 잡이 많다: §4 "먼저 고칠 것". 고치지 않았다.
- `at-us-intraday-movers`는 이동 후(desktop)에도 99%가 실패한다. 이동 결정을 원인 확인 뒤로 미룬다.
- OCI 코디네이터의 `dagu` CLI config(basic auth 불완전)은 CLI 조회를 막는다. 설정은 손대지 않았다.
- pi에서 `at-pilot-live-p6`가 9,000 s 근처까지 0% CPU로 머문다. 실계좌 러너라서 확인만 했다.
- pi swap이 거의 찼다(509/512 MB). 원인은 §5의 확인 항목이다.
- 데스크톱 `workerId`의 실제 호스트 이름이 Dagu 기록과 `ssh` 별칭 어디에도 없다. 이 이름이 운영 문서에 정해져 있으면 `~/.ssh/config`에 별칭을 둘 것을 제안한다(운영자 결정).
