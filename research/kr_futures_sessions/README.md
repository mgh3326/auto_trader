# KR futures session research (hk 7315)

The pure scoring engine is `engine.py`; `cli.py` offers a coverage-only aggregate and a historical scorer. The scorer refuses to read database bars until its manifest is sealed and a test look with an unchanged, hashed report is counted in `research/experiments/registry.json`. It also refuses dates after 2024-12-31. No local database or order surface is used by tests.

The table `research.kr_futures_candles_1m` contains KIS closed 1-minute bars for front/next KOSPI200 and mini KOSPI200 contracts. Its collector is day-only. `session_segment` includes `FUT_DAY`, `FUT_NIGHT`, and `UNKNOWN`; the schema's night label is not evidence of night rows. The official KIS REST minute endpoint in this repository only accepts `session="day"`. The official sample documentation says night quotes are realtime WebSocket only, but this repository has no KIS futures WebSocket subscription/parser/collector and no fillwire implementation. Fillwire is an external producer referenced in other market-data contracts, not a night futures source shipped here. Therefore night coverage in this repository is currently unsupported; the harness prints missing `FUT_NIGHT` as `UNKNOWN` and never fills it.

The rule and sizing are frozen in `PREREG.md` and the registered draft manifest. Net points remain null until an operator pins a source-backed fee/slippage table and seals the manifest. Carry remains `not studied` unless same-time front/next bars and measured roll cost are available. The hk 6734 reconcile path is `scripts/kis_futures_mock_order.py reconcile`; it is not candle evidence and this harness never calls it or sends orders.

## Pi API container coverage command

After this revision is deployed to the Pi API image, run this exact read-only coverage check from the Pi host:

```bash
docker exec auto_trader_api_prod /app/.venv/bin/python -m research.kr_futures_sessions.cli coverage --through 2024-12-31
```

The CLI reads the container's existing `DATABASE_URL`, starts one `REPEATABLE READ READ ONLY` transaction, sets `statement_timeout` to 8 seconds, and aggregates mini-contract rows with `session_date <= 2024-12-31` plus pre-cutoff rows labelled `UNKNOWN`. It prints counts and date edges by session and roll state, not OHLC or returns. The cutoff avoids the sealed 2025+ evaluation windows. Do not substitute a host-side DSN or `localhost:5432`.

Scoring syntax after the manifest is sealed, its test period is fixed, and a frozen report/look is pre-counted:

```bash
docker exec auto_trader_api_prod /app/.venv/bin/python -m research.kr_futures_sessions.cli score --from-date <registered-test-start> --through <registered-test-end> --symbol MF200.2412
```

The scoring command is also read-only and applies the same date cutoff and transaction settings. As registered now, the manifest is still draft and has no test look, so score mode intentionally refuses to query bars. Synthetic fixtures exercise the engine locally.
