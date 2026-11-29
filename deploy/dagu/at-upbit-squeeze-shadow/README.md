# Upbit squeeze forward shadow DAG copy (hk 7246)

`at-upbit-squeeze-shadow.yaml` is an unregistered copy. The repository does
not install or register it. It records public one-minute candle-derived 15m
bar states and next-hour realized variance; it has no order or approval path.

The Dagu schedule runs at minutes 1, 16, 31, and 46 every hour (Asia/Seoul,
24/7), one minute after each UTC-aligned 15m bar close. KRW-BTC is the
pre-registered market. KRW-ETH and KRW-XRP are exploratory.

Manual preview (default, no writes):

```bash
python -m scripts.upbit_squeeze_shadow [--markets KRW-BTC,KRW-ETH,KRW-XRP] [--dry-run]
```

Append new rows explicitly with `--commit`. Conflicting bar and outcome keys
are ignored so an earlier receipt timestamp or result is never rewritten.
