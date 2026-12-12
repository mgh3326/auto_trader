from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from app.services.research_candles.rsi_5m import ResearchMinute, observe_day
from app.services.technical_math import calculate_rsi_series

OPEN = datetime(2024, 12, 2, 0, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
SYMBOL = "005930"


def bucket(index, close=100, *, venue="KRX", offsets=range(5), delay=0, symbol=SYMBOL):
    start = OPEN + index * 5 * MINUTE
    return [
        ResearchMinute(
            symbol,
            venue,
            start + offset * MINUTE,
            Decimal(close if offset == max(offsets) else close + 50),
            start + (offset + 1) * MINUTE + timedelta(seconds=delay),
        )
        for offset in offsets
    ]


def test_waits_for_five_minutes_or_grace_and_never_invents_an_empty_bucket():
    rows = bucket(0, offsets=(0, 1, 3, 4)) + bucket(2)
    assert observe_day(rows, as_of=OPEN + 7 * MINUTE) == []
    [first] = observe_day(rows, as_of=OPEN + 8 * MINUTE)
    assert first.bucket_start == OPEN
    assert first.first_received_at == OPEN + 5 * MINUTE
    assert first.reason == "insufficient_bars"
    assert not first.late
    assert [
        row.bucket_start for row in observe_day(rows, as_of=OPEN + 15 * MINUTE)
    ] == [
        OPEN,
        OPEN + 10 * MINUTE,
    ]


def test_venue_and_symbol_histories_are_independent_and_use_last_minute_close():
    closes = [100 + (index % 3) + index // 3 for index in range(17)]
    rows = [
        row
        for index, close in enumerate(closes)
        for row in bucket(index, close)
        + bucket(index, 500 - close, venue="NTX")
        + (bucket(index, close, symbol="000660") if index < 14 else [])
    ]
    actual = observe_day(list(reversed(rows)), as_of=OPEN + 85 * MINUTE)
    for venue, expected in (
        ("KRX", closes),
        ("NTX", [500 - close for close in closes]),
    ):
        series = [row for row in actual if row.symbol == SYMBOL and row.venue == venue]
        assert len(series) == 17
        assert all(
            row.rsi is None and row.reason == "insufficient_bars" for row in series[:14]
        )
        assert [row.rsi for row in series[14:]] == pytest.approx(
            calculate_rsi_series(pd.Series(expected, dtype=float)).iloc[14:].tolist()
        )
        assert all(row.reason is None for row in series[14:])
    assert all(row.rsi is None for row in actual if row.symbol == "000660")


@pytest.mark.parametrize(("delay", "late"), [(180, False), (181, True)])
def test_late_receipt_in_history_sets_max_source_receipt_and_late(delay, late):
    rows = [row for index in range(14) for row in bucket(index, 100 + index % 2)]
    rows += bucket(14, 99) + bucket(13, 101, offsets=(4,), delay=delay)
    # Use a delayed last minute of the previous bucket instead of its original receipt.
    rows = [row for row in rows[:-1] if row.time_utc != OPEN + 69 * MINUTE] + rows[-1:]
    last = observe_day(rows, as_of=OPEN + 75 * MINUTE)[-1]
    assert last.rsi is not None
    assert last.first_received_at == OPEN + 75 * MINUTE
    assert last.late is late


def test_receipt_after_as_of_cannot_fill_an_unconfirmed_bucket():
    rows = bucket(0, offsets=range(4)) + bucket(0, offsets=(4,), delay=120)
    assert observe_day(rows, as_of=OPEN + 5 * MINUTE) == []
    [first] = observe_day(rows, as_of=OPEN + 7 * MINUTE)
    assert first.first_received_at == OPEN + 7 * MINUTE


def test_single_source_keeps_undefined_rsi_for_flat_prices():
    rows = [row for index in range(15) for row in bucket(index)]
    last = observe_day(rows, as_of=OPEN + 75 * MINUTE)[-1]
    assert last.rsi is None
    assert last.reason == "undefined_rsi"


@pytest.mark.parametrize("commit", [False, True])
def test_cli_uses_read_only_transaction_by_default(monkeypatch, capsys, commit):
    import json
    import sys
    from unittest.mock import AsyncMock, MagicMock

    from app.core import db
    from scripts import record_rsi_5m

    session = MagicMock()
    session.__aenter__.return_value = session
    rows = [(r.symbol, r.venue, r.time_utc, r.close, r.retrieved_at) for r in bucket(0)]
    session.execute = AsyncMock(
        side_effect=[rows, MagicMock(all=lambda: [(1,)])] if commit else [None, rows]
    )
    monkeypatch.setattr(db, "AsyncSessionLocal", lambda: session)
    argv = ["record_rsi_5m", "--date", OPEN.date().isoformat(), "--symbols", SYMBOL]
    monkeypatch.setattr(sys, "argv", argv + (["--commit"] if commit else []))
    record_rsi_5m.main()

    statements = [str(call.args[0]) for call in session.execute.await_args_list]
    assert len(statements) == 2
    if commit:
        assert "FROM public.kr_candles_1m" in statements[0]
        assert (
            "ON CONFLICT (symbol, venue, bucket_start, policy_version) DO NOTHING"
            in statements[1]
        )
    else:
        assert statements[0] == "SET TRANSACTION READ ONLY"
        assert "FROM public.kr_candles_1m" in statements[1]
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is not commit
    assert report["inserted"] == int(commit)
    assert report["observations"][0]["bucket_start"] == OPEN.isoformat()


def test_cli_without_symbols_reads_the_stored_minute_universe(monkeypatch, capsys):
    import json
    import sys
    from unittest.mock import AsyncMock, MagicMock

    from app.core import db
    from scripts import record_rsi_5m

    session = MagicMock()
    session.__aenter__.return_value = session
    symbols_result = MagicMock()
    symbols_result.scalars.return_value.all.return_value = ["000660", "005930"]
    rows = [(r.symbol, r.venue, r.time_utc, r.close, r.retrieved_at) for r in bucket(0)]
    session.execute = AsyncMock(side_effect=[None, symbols_result, rows])
    monkeypatch.setattr(db, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record_rsi_5m",
            "--date",
            OPEN.date().isoformat(),
        ],
    )
    record_rsi_5m.main()

    statements = [str(call.args[0]) for call in session.execute.await_args_list]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert "SELECT DISTINCT symbol FROM public.kr_candles_1m" in statements[1]
    assert "session_date_kst = :day" in statements[1]
    assert "FROM public.kr_candles_1m" in statements[2]
    # The expanding :symbols bind received the stored universe, sorted.
    params = session.execute.await_args_list[2].args[1]
    assert params["symbols"] == ["000660", "005930"]
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True


def test_rsi_sql_requires_first_receipt_batch():
    from app.services.research_candles.rsi_5m import _READ_MINUTES

    sql = str(_READ_MINUTES)
    assert "FROM public.kr_candles_1m_evidence" in sql
    assert "batch_id NOT ILIKE '%backfill%'" in sql
    assert "batch_id NOT ILIKE 'promote-%'" in sql
