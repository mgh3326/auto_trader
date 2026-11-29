# OKX / Bitget / Binance USD-M perp data comparison

Goal: compare public OKX and Bitget USDT perpetual observations with Binance
USD-M without allowing the comparison series to enter trading, fills, or P&L.

## Data shape

`fetch` saves the provider's unmodified JSON response under
`<root>/<provider>/<series>/<BTC|ETH>/<start>-<end>.json` and appends a JSONL
manifest row with URL, capture time, byte count, row count, and SHA-256. Choose
`<root>` outside this git checkout. Repeated captures of a published path are
write-once: the existing bytes must match the manifest and no network request
is made. Numbers in the raw files remain provider strings. The analysis reader
checks every artifact against the manifest before parsing it.

The output separates `trades`, `book`, `funding`, and `open_interest`. Funding
uses nearest event timestamps within a declared tolerance. OI correlation uses
changes between nearest observations within one hour; unmatched rows are
omitted, never filled with zero. Trade and book record counts and timestamp
gaps describe the returned response only. They do not claim complete historical
coverage. In particular, the `book` request is an OKX current depth snapshot;
the Bitget and Binance book requests are also current depth snapshots. Compare
their captured timestamps before using spreads or depth counts. Trade responses
are bounded API samples and must not be read as a complete historical tape.

## Manual use

The providers' endpoints and availability windows differ. Start with recent
weeks, then capture funding / OI for an older month that falls within each
provider's published history window. Run one command at a time and leave the
default one-second pause between requests:

```bash
uv run python -m research.perp_xvenue fetch --root /tmp/at-perp-xvenue --provider okx --symbols BTC,ETH --series funding --start 2026-11-01T00:00:00+00:00 --end 2026-11-22T00:00:00+00:00
uv run python -m research.perp_xvenue fetch --root /tmp/at-perp-xvenue --provider bitget --symbols BTC,ETH --series funding --start 2026-11-01T00:00:00+00:00 --end 2026-11-22T00:00:00+00:00
uv run python -m research.perp_xvenue fetch --root /tmp/at-perp-xvenue --provider binance --symbols BTC,ETH --series funding --start 2026-11-01T00:00:00+00:00 --end 2026-11-22T00:00:00+00:00
uv run python -m research.perp_xvenue fetch --root /tmp/at-perp-xvenue --provider okx --symbols BTC,ETH --series funding --start 2026-10-01T00:00:00+00:00 --end 2026-11-01T00:00:00+00:00
uv run python -m research.perp_xvenue fetch --root /tmp/at-perp-xvenue --provider bitget --symbols BTC,ETH --series funding --start 2026-10-01T00:00:00+00:00 --end 2026-11-01T00:00:00+00:00 --page 2
uv run python -m research.perp_xvenue fetch-binance-archive --root /tmp/at-perp-xvenue --symbols BTCUSDT,ETHUSDT --from 2026-10 --to 2026-10
uv run python -m research.perp_xvenue analyze --root /tmp/at-perp-xvenue --start 2026-10-01T00:00:00+00:00 --end 2026-11-01T00:00:00+00:00 --funding-tolerance-seconds 60 --output /tmp/at-perp-xvenue/report.json
```

The fetcher stores one response per request; it does not silently claim that a
provider's endpoint returned a full requested interval. Compare `rows`,
`timestamped_records`, `max_gap_ms`, and matched counts before interpreting a
rate difference or spike. For historical tick trades / L2 archives, use the
provider's official archive download and retain the original file and its
published checksum outside the repository; the archive API is instrument and
date specific.

## Source coverage notes

- OKX says its downloadable tick trade history starts in September 2021,
  funding in March 2022, and high-resolution L2 in March 2023. Confirm the
  requested instrument is present in the archive before treating coverage as
  complete. Its public funding-history endpoint documents a three-month window
  and a per-IP plus instrument limit of 10 requests per two seconds.
- Bitget documents funding history for the last 90 days, with settlement
  timestamps varying by pair. Its OI history endpoint offers periods from five
  minutes to one day. This CLI uses one-hour OI observations; the public
  endpoint returns a bounded latest page, so an older requested window may
  contain no OI rows after timestamp clipping.
- Binance funding and OI are public USD-M endpoints. Binance aggregate trades
  are available by timestamp range, but one API response has a row limit; a
  single fetch is a bounded sample, not a full interval archive.

Funding rates are compared as the raw rate for each aligned settlement. The
analysis does not annualize or scale rates across different settlement
intervals. The Binance spike classifier uses a fixed absolute rate threshold of
0.001 and calls a spike shared only when both other venues have an aligned
same-sign rate at least half the Binance magnitude; missing aligned rates mean
insufficient coverage.

## Captured sample (2026-11-29)

Raw JSON, checksummed monthly archives, and reports were kept under
`/tmp/at-perp-xvenue-hk7327`, outside the repository. Funding was captured for
BTC and ETH over Oct 1–Nov 1 (an older month) and Nov 1–22 (three recent weeks).
October Binance funding is read from `research/binance_archive`'s USD-M monthly
`fundingRate` ZIPs; the recent partial November window uses the public REST
endpoint. The analysis used a 60-second nearest
settlement tolerance:

| Window / comparison | BTC matches | ETH matches | Mean absolute funding-rate delta (BTC / ETH) |
|---|---:|---:|---:|
| Oct 1–Nov 1, Binance–OKX | 92 / 93 | 92 / 93 | 0.00002633 / 0.00002692 |
| Oct 1–Nov 1, Binance–Bitget | 93 / 93 | 93 / 93 | 0.00003938 / 0.00003997 |
| Nov 1–22, Binance–OKX | 62 / 63 | 62 / 63 | 0.00002591 / 0.00003393 |
| Nov 1–22, Binance–Bitget | 63 / 63 | 63 / 63 | 0.00002693 / 0.00002794 |

No Binance funding observation crossed the explicit 0.001 (0.1%) per-settlement
spike threshold in either window. The largest absolute rates were 0.0001 for
BTC and 0.00018843 for ETH in the three-week window. The result is
`no_binance_spike_above_threshold`; there was no qualifying spike to label
exchange-specific or shared.

For Nov 28–29, one-hour OI coverage was 35 OKX, 30 Bitget, and 36 Binance
observations per symbol, with no gaps over 90 minutes. Change correlations were
BTC: Binance–OKX -0.189, Binance–Bitget -0.016, OKX–Bitget 0.545; ETH:
Binance–OKX -0.032, Binance–Bitget -0.068, OKX–Bitget 0.292. This is a short
descriptive sample, not evidence for a trading rule.

The captured book snapshots contained 400 OKX, 100 Bitget, and 1,000 Binance
levels per side. BTC spreads were 0.01705, 0.01705, and 0.01705 bps respectively;
ETH spreads were 0.06166, 0.06165, and 0.06165 bps. They were captured within
about 18 seconds of one another. Trade API samples had no within-sample gap over
60 seconds. In the closest timestamp overlap, Binance–OKX covered about 26–32
seconds depending on symbol and Binance–Bitget about 14–24 seconds; OKX–Bitget
samples did not overlap in this run. These REST samples cannot establish
historical trade or L2 continuity; the official archive files were not included
in the raw sample.

Primary references: [OKX historical market data](https://www.okx.com/historical-data),
[OKX API documentation](https://www.okx.com/docs-v5/en/), [Bitget derivatives
market API](https://www.bitget.com/docs/catalog/market/derivatives), [Binance
USD-M Futures API](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api).

This is independent research data only. Never substitute these series into
Binance fills or P&L.
