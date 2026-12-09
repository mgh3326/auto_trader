import json
from datetime import UTC, datetime

from research.upbit_data_recon import load as L


def test_parse_utc_keeps_the_offset_of_aware_strings():
    kst = L.parse_utc("2026-11-30T11:00:00+09:00")
    assert kst == datetime(2026, 11, 30, 2, 0, tzinfo=UTC)
    assert L.parse_utc("2026-11-30T11:00:00") == datetime(
        2026, 11, 30, 11, 0, tzinfo=UTC
    )
    assert L.parse_utc("2026-11-30T11:00:00Z".replace("Z", "+00:00")).hour == 11


def _raw(day, trade_min, gap=None):
    return {
        "first_rx": [day, 0],
        "kinds": {"trade": 1},
        "dups": 0,
        "ob_min": {f"{day}|5": 3},
        "trade_min": trade_min,
        "gap_records": gap or [],
        "connected": [],
    }


def test_sealed_counts_only_minutes_survive_loading_and_never_become_prices(tmp_path):
    # one minute split over two day files: counts-only on the sealed day, priced on the open day
    minute = 29_000_000
    (tmp_path / "2026-11-29.KRW-BTC.json").write_text(
        json.dumps(_raw("2026-11-29", {str(minute): [2, 0.5, 10.0, 11.0, 9.0, 10.5]}))
    )
    (tmp_path / "2026-11-30.KRW-BTC.json").write_text(
        json.dumps(
            _raw(
                "2026-11-30",
                {
                    str(minute): [3, None, None, None, None, None],
                    str(minute + 1): [4, None, None, None, None, None],
                },
            )
        )
    )
    rec = L.load_recording(tmp_path, "KRW-BTC")
    assert rec.trades[minute] == [5, None, None, None, None, None]
    assert rec.trades[minute + 1][0] == 4
    assert (
        L.recording_candles(rec) == {}
    )  # no price or size is ever read for sealed minutes


def test_gap_record_text_is_classified_even_when_truncated(tmp_path):
    cut = '{"kind":"gap","market":"KRW-BTC","received_at":"2026-11-27T00:52:10.1Z","reason":"failed to WebSocket dial: lookup api.upbit.com on [fd7a'
    (tmp_path / "2026-11-27.KRW-BTC.json").write_text(
        json.dumps(_raw("2026-11-27", {}, gap=[cut]))
    )
    rec = L.load_recording(tmp_path, "KRW-BTC")
    assert [(k, r) for _, k, r in rec.events] == [("gap", "DNS lookup failure")]


def test_legacy_priced_sealed_file_is_reduced_to_counts(tmp_path):
    # a file from the first scan: sealed date, same name/layout, but it carries OHLCV
    minute = 29_100_000
    (tmp_path / "2026-12-05.KRW-BTC.json").write_text(
        json.dumps(_raw("2026-12-05", {str(minute): [2, 0.5, 10.0, 11.0, 9.0, 10.5]}))
    )
    rec = L.load_recording(tmp_path, "KRW-BTC")
    assert rec.trades[minute] == [2, None, None, None, None, None]
    assert L.recording_candles(rec) == {}
    # an open-window file keeps its prices
    (tmp_path / "2026-11-20.KRW-BTC.json").write_text(
        json.dumps(_raw("2026-11-20", {str(minute + 5): [1, 0.1, 5.0, 5.0, 5.0, 5.0]}))
    )
    assert L.load_recording(tmp_path, "KRW-BTC").trades[minute + 5][1] == 0.1
