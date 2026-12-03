# KR swing 200d breakout replay (hk 8230): exploration 2015-2022

Experiment-Manifest-Sha256: 25f84e67b5e3ccf872d4545003d4b031c02337103c3f3274469a9013b2030e68
Experiment-Test-Look: no

## 요약 (한국어)

한 가지 가격 규칙(200일 신고가 돌파 + 상향 정배열 + 거래대금 하한)을 PIT 패널에서 다음 시가 진입으로 재생한 탐색(2015-2022) 결과다. 비교군은 B(돌파만)와 C(동수 상대강도×거래대금 순위)다. 판정(verdict)이 아니며, 2023-2024는 별도 진단 보고서, 2025+ 봉인 구간은 읽지 않았다. OHLC 기반(목표·손절·MFE/MAE) 결과는 corpus 경고 때문에 종가 기준 결과와 분리해 보고한다.

INTERIM — no verdict. The verdict comes from the forward record (hk 8231), not from this replay.

- code at the run: `32460eaab0d56c2afaf6860af4c5505ebf737516 (tree clean: True)`

## Data, rule and handling statements

- data: kr-corpus-v1 main scope via the causal export `kr_daily_causal.v1.parquet` sha256 `8c52275fa01f4e0540aeb4959bd217efd5d184cf135731748753b282c3e74859`, export manifest sha256 `b92840df072bb947ef678b07a5f3c2ee82851e746639aa92f34d063dd8cfffea`; the sealed holdout 2025-01..2026-07 is not read (the kr-corpus holdout guard runs before every read and raises).
- rule `kr-swing-200d-v1`: confirmed close > highest high of the prior 200 sessions (at least 180 known), SMA20 > SMA60 > SMA120 on closes through t (each window needs 90% known closes), and 20-session median traded value >= 3,000,000,000 KRW (known on >= 18 sessions).
- traded value: the export has no exchange-reported 거래대금, so traded value is close x volume (a proxy; a no-trade session counts as 0). The floor is therefore a proxy floor.
- entry: the next regular-session open, never the signal close; unfilled when it opens above signal close x 1.03. Cost 25 bp round trip, once per entered trade.
- delisting: a listing that ends inside the window settles at its last known close (the payout is an assumption, not a recorded amount; counted apart as `delist-settled`). A listing with no next session has no entry.
- halts / no-trade: the export marks them `no_trade` (reference close, no OHLC) and the tradeable-rounding days `invalid_ohlc` (everything unknown). A signal needs a confirmed bar at t; an unknown bar is never filled.
- corporate actions: prices are the corpus's adjusted series (`price_mode=adjusted`); no further adjustment is applied.
- groups: B = breakout only on the same dates; B_floor = breakout + traded-value floor (extra); C = per date as many names as A, by the product of percentile ranks of the 60-session return and the 20-session median traded value among floor-passing confirmed bars.
- no fitted parameter exists: every number is a pre-registered literal. Outcomes never read past a split's last session, so no label window crosses a split boundary (purge/gap).

## Corpus disclosure (research/kr_corpus/README.md, Critical consumer warning)

> OHLC 트리거 로직(스탑·지정가·돌파)은 이 corpus 에서 낙관/비관 어느 쪽으로든 왜곡된다.
>
> The overall backtest-bias risk is MEDIUM.  It is HIGH for OHLC-triggered
> logic, including stop-loss and limit-fill simulation, high/low breakout
> triggers, intraday-range features, and gap features.  The omission is
> directional rather than random.  A close-to-close backtest that bridges a
> missing session can capture less of this effect than OHLC-dependent logic, but
> it must still treat the result as conditional on this limitation.

The breakout signal itself uses highs and the target/stop/MFE/MAE use highs and lows, so the OHLC-triggered section is HIGH risk; the close-to-close section is conditional on the same limitation. Tradeable-rounding sessions (invalid_ohlc) are removed from the corpus; they are 99.99% up-days, so strong closes are missing from both signals and windows. 99.2% of those exclusions are in 2015-2022, so the exploration and diagnostic splits are not comparable on this axis. OHLC-triggered results are not evidence of execution on their own.

## Section 1 — close-to-close and next-open entry

### exploration: signals and next-open entry (signal dates 2015-01-02..2022-12-29, 1969 sessions)

| group | signals | entries | unfilled | unfilled rate | no entry bar | before-entry in-window | listings | dates | mean missing of prior 200 |
|---|---|---|---|---|---|---|---|---|---|
| A | 11362 | 10167 | 1090 | 9.68% | 105 | 0 | 1571 | 1650 | 1.4 |
| B | 28130 | 24781 | 3049 | 10.96% | 300 | 0 | 2376 | 1650 | 1.7 |
| B_floor | 12541 | 11183 | 1238 | 9.97% | 120 | 0 | 1617 | 1650 | 1.4 |
| C | 11362 | 10124 | 1155 | 10.24% | 83 | 0 | 654 | 1650 | 6.3 |

Unfilled = next open above signal close x 1.03; the rate is over signals that have a confirmed next session. `no entry bar` = the next session is a no-trade or invalid_ohlc session, or the listing ended.

### exploration: close-to-close net return, net of 25 bp round trip

| group | horizon | completed n | mean | median | share > 0 | of which delist-settled | in-window (apart) | unknown close |
|---|---|---|---|---|---|---|---|---|
| A | D+1 | 10167 | -0.33% | -0.49% | 42.7% | 0 | 0 | 0 |
| A | D+5 | 10111 | -0.45% | -1.45% | 41.7% | 0 | 9 | 47 |
| A | D+20 | 10090 | -0.22% | -2.75% | 42.1% | 1 | 30 | 47 |
| B | D+1 | 24781 | -0.25% | -0.43% | 43.1% | 0 | 0 | 0 |
| B | D+5 | 24623 | -0.20% | -1.15% | 42.9% | 0 | 14 | 144 |
| B | D+20 | 24604 | 0.53% | -2.25% | 43.2% | 10 | 57 | 120 |
| B_floor | D+1 | 11183 | -0.32% | -0.49% | 42.7% | 0 | 0 | 0 |
| B_floor | D+5 | 11115 | -0.43% | -1.45% | 41.9% | 0 | 9 | 59 |
| B_floor | D+20 | 11102 | -0.20% | -2.82% | 42.0% | 1 | 31 | 50 |
| C | D+1 | 10124 | -0.61% | -0.92% | 40.7% | 0 | 0 | 0 |
| C | D+5 | 10072 | -1.33% | -2.83% | 37.3% | 0 | 9 | 43 |
| C | D+20 | 10049 | -3.48% | -7.45% | 33.7% | 0 | 27 | 48 |

D+k is the close of session t+k; the entry session t+1 is D+1. In-window samples (fewer than 20 sessions left before the split end) are counted apart and never enter the means.

## Section 2 — OHLC-triggered (separate; HIGH corpus risk)

### exploration: OHLC-triggered first touch (target +10% / stop -7% of entry), MFE/MAE

Rates are over entries with a complete 20-session window. Same-bar target and stop is `unresolved` (the corpus has no minute bars). `unknown` = a bar in the window is missing (invalid_ohlc or no-trade) before a touch could be ruled out.

| group | complete windows | target first | stop first | unresolved same-bar | no touch | unknown | MFE mean | MFE median | MAE mean | MAE median | MFE/MAE n |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A | 10136 | 35.68% | 51.02% | 1.67% | 9.20% | 2.43% | 16.49% | 9.99% | -12.91% | -10.41% | 9313 |
| B | 24714 | 35.95% | 48.77% | 1.69% | 10.62% | 2.97% | 16.96% | 10.21% | -12.29% | -9.94% | 22537 |
| B_floor | 11151 | 35.74% | 50.88% | 1.69% | 9.15% | 2.55% | 16.60% | 10.00% | -12.90% | -10.36% | 10231 |
| C | 10097 | 35.59% | 59.92% | 1.37% | 1.67% | 1.45% | 19.96% | 11.75% | -17.84% | -16.32% | 9271 |

In-window entries (window still open at the split end; touches so far, apart):

| group | entries | target | stop | unresolved | unknown | pending |
|---|---|---|---|---|---|---|
| A | 30 | 3 | 8 | 0 | 0 | 19 |
| B | 57 | 6 | 18 | 4 | 0 | 29 |
| B_floor | 31 | 3 | 8 | 1 | 0 | 19 |
| C | 27 | 4 | 18 | 0 | 0 | 5 |

Ended entries (the listing was delisted inside the window and the end was knowable by the window's end or the split cutoff; apart):

| group | entries | target | stop | unresolved | unknown | no touch |
|---|---|---|---|---|---|---|
| A | 1 | 0 | 0 | 0 | 1 | 0 |
| B | 10 | 1 | 2 | 0 | 7 | 0 |
| B_floor | 1 | 0 | 0 | 0 | 1 | 0 |
| C | 0 | 0 | 0 | 0 | 0 | 0 |

## Limits

- Signals cluster in time (a breakout day lifts many names); n is not an independent-sample count and no significance test is claimed.
- Group C can overlap A; the overlap is not removed.
- 2023-2024 diagnostic counts are in `hk-8230-kr-swing-200d-diagnostic-r2.md` (two looks spent, k=2). The first diagnostic report `hk-8230-kr-swing-200d-diagnostic.md` is frozen by its registered look and is superseded: it computed group B on every breakout date instead of A's dates, so its B and B_floor rows are wrong.
