# Dagu batch2 제안 복사본

아래 DAG 파일은 **저장소에서 등록되지 않는 복사본**이다. Dagu 호스트에 설치하는 일은 머지 후 설계 세션이 한다. 모든 DAG는 `host: pi` 워커, 배포 이미지 digest, `/root/at-secrets/.env.api`를 사용한다.

## 호스트 복사 순서

1. 기존 TaskIQ `at-scheduler`가 중지되어 있고 `candles.daily.*.sync`, `order_proposal.night_sweep`, `market_valuation_snapshots.kr_scheduled` cron이 실행되지 않는지 확인한다. 아직 실행 중이면 먼저 중지해 TaskIQ와 Dagu가 같은 작업을 겹쳐 실행하지 않게 한다.
2. 확인 후에만 해당 DAG를 Dagu 호스트에 복사하고 검증한다. 이 저장소/PR은 복사나 등록을 수행하지 않는다.

| DAG | 스케줄 (KST) | 스케줄 (UTC) | 진입점 |
|---|---|---|---|
| `at-batch2-daily-candles-kr` | 월–금 16:30 | 월–금 07:30 | `scripts.sync_daily_candles --market kr` |
| `at-batch2-daily-candles-us` | 기존 Python writer 사본, 새 구성에서 비활성 | 기존 Python writer 사본, 새 구성에서 비활성 | `scripts.sync_daily_candles --market us` |
| `at-batch2-daily-indicators-us` | 화–토 07:30 시작 | 월–금 22:30 시작 | Fillwire US 일봉 child run 후 `scripts.refresh_us_daily_indicators` |
| `at-batch2-daily-candles-crypto` | 매일 09:00 | 매일 00:00 | `scripts.sync_daily_candles --market crypto` |
| `at-batch2-order-proposal-night-sweep` | 월–금 16:30 및 07:00 | 월–금 07:30 및 일–목 22:00 | `scripts.order_proposal_night_sweep` |
| `at-batch2-kr-valuation` | 월–금 16:30 | 월–금 07:30 | `scripts.build_market_valuation_snapshots --market kr --all --skip-non-session --commit-from-settings` |

`at-batch2-kr-valuation`은 XKRX 비거래일이면 `{"status": "skipped_holiday"}`를 출력하고 성공 코드로 끝나며 빌드를 하지 않는다. 커밋 여부는 컨테이너 안의 `MARKET_VALUATION_SNAPSHOTS_COMMIT_ENABLED`(설정 `market_valuation_snapshots_commit_enabled`)가 정한다. 값이 거짓이면 dry-run으로 끝난다. 커밋 시 기존 coverage guard(`--commit`과 같은 경로)가 적용되며, 부분 빌드는 종료 코드 2로 차단된다.

일봉 스크립트는 `--market kr|us|crypto`를 받고 job 결과를 JSON으로 출력한다. `run_daily_candles_sync`에는 날짜나 lookback 인자가 없어 `--date`/별도 backfill 옵션은 제공하지 않는다. 2026-11-18 보충 여부는 job 자체 lookback 범위에 따른다.

야간 스윕은 기존 `ORDER_PROPOSAL_NIGHT_SWEEP_SCHEDULE_ENABLED`와 `ORDER_PROPOSAL_NIGHT_SWEEP_ENABLED`가 모두 켜져야 실행된다. 어느 하나라도 꺼져 있으면 `{"status": "skipped"}`를 출력하고 성공 코드로 끝난다. 기존 body gate는 그대로이며, 새 flag는 추가하지 않는다. Per-rung inference 실패는 JSON 결과에 포함되고 non-zero 종료 코드가 된다.

`at-batch2-daily-indicators-us`는 평일 22:30 UTC(화–토 07:30 KST)에 시작한다. `dag.run` child step이 `fillwire-daily-candles-us` 성공을 기다린 뒤 지표 step을 실행하므로 고정 시각 추정에 의존하지 않는다. child와 지표 실행은 XNYS 정규장 마감 뒤이며 KRX 정규장 시작 전에 끝나도록 확인해야 한다. 지표 CLI는 최신 정산 XNYS 세션 하나만 처리하고, 100개 심볼씩 별도 커밋하며 묶음 사이 1초 쉰다. `max_active_runs: 1`은 orchestration 전체를 직렬화한다.

설계 세션은 Dagu에 이 orchestration DAG를 등록하고, 기존 `fillwire-daily-candles-us` DAG를 같은 이름의 scheduleless child로 제공한다(독립 cron은 제거해 중복 fillwire 실행을 막는다). 또한 기존 TaskIQ 및 `at-batch2-daily-candles-us` Python sync 스케줄을 비활성화해 Python sync와 fillwire가 동시에 US 일봉을 쓰지 않도록 한다. 복사본의 세션 가드는 두 거래소 달력에서 정규장이 열려 있거나 상태를 판별할 수 없으면 지표 쓰기를 거부한다. 등록·스케줄 변경은 이 PR이나 저장소가 수행하지 않는다.
