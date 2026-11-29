# hk 7339 US ETF tactical allocation replication — test window

Experiment-Manifest-Sha256: 3f91c2fa7927001bec9a50258976f420251f85cc2c28db8dd718f9ecdec34079
Experiment-Test-Look: yes

Window 2021-01-04 to 2024-12-31 (requested 2021-01-01 to 2024-12-31). Costs are 30 bp and 10 bp per traded notional.

| Strategy | CAGR 30 bp | CAGR 10 bp | Max drawdown 30 bp | Worst calendar year 30 bp | Turnover per year 30 bp (sum of \|dw\|) |
|---|---|---|---|---|---|
| HAA balanced | 6.61% | 7.90% | -11.67% | 2024 -2.11% (partial) | 5.83 |
| HAA simple | 13.68% | 14.65% | -9.73% | 2022 0.34% | 4.09 |
| BAA-G12 | 2.28% | 4.48% | -15.94% | 2022 -0.03% | 10.56 |
| DAA | -3.11% | -0.56% | -24.88% | 2022 -14.18% | 12.93 |
| SPY passive | 13.85% | 13.91% | -24.50% | 2022 -18.18% | 0.00 |
| 60/40 SPY/IEF | 6.46% | 6.56% | -21.24% | 2022 -16.66% | 0.21 |

Excess CAGR at 30 bp:

| Rule | vs SPY | vs 60/40 SPY/IEF | Pass (vs SPY > 0) |
|---|---|---|---|
| HAA balanced | -7.24% | 0.15% | no |
| HAA simple | -0.17% | 7.21% | no |
| BAA-G12 | -11.57% | -4.18% | no |
| DAA | -16.96% | -9.57% | no |

Signal-day sensitivity (signal two sessions before month-end, trade one session before):

| Rule | CAGR 30 bp | CAGR 10 bp | Max drawdown 30 bp |
|---|---|---|---|
| HAA balanced | 7.19% | 8.37% | -9.26% |
| HAA simple | 13.20% | 14.06% | -9.73% |
| BAA-G12 | 5.97% | 8.44% | -10.76% |
| DAA | -0.65% | 2.11% | -21.17% |

Calendar-year returns at 30 bp (partial years marked *):

| Year | HAA balanced | HAA simple | BAA-G12 | DAA | SPY | 60/40 |
|---|---|---|---|---|---|---|
| 2021 | 21.78%* | 30.11%* | 4.96%* | 1.85%* | 30.11%* | 15.61%* |
| 2022 | 1.88% | 0.34% | -0.03% | -14.18% | -18.18% | -16.66% |
| 2023 | 6.29% | 8.69% | 2.41% | 0.99% | 26.18% | 16.75% |
| 2024 | -2.11%* | 17.51%* | 1.82%* | -0.12%* | 24.89%* | 14.12%* |

## Result against the pre-registered criterion

No rule passes. The primary criterion is test-window CAGR at 30 bp above SPY passive at 30 bp. HAA simple comes closest, at -0.17 percentage points. HAA balanced is -7.24 points, BAA-G12 -11.57 and DAA -16.96. At 10 bp, HAA simple (14.65%) is above SPY (13.91%), a cost-sensitivity observation. The 10 bp and signal-day variant figures are reported, not decisive. In the signal-day variant, HAA simple (13.20%) is below SPY. Against 60/40 SPY/IEF, HAA balanced (+0.15 points) and HAA simple (+7.21 points) are above, while BAA-G12 and DAA are below.

HAA simple's higher CAGR than 60/40 comes with a drawdown of -9.73% against SPY's -24.50%. Under the criterion this is not a pass, because the primary is SPY.

## Data

- Source: yfinance `download(auto_adjust=True)` Close, approximate total return.
- Fetched: 2026-11-29T08:40:07+00:00, after the sealed manifest was committed (commit 18e12a234). Fetch file: prices-main.csv, sha256 3aed53ad725a977d201fc767203a331696923dac4c5e837acf47142cd7951e53.
- Request spec sha256: 07a3977c3f612813f296b5f43ca89200161d30ee75567d99cfdc54e446c419f4. yfinance 1.8.0, pandas 3.1.1.
- Rows: 4530. First session 2007-01-03, last session 2024-12-31. The raw file is outside the repository.
- The test window starts on 2021-01-04, the first session of 2021. The December 2024 holding is truncated at 2024-12-31. Both are handled by window slicing.

## Notes on the table

- The `(partial)` flag is set by the code on the first and last calendar year of a window regardless of coverage. The 2021 row starts at the 2021-01-04 close and the 2024 row runs to the 2024-12-31 close, so both are effectively whole-year returns. The flag was left as code-generated; the numbers are unaffected.
- SPY passive was checked independently from the raw SPY closes: CAGR at 30 bp 13.849% and max drawdown -24.496% match the pipeline exactly.
- Rule definitions, the cost model and the window are as in `research/us_etf_taa/README.md`. Paper cross-check differences (BAA-G12 canary and defense sets) are listed there. The test result uses the Quantus rule text, as pre-registered.

## Exploration window (sanity, not counted)

Run on the main file after the test look. The 2008-2020 CAGR values match the earlier exploration cache run to six decimals, so the data fetch did not revise history. Nothing was selected from it.

Window 2008-08-01 to 2020-12-31 (requested common start to 2020-12-31). Costs are 30 bp and 10 bp per traded notional.

| Strategy | CAGR 30 bp | CAGR 10 bp | Max drawdown 30 bp | Worst calendar year 30 bp | Turnover per year 30 bp (sum of \|dw\|) |
|---|---|---|---|---|---|
| HAA balanced | 6.74% | 8.31% | -15.98% | 2015 -7.01% | 7.22 |
| HAA simple | 8.69% | 9.98% | -21.34% | 2010 -2.28% | 5.84 |
| BAA-G12 | 4.87% | 6.80% | -15.14% | 2015 -5.84% | 9.08 |
| DAA | 6.85% | 9.39% | -15.20% | 2015 -6.84% | 11.71 |
| SPY passive | 11.38% | 11.40% | -47.17% | 2008 -27.69% (partial) | 0.00 |
| 60/40 SPY/IEF | 9.29% | 9.36% | -28.32% | 2008 -12.37% (partial) | 0.28 |

Excess CAGR at 30 bp:

| Rule | vs SPY | vs 60/40 SPY/IEF | Pass (vs SPY > 0) |
|---|---|---|---|
| HAA balanced | -4.64% | -2.54% | no |
| HAA simple | -2.69% | -0.60% | no |
| BAA-G12 | -6.51% | -4.42% | no |
| DAA | -4.53% | -2.43% | no |

Signal-day sensitivity (signal two sessions before month-end, trade one session before):

| Rule | CAGR 30 bp | CAGR 10 bp | Max drawdown 30 bp |
|---|---|---|---|
| HAA balanced | 6.26% | 7.91% | -20.66% |
| HAA simple | 8.31% | 9.71% | -33.72% |
| BAA-G12 | 4.54% | 6.58% | -16.83% |
| DAA | 6.93% | 9.54% | -21.04% |

Calendar-year returns at 30 bp (partial years marked *):

| Year | HAA balanced | HAA simple | BAA-G12 | DAA | SPY | 60/40 |
|---|---|---|---|---|---|---|
| 2008 | 5.67%* | 13.49%* | 0.33%* | 6.55%* | -27.69%* | -12.37%* |
| 2009 | 8.64% | -0.45% | 10.73% | 22.90% | 26.35% | 13.09% |
| 2010 | 16.98% | -2.28% | 9.33% | 13.27% | 15.06% | 13.41% |
| 2011 | 0.06% | 0.60% | 3.50% | 1.63% | 1.89% | 7.79% |
| 2012 | 8.06% | 6.18% | 4.39% | 8.39% | 15.99% | 11.25% |
| 2013 | 8.94% | 15.12% | 4.93% | 6.43% | 32.31% | 15.57% |
| 2014 | -4.64% | 0.76% | 4.85% | 1.78% | 13.46% | 11.82% |
| 2015 | -7.01% | -0.37% | -5.84% | -6.84% | 1.23% | 1.67% |
| 2016 | 9.50% | 14.33% | 1.78% | 2.36% | 12.00% | 7.63% |
| 2017 | 11.75% | 14.03% | 8.87% | 11.37% | 21.71% | 13.70% |
| 2018 | 3.86% | 8.65% | 0.95% | -3.70% | -4.57% | -2.02% |
| 2019 | 3.38% | 10.11% | 7.36% | 7.02% | 31.22% | 21.74% |
| 2020 | 21.97%* | 32.41%* | 10.54%* | 17.54%* | 18.33%* | 16.50%* |

## Follow-up

No rule passes the pre-registered criterion. The conditional Alpaca Paper monthly round-trip proposal in `research/us_etf_taa/README.md` is therefore not proposed. No orders are implemented or planned here.
