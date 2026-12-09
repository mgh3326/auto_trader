from decimal import Decimal as D

from research.upbit_data_recon import recon as R


def test_runs_and_missing_spans():
    assert R.runs([5, 6, 7, 10, 12, 13]) == [
        R.Span(5, 7),
        R.Span(10, 10),
        R.Span(12, 13),
    ]
    assert R.missing_spans(range(0, 10), [0, 1, 4, 5, 9]) == [
        R.Span(2, 3),
        R.Span(6, 8),
    ]
    assert R.Span(2, 4).minutes == 3


def test_split_at_boundary():
    assert R.split_at(R.Span(5, 9), 7) == (R.Span(5, 6), R.Span(7, 9))
    assert R.split_at(R.Span(5, 9), 5) == (None, R.Span(5, 9))
    assert R.split_at(R.Span(5, 9), 10) == (R.Span(5, 9), None)


def test_restarts_pair_gap_with_next_connect():
    ev = [(600, "gap", "reader stopped"), (900, "connected", ""), (60, "connected", "")]
    assert R.restarts(ev, cutoff=999) == [R.Restart(10, 15, "reader stopped")]
    # a gap with no later connect lasts until the cutoff
    assert R.restarts([(600, "gap", "x")], cutoff=999) == [R.Restart(10, 998, "x")]


def test_recording_span_reasons_cover_only_the_restart_window():
    stops = [R.Restart(100, 110, "reader stopped")]
    parts = R.explain_recording_span(
        R.Span(50, 120), started=80, cutoff=500, stops=stops
    )
    assert [(p.first, p.last, r) for p, r, _ in parts] == [
        (50, 79, R.NOT_COLLECTED),
        (80, 98, R.UNEXPLAINED),  # restart window 99..111 incl. one minute of slack
        (99, 111, R.FEED_GAP),
        (112, 120, R.UNEXPLAINED),
    ]
    far = R.explain_recording_span(
        R.Span(300, 305), started=80, cutoff=500, stops=stops
    )
    assert far[0][1] == R.UNEXPLAINED and len(far) == 1
    none = R.explain_recording_span(R.Span(1, 2), started=None, cutoff=500, stops=stops)
    assert none[0][1] == R.NO_RECORDING


def test_overlapping_restarts_give_each_piece_only_the_reasons_that_cover_it():
    stops = [R.Restart(100, 110, "dns"), R.Restart(105, 115, "eof")]
    parts = R.explain_recording_span(
        R.Span(100, 115), started=0, cutoff=500, stops=stops
    )
    assert [(p.first, p.last, d) for p, _, d in parts] == [
        (100, 103, "dns"),
        (104, 111, "dns; eof"),
        (112, 115, "eof"),
    ]


def test_restarts_are_bounded_by_the_study_window():
    ev = [
        (60 * 600, "gap", "late"),  # after the cutoff (minute 600 >= 500): dropped
        (60 * 450, "gap", "open"),  # reconnect only after the cutoff: clamped
        (60 * 700, "connected", ""),
        (60 * 100, "gap", "early"),  # before the window start
        (60 * 120, "connected", ""),
    ]
    got = R.restarts(ev, cutoff=500, window_start=200)
    assert got == [R.Restart(450, 499, "open")]
    assert all(r.end >= r.start for r in got)


def test_store_span_reasons():
    parts = R.explain_store_span(R.Span(1, 10), started=6)
    assert [(p.first, p.last, r) for p, r, _ in parts] == [
        (1, 5, R.NOT_COLLECTED),
        (6, 10, R.UNEXPLAINED),
    ]


def _c(o, h, lo, c, v):
    return (D(o), D(h), D(lo), D(c), D(v))


def test_compare_and_aggregate():
    a = {0: _c(10, 12, 9, 11, 1), 1: _c(11, 13, 10, 12, 2), 2: _c(12, 12, 8, 9, 3)}
    b = {0: _c(10, 12, 9, 11, 1), 1: _c(11, 13, 10, 12, "2.1"), 5: _c(1, 1, 1, 1, 1)}
    got = R.compare_candles(a, b)
    assert (
        got["common_minutes"] == 2
        and got["volume_mismatch"] == 1
        and got["close_mismatch"] == 0
    )
    assert R.aggregate(a, 15) == {0: _c(10, 13, 8, 9, 6)}


def test_rest_minute_and_candle():
    row = {
        "candle_date_time_utc": "2026-12-08T00:00:00",
        "opening_price": "64251000.0",
        "high_price": "64993000.0",
        "low_price": "62510000.0",
        "trade_price": "63791000.0",
        "candle_acc_trade_volume": "2449.54481819",
    }
    assert R.rest_minute(row) * 60 == 1796688000
    assert R.candle_from_rest(row)[3] == D("63791000.0")


def test_episodes_merge_retry_loops():
    stops = [
        R.Restart(10, 12, "dns"),
        R.Restart(12, 20, "dns"),
        R.Restart(21, 25, "eof"),
        R.Restart(100, 101, "eof"),
    ]
    got = R.episodes(stops)
    assert got == [R.Restart(10, 25, "dns; eof"), R.Restart(100, 101, "eof")]


def test_bridge_unexpected_minutes_keeps_one_outage_in_one_span():
    expected = [1, 2, 4, 5, 9]  # minutes 3, 6-8 had no trades anywhere
    present = [1, 9]
    assert R.missing_spans(expected, present) == [R.Span(2, 2), R.Span(4, 5)]
    assert R.missing_spans(expected, present, bridge_unexpected=True) == [R.Span(2, 5)]
