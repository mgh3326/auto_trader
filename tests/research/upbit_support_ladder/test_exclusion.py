"""The 2026-12-05 (KST) event day never enters the performance sample."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from research.upbit_support_ladder import cli
from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.bars import DatasetError, load_panels
from research.upbit_support_ladder.events import in_window
from research.upbit_support_ladder.run import epoch

from .helpers import T0, event

pytestmark = pytest.mark.unit

EVENT_DAY_START = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)  # KST 2026-12-05 00:00


def test_every_performance_window_ends_before_the_event_day_with_a_full_horizon():
    horizon = timedelta(minutes=C.H24_MINUTES)
    assert epoch(C.TEST_END) + horizon.total_seconds() <= EVENT_DAY_START.timestamp()
    assert epoch(C.DEV_END) < epoch(C.TEST_START) < epoch(C.TEST_END)
    assert epoch(C.DATA_END) == EVENT_DAY_START.timestamp()
    assert epoch(C.CASE_START) == epoch(C.DATA_END)


def test_the_perf_fetch_window_stops_where_the_event_day_starts():
    start, end = cli.WINDOWS["perf"]
    assert end == EVENT_DAY_START
    repro_start, _ = cli.WINDOWS["repro"]
    assert repro_start == end


def test_an_event_on_the_event_day_is_in_no_performance_window():
    on_day = event(t0=int(EVENT_DAY_START.timestamp()) + 3600 - 900, slot=0)
    late = event(t0=epoch(C.TEST_END) - 900, slot=0)  # decision exactly at the end
    inside = event(t0=epoch(C.TEST_END) - 1800, slot=0)
    events = [on_day, late, inside]
    for lo, hi in ((C.DEV_START, C.DEV_END), (C.TEST_START, C.TEST_END)):
        got = in_window(events, epoch(lo), epoch(hi))
        assert on_day not in got and late not in got
    assert in_window(events, epoch(C.TEST_START), epoch(C.TEST_END)) == [inside]
    # and the reproduction window is the only place the event-day event shows up
    assert in_window(events, epoch(C.CASE_START), epoch(C.CASE_END)) == [on_day]


def test_the_performance_loader_refuses_a_dataset_that_reaches_the_event_day(tmp_path):
    manifest = {
        "window": {
            "start_utc": "2025-06-24T00:00:00Z",
            "end_exclusive_utc": "2026-12-04T15:15:00Z",  # one slot too far
        },
        "markets": {},
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(DatasetError, match="event day"):
        load_panels(tmp_path, ["KRW-BTC"])


def test_t0_helper_is_slot_aligned():
    assert T0 % 900 == 0
