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


@pytest.mark.parametrize("change", ["none", "window", "dataset", "unit", "bytes"])
def test_fetch_resume_preserves_sealed_metadata_and_rejects_incompatible_root(
    tmp_path, change
):
    from datetime import UTC, datetime, timedelta

    from research.upbit_support_ladder import fetch
    from research.upbit_support_ladder.public_http import FetchResponse

    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    options = {
        "markets": ["KRW-BTC"],
        "dataset": "perf",
        "pacer": fetch.Pacer(0),
    }
    manifest = fetch.collect(
        lambda _: FetchResponse(200, b"[]"),
        tmp_path,
        start,
        end,
        **options,
        now=lambda: start,
    )
    path = tmp_path / "manifest.json"
    original = path.read_bytes()

    def unexpected_fetch(_url):
        pytest.fail("verified artifact must not be fetched again")

    if change == "dataset":
        options["dataset"] = "repro"
    elif change == "window":
        start += timedelta(hours=1)
    elif change == "unit":
        options["unit"] = 15
    elif change == "bytes":
        (tmp_path / manifest["markets"]["KRW-BTC"]["file"]).write_bytes(b"corrupt")

    if change == "none":
        assert (
            fetch.collect(unexpected_fetch, tmp_path, start, end, **options) == manifest
        )
    else:
        with pytest.raises(fetch.FetchError):
            fetch.collect(unexpected_fetch, tmp_path, start, end, **options)
    assert path.read_bytes() == original
