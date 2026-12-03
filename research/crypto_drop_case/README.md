# Upbit KRW-BTC 하락 사례 (hk 8359)

2026-12-03 06:00부터 2026-12-04 08:00까지(KST)의 저장 관측과 가상 체결을 한 사례로 기록한다. 운영 환경에서 조회 전용 PostgreSQL 접속 문자열을 `DATABASE_URL`로 제공하고, `FILLWIRE_RECORDING_ROOT`에 fillwire 녹화 루트를 지정한 뒤 아래 명령을 레포 루트에서 실행한다.

```sh
uv run python scripts/crypto_drop_case.py --database-url-env DATABASE_URL --recording-root "$FILLWIRE_RECORDING_ROOT" --output "$HOME/athk8359-private/btc-drop-case"
```

예를 들어 `FILLWIRE_RECORDING_ROOT`에는 `upbit/YYYY-MM-DD/KRW-BTC.jsonl.gz`가 들어 있는 녹화 루트 경로를 지정한다. 결과는 `$HOME/athk8359-private/btc-drop-case.md`와 `$HOME/athk8359-private/btc-drop-case.json`에 기록된다. 파일에 계좌 관측과 주문 이력이 있으므로 접근을 제한한다.

점수판 및 레벨에 직접 연결된 주문 식별자가 없는 경우 `no order`로 표시한다. 주문 제안은 저장된 rung 식별자 또는 원장의 correlation ID가 일치할 때 연결한다. 공지는 BTC 태그와 종목 미지정 Upbit 공지를 포함한다. 변경 가능한 원장의 상태는 조회 시점 기준이며 각 행의 원래 시각 필드를 함께 기록한다.

ETH·SOL·XRP에는 BTC의 트리거 시각 네 개를 공통 기준으로 적용하고 각 종목의 해당 봉과 종가로 확인한다. 축소율은 각 시점 잔여 수량 기준이며 복원 수량은 두 축소의 합이다. 1 KRW 초기 명목액으로 정규화한 분석이다. 가상 체결의 수수료와 호가 소진 비용을 반영한 손익은 전략의 모든 다리를 검증한 경우에만 표시한다. 미검증 전략에서 계산 가능한 시가 기준 손익은 별도 필드에 나타난다.

출력 디렉터리는 실행 사용자만 접근할 수 있어야 한다. 디렉터리가 없으면 생성한다.
