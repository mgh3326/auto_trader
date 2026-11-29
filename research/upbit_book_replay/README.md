# upbit-book-replay-v1 (hk 6024)

녹화된 Upbit 호가·체결로 주문 방식(테이커 vs 최우선 대기 vs 스프레드 안쪽 vs 대기 후 전환)을 크기별로 재생해 체결률·가격 개선·미체결 비용·
체결 후 마크아웃을 비교한다. 규칙·판정식은 `PREREG.md`, 사전등록은 registry 의 `HK-6024`. 연구 전용이다: 녹화 파일을 읽기만 하고
주문·브로커·DB·네트워크·스케줄러가 없다.

| 파일 | 내용 |
|---|---|
| `records.py` | **동결**: fillwire Upbit 녹화 파일 읽기(`.jsonl`·`.jsonl.gz`), 빠진 날은 단절로 |
| `replay.py` | **동결**: 결정 격자·네 전략·체결 규칙(테이커·관통·큐) |
| `metrics.py` | **동결**: 에피소드 지표·짝 비교·군집 부트스트랩·판정 |
| `ticks.py` | **동결**: Upbit 원화 호가 단위표(런타임 표와 같음을 시험이 고정) |
| `cli.py` | **동결**: `explore`(탐색 창, 열람 아님)·`test`(시험 창 한 번, registry 열람 k = 1 확인) |

## 데이터는 어디에 있나

DB 가 아니라 pi 의 fillwire 녹화 파일이다(`fillwire-upbit` 서비스, hk 6024 댓글 31017):

```
/var/lib/fillwire-rec/recordings/upbit/<UTC 날짜>/<마켓>.jsonl      # 오늘(기록 중)
/var/lib/fillwire-rec/recordings/upbit/<UTC 날짜>/<마켓>.jsonl.gz   # 닫힌 날
```

녹화기 코드: fillwire `internal/upbit/reader.go`(공개 웹소켓 `orderbook` 15단계 + `trade`, 최대 20 마켓, 단절은 `gap`).
auto_trader 쪽에는 호가를 저장하는 테이블이 없다.

## 디자인 세션 실행 명령 (읽기 전용)

탐색 창(2026-11-17 ~ 11-23 UTC)은 닫힌 `.jsonl.gz` 만 읽는다. 명령은 파일을 읽기만 하며 녹화 루트 아래에 쓰지 않고, 출력은 레포와 녹화 루트
밖이어야 한다(아니면 종료 코드 2). 녹화 파일의 소유자·권한을 바꾸지 않는다. 이 PR 이 머지된 커밋의 auto_trader 체크아웃에서 실행한다.

A) pi 에서 바로:

```bash
REC=/var/lib/fillwire-rec/recordings
OUT=$HOME/herdr-artifacts/upbit-book-replay-6024/explore-$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$OUT"
uv run python -m research.upbit_book_replay.cli explore --rec-root "$REC" --out "$OUT" 2> "$OUT/run.log"
```

B) 닫힌 파일만 복사해서 다른 호스트에서(복사는 pi 에서 읽기만 한다):

```bash
mkdir -p ~/private/fillwire-upbit-copy/upbit
for d in 2026-11-16 2026-11-17 2026-11-18 2026-11-19 2026-11-20 2026-11-21 2026-11-22 2026-11-23 2026-11-24; do
  rsync -a --include='KRW-BTC.jsonl.gz' --include='KRW-ETH.jsonl.gz' --include='KRW-SOL.jsonl.gz' \
        --include='KRW-XRP.jsonl.gz' --include='KRW-USDT.jsonl.gz' --exclude='*' \
        pi:/var/lib/fillwire-rec/recordings/upbit/$d/ ~/private/fillwire-upbit-copy/upbit/$d/
done
uv run python -m research.upbit_book_replay.cli explore --rec-root ~/private/fillwire-upbit-copy --out "$OUT"
```

(전날과 다음 날 파일은 첫 결정의 호가와 마지막 마크아웃에만 쓴다.) 소요 시간: 합성 하루(레코드 약 60만 줄)가 데스크톱에서 마켓-일당 약 27초, 메모리 약 90MB 였다. 9일 × 5 마켓이면 데스크톱 약 20분이고 pi 는 몇 배 느릴 수 있다(실제 BTC 의 레코드 수는 아직 모른다). 한 마켓씩 나눠 돌리려면 `--markets KRW-BTC` 처럼 주고 출력 디렉터리를 따로 쓴다.

출력: `input_manifest.json`(읽은 파일·크기·sha256), `decisions.csv.gz`(τ 별 유효·사유), `episodes.csv.gz`(에피소드 행, git 밖),
`summary.json`(마켓별 녹화 품질·전략 표·짝 비교 기술 통계, 모두 `descriptive_only`). 집계만 `research/experiments/reports/` 의
보고서로 올리고 `Experiment-Test-Look` 표지는 `no` 다.

시험 창은 2026-12-15 01:00Z 이후 registry 에 열람을 추가하고 `k` 를 올린 커밋 뒤에 한 번만:

```bash
uv run python -m research.upbit_book_replay.cli test --rec-root "$REC" --out "$OUT_TEST" --confirm-test-look
```

## 시험

```bash
AUTO_TRADER_TEST_DATABASE_URL='postgresql+asyncpg://postgres:postgres@127.0.0.1:1/test_db' \
  uv run pytest tests/research/upbit_book_replay -q -m "not integration"
```

픽스처는 전부 합성이다. `tests/fixtures/upbit_book_replay/execsim.golden.jsonl` 은 같은 합성 녹화에 fillwire `cmd/execsim -venue upbit`
(커밋 8359ec8)을 돌린 출력이며, 대조 모드(`execsim_parity=True`)의 `taker_now` 가 그 `through` 체결과 같아야 한다.
