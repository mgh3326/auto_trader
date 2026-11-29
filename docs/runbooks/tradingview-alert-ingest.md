# TradingView alert record-only ingest (hk 7406)

This surface records TradingView alerts for comparison with the TREND-TSMOM-v1
BTCUSDT 4h signal. It never places, forwards, or authorizes an order. Configure
the public HTTPS webhook URL as
`https://<your-host>/trading/api/tradingview/alerts`; TradingView sends JSON in
the POST body, so the token belongs in the message and must not be put in the
URL. Set `TRADINGVIEW_ALERT_INGEST_ENABLED=true` and
`TRADINGVIEW_ALERT_INGEST_TOKEN` in the server environment. The switch accepts only the exact string
`true`; it defaults off. The endpoint rejects bodies over
4096 bytes. An unset token returns 403, a wrong token returns 401, and a
disabled endpoint returns 404 before database access.

## Pine indicator and one alert

Add this indicator to **BINANCE:BTCUSDT.P** on a standard 4h chart. It uses
TradingView's chart bars to form a record-only 60-day momentum direction and
20-day EWMA volatility availability check. The AT comparison remains
authoritative for AT's side: AT uses its own Binance USD-M minute bars and
complete-only UTC 4h aggregation, so differing chart feeds or missing bars can
produce an extra/missing record.

```pine
//@version=6
indicator("TREND-TSMOM-v1 record-only", overlay = false)

lookbackDays = 60
barsPerDay = 6
alpha = 2.0 / 21.0
momentum = close / close[lookbackDays * barsPerDay] - 1.0
float weightedSquares = 0.0
float totalWeight = 0.0
float weight = 1.0
for j = 0 to 19
    newer = close[j * barsPerDay]
    older = close[(j + 1) * barsPerDay]
    dailyReturn = newer / older - 1.0
    weightedSquares += weight * dailyReturn * dailyReturn
    totalWeight += weight
    weight *= 1.0 - alpha
annualVol = math.sqrt(weightedSquares / totalWeight) * math.sqrt(365.0)
ready = timeframe.period == "240" and syminfo.tickerid == "BINANCE:BTCUSDT.P" and
  barstate.isconfirmed and not na(momentum) and not na(annualVol) and annualVol > 0
buySignal = ready and momentum > 0
sellSignal = ready and momentum < 0
sideCode = buySignal ? 1 : sellSignal ? -1 : na
plot(sideCode, "side_code", display = display.none)
plot(time_close, "bar_close_ms", display = display.none)

alertcondition(buySignal or sellSignal, "TREND-TSMOM signal (record only)",
  '{"token":"REPLACE_WITH_TRADINGVIEW_ALERT_INGEST_TOKEN","signal_id":"{{exchange}}:{{ticker}}|{{interval}}|{{plot(\"bar_close_ms\")}}|{{plot(\"side_code\")}}","strategy":"TREND-TSMOM","strategy_version":"v1","symbol":"{{exchange}}:{{ticker}}","timeframe":"{{interval}}","bar_close":"{{plot(\"bar_close_ms\")}}","side":"{{plot(\"side_code\")}}","price":"{{close}}","alert_fired_at":"{{timenow}}"}')
```

Create one alert using **TREND-TSMOM signal (record only)**, choose **Once Per
Bar Close**, and enter the HTTPS URL above. Replace the token placeholder in
the alert message with the configured token. Do not select a broker order-fill
alert, connect an order-routing webhook, or grant TradingView broker trading
permissions for this alert. Confirm its rendered message is valid JSON before
saving. The numeric hidden plot is normalized by the receiver: `1` → `BUY`,
`-1` → `SELL`; `bar_close_ms` is the exchange bar-close epoch in milliseconds.
Fixed-point plot rendering such as `1.00` or `1793491200000.00` is accepted.

TradingView documents that a valid JSON alert message is POSTed with
`application/json`, `{{time}}` is the **bar start**, and `{{timenow}}` is the
alert trigger time. This example sends `time_close` from a hidden Pine plot so
the stored `bar_close` is the actual bar close, while `{{timenow}}` records the
TradingView send time. Webhooks require 2FA and only ports 80/443 are accepted;
TradingView may cancel a webhook taking over three seconds, so the endpoint
only validates and inserts one row. See [webhook alert setup](https://www.tradingview.com/support/solutions/43000529348/)
and [Pine alert placeholders](https://www.tradingview.com/pine-script-docs/concepts/alerts/).

## Compare a window

```bash
uv run python -m scripts.compare_tradingview_signals \
  --from 2026-11-01T00:00:00Z --to 2026-11-15T00:00:00Z
```

The CLI reads alerts and duplicate receipts with bounded SELECTs in a read-only
transaction, then fetches public Binance USD-M 1m bars and recomputes the sealed
AT strategy signal through its complete-only UTC 4h aggregator. It matches
strategy `TREND-TSMOM` version `v1`, TradingView `BINANCE:BTCUSDT.P`, timeframe
`4h` (or TradingView's `240`) to recomputed AT `BTCUSDT` decisions from
`TREND-TSMOM-v1` for the same bar closes. The report includes matched,
missing and extra signal keys, direction mismatches, duplicate stored alerts,
price delta, duplicate delivery receipts, bar-close-to-alert latency and
alert-to-receive latency. Duplicate webhook
retries with the same `signal_id` return `already_present` and
`duplicate_count: 1`; retry attempts are retained in the insert-only
`research.tradingview_alert_duplicates` table. The comparison labels
TradingView virtual fills separately and never queries or combines broker
fills. When a required complete-only AT 4h bar is unavailable, alerts for that
close are marked inconclusive and excluded from matched/missing/extra signal
counts; duplicate delivery receipts remain visible for the selected TradingView
bar-close window.
