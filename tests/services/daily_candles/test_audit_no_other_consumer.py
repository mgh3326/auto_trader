"""Locks the invariant that crypto_candles_1d has exactly one reader/writer.

ROB-284 pre-implementation audit (2026-05-20): only
app/services/daily_candles/repository.py touches the table. If this test
fails after ROB-284 lands, a new consumer was added without migrating to
the new instrument-FK shape — re-evaluate before merging.
"""

from __future__ import annotations

import pathlib
import subprocess

ALLOWED = {
    # The repository is the sole production code consumer (reader/writer).
    "app/services/daily_candles/repository.py",
    # ORM model file declares __tablename__ = "crypto_candles_1d" and a
    # docstring describing the table; these are definitional references,
    # not additional consumers.
    "app/models/crypto_candles.py",
    # Docstring reference describing the FK relationship from
    # crypto_instruments to crypto_candles_*.
    "app/models/crypto_instruments.py",
    # ROB-1465: the dots history export reads the last completed daily close
    # only to state a crypto sell rung's reference price at order creation. It
    # is a read-only, single-transaction research export: no write, no broker
    # call, no schedule, and it never feeds a trading decision.
    "app/services/dots_history_export/reader.py",
    # ROB-1465: the column name and its close-time convention are described in
    # the export schema and its reference-price lookup docstring. Both are
    # definitional references to the same read-only use above.
    "app/services/dots_history_export/projection.py",
    "app/services/dots_history_export/spec.py",
    # hk 3816: the retro/v1 get_bars/chain/positions readers read completed
    # crypto daily closes inside one READ ONLY snapshot transaction. No write,
    # broker call or schedule; output is the retrospective read contract only.
    "app/services/retro_v1/daily_bars.py",
    # ROB-3873: data_gaps reads only MAX(time) of the completed crypto daily
    # closes, inside the same one READ ONLY snapshot as the other retro/v1
    # readers, to say whether the last closed day is present. No write, broker
    # call or schedule; the output is one data_gaps row or nothing.
    "app/services/retro_v1/data_gaps.py",
    # hk 6410: retro_symbol_events reads completed crypto daily closes for the
    # retro/v1 symbol timeline inside the same one READ ONLY snapshot as the
    # other retro/v1 readers. No write, broker call or schedule.
    "app/services/retro_v1/retro_symbol_events.py",
    # hk 7464: the level-plan producer reads completed crypto daily bars to
    # compute an Upbit KRW plan's buy zone, size, target, stop and expiry. It
    # reads through the instrument FK shape (instrument_id join), writes only
    # level_plan_* tables, and never sends an order; see the level-plan section
    # of docs/agent-contracts/market-data-and-screener-contracts.md.
    "app/services/level_plans/readers.py",
    # hk 8773: confirmed coin signals read closed Upbit spot daily OHLCV
    # through the instrument FK. Only the separate signal tables are written.
    "app/services/kr_signals/coin.py",
    # hk 7457: candidate scoring joins through the instrument FK for
    # point-in-time turnover, closed candle factors and replayable research
    # returns. This path only reads candles and their revisions.
    "app/services/candidate_scoring/inputs.py",
    # hk 7584: the Binance USD-M daily collector stores closed demo klines as
    # crypto_candles_1d rows. It writes only through
    # DailyCandlesRepository.upsert_crypto_rows_by_instrument_id and runs no SQL
    # on the candle table itself; it is manual (no schedule). The module
    # docstring names the table, which is why it is listed here.
    "app/services/candidate_scoring/usdm_daily.py",
    # hk 8103: the advisory sector concentration in order preview values stored
    # holdings at the latest closed Upbit KRW spot daily close, joined through
    # the instrument FK. Read only, one SELECT per preview; it writes nothing,
    # sends nothing and replaces a live price fan-out to the brokers.
    "app/mcp_server/tooling/order_validation.py",
    # hk 8772: the on-demand market-temperature snapshot reads closed Upbit
    # KRW candles through the instrument FK and writes only its separate
    # append-only temperature table. It does not mutate candles or schedule work.
    "app/services/crypto_market_temperature.py",
}


def test_only_daily_candles_repository_references_crypto_candles_1d() -> None:
    repo_root = pathlib.Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [
            "grep",
            "-rln",
            "crypto_candles_1d",
            "--include=*.py",
            "app/",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    files = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    unexpected = files - ALLOWED
    assert not unexpected, (
        f"Unexpected files reference crypto_candles_1d: {sorted(unexpected)}. "
        "If you intentionally added a new consumer of crypto_candles_1d, extend "
        "the ALLOWED set in this test and explain why in your PR description. "
        "ROB-284 audit invariant — see "
        "docs/plans/ROB-284-crypto-instruments-schema-implementation-plan.md "
        "for context."
    )
