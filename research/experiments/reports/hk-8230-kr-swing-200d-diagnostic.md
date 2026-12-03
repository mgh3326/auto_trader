# KR swing 200d breakout replay (hk 8230): diagnostic 2023-2024

Experiment-Manifest-Sha256: 25f84e67b5e3ccf872d4545003d4b031c02337103c3f3274469a9013b2030e68
Experiment-Test-Look: yes

## 요약 (한국어)

2023-2024 진단 읽기(이미 ROB-1441 감사에서 노출된 구간, 봉인 시험이 아님)다. 탐색 보고서와 같은 규칙·표를 그대로 적용했고 판정이 아니다. 이 읽기는 look 1회로 센다.

INTERIM — no verdict. 2023-2024 was already exposed (ROB-1441 audit); this is a diagnostic read, not a sealed test. Method, handling and disclosure are those of `hk-8230-kr-swing-200d.md`.

- code at the run: `61258b1a0b176034a2b9317f9a42c042cdc62cd0 (tree clean: True)`
- data: parquet sha256 `8c52275fa01f4e0540aeb4959bd217efd5d184cf135731748753b282c3e74859`, export manifest sha256 `b92840df072bb947ef678b07a5f3c2ee82851e746639aa92f34d063dd8cfffea`; sessions through 2024-12-31 only.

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

### diagnostic: signals and next-open entry (signal dates 2023-01-02..2024-12-30, 489 sessions)

| group | signals | entries | unfilled | unfilled rate | no entry bar | before-entry in-window | listings | dates | mean missing of prior 200 |
|---|---|---|---|---|---|---|---|---|---|
| A | 3423 | 3048 | 356 | 10.46% | 16 | 3 | 716 | 468 | 0.2 |
| B | 8010 | 7105 | 852 | 10.71% | 49 | 4 | 1601 | 488 | 0.3 |
| B_floor | 3854 | 3431 | 401 | 10.46% | 19 | 3 | 767 | 474 | 0.2 |
| C | 3423 | 3082 | 329 | 9.65% | 9 | 3 | 225 | 468 | 4.0 |

Unfilled = next open above signal close x 1.03; the rate is over signals that have a confirmed next session. `no entry bar` = the next session is a no-trade or invalid_ohlc session, or the listing ended.

### diagnostic: close-to-close net return, net of 25 bp round trip

| group | horizon | completed n | mean | median | share > 0 | of which delist-settled | in-window (apart) | unknown close |
|---|---|---|---|---|---|---|---|---|
| A | D+1 | 3048 | -0.61% | -0.77% | 40.6% | 0 | 0 | 0 |
| A | D+5 | 3036 | -0.57% | -1.46% | 42.0% | 0 | 12 | 0 |
| A | D+20 | 2994 | -0.17% | -3.63% | 40.1% | 0 | 53 | 1 |
| B | D+1 | 7105 | -0.48% | -0.61% | 40.8% | 0 | 0 | 0 |
| B | D+5 | 7072 | -0.51% | -1.32% | 41.4% | 0 | 32 | 1 |
| B | D+20 | 6914 | -0.23% | -3.12% | 39.6% | 3 | 189 | 2 |
| B_floor | D+1 | 3431 | -0.58% | -0.77% | 40.4% | 0 | 0 | 0 |
| B_floor | D+5 | 3418 | -0.56% | -1.45% | 42.0% | 0 | 13 | 0 |
| B_floor | D+20 | 3362 | -0.14% | -3.64% | 40.2% | 0 | 68 | 1 |
| C | D+1 | 3082 | -0.31% | -0.85% | 42.5% | 0 | 0 | 0 |
| C | D+5 | 3069 | 0.05% | -2.10% | 42.4% | 0 | 12 | 1 |
| C | D+20 | 3020 | -0.01% | -5.52% | 40.0% | 0 | 60 | 2 |

D+k is the close of session t+k; the entry session t+1 is D+1. In-window samples (fewer than 20 sessions left before the split end) are counted apart and never enter the means.

## Section 2 — OHLC-triggered (separate; HIGH corpus risk)

### diagnostic: OHLC-triggered first touch (target +10% / stop -7% of entry), MFE/MAE

Rates are over entries with a complete 20-session window. Same-bar target and stop is `unresolved` (the corpus has no minute bars). `unknown` = a bar in the window is missing (invalid_ohlc or no-trade) before a touch could be ruled out.

| group | complete windows | target first | stop first | unresolved same-bar | no touch | unknown | MFE mean | MFE median | MAE mean | MAE median | MFE/MAE n |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A | 2995 | 36.16% | 55.83% | 1.37% | 6.61% | 0.03% | 18.68% | 10.96% | -14.00% | -11.57% | 2959 |
| B | 6913 | 33.24% | 52.18% | 1.32% | 12.54% | 0.72% | 16.85% | 9.33% | -13.04% | -10.48% | 6775 |
| B_floor | 3363 | 36.25% | 55.31% | 1.25% | 7.17% | 0.03% | 18.67% | 10.82% | -13.93% | -11.56% | 3325 |
| C | 3022 | 38.15% | 60.26% | 0.93% | 0.46% | 0.20% | 25.24% | 14.90% | -17.31% | -15.99% | 2953 |

In-window entries (window not complete by the split end; touches so far, apart):

| group | entries | target | stop | unresolved | unknown | pending | ended (delisted) no touch |
|---|---|---|---|---|---|---|---|
| A | 53 | 8 | 29 | 1 | 0 | 15 | 0 |
| B | 192 | 38 | 93 | 12 | 0 | 47 | 2 |
| B_floor | 68 | 10 | 36 | 2 | 0 | 20 | 0 |
| C | 60 | 23 | 27 | 0 | 0 | 10 | 0 |
