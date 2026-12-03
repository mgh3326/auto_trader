# KR 5분봉 RSI 기록 DAG 복사본 (hk 7901)

아래 DAG 파일은 **저장소에서 등록되지 않는 복사본**이다(하드룰 6). 이 PR/저장소는 Dagu 에 복사하거나 등록하지 않는다.
등록은 hk 7901 마이그레이션(`20261202_hk7901_kr_rsi_5m`) 적용 뒤 설계 세션이 한다.

| DAG | 스케줄 | 진입점 |
|---|---|---|
| `at-rsi-5m` | 월–금 08:02–20:12 KST, 5분 간격(분봉 수집기 실행 +2분) | `scripts.record_rsi_5m --date <KST 오늘> --commit` |

- `--symbols`를 주지 않으므로 그 KST 날짜에 `research.kr_candles_1m` 분봉이 저장된 모든 종목을 대상으로 한다.
- `host: pi` 워커, 배포 이미지 digest, `/root/at-secrets/.env.api`를 쓴다(at-session-minutes 와 같은 패턴).
- 쓰기는 `research.kr_rsi_5m`에 `ON CONFLICT DO NOTHING` 삽입뿐이며 첫 저장 관측을 유지한다. UPDATE·DELETE·TRUNCATE는 트리거가 거부한다.
- 결과 JSON 은 관측 전체를 출력하므로 실행 로그가 크다. 실패 시 종료 코드가 0 이 아니라 DAG 실행이 실패로 남는다.
