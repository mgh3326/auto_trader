"""Planned pair swap (hk 9524): a SIGTERM with a fresh marker is logged, never paged.

Fail-closed: every doubt leaves the stop alerting as it did before the marker existed.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from app.services.brokers.binance.trend.alerting import (
    SWAP_MARKER_TTL_SECONDS,
    SWAP_NONCE_ENV,
    AlertKind,
    TrendAlert,
    TrendAlerter,
    TrendRunMonitor,
    planned_swap_stop,
)

pytestmark = pytest.mark.unit

NOW = dt.datetime(2026, 12, 22, 4, tzinfo=dt.UTC)
OWN = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


def _marker(tmp_path: Path, **fields: object) -> str:
    path = tmp_path / "planned-stop.json"
    body = {
        "runner_nonce": OWN,
        "container": "at-trend-demo",
        "written_at": int(NOW.timestamp()),
    }
    body.update(fields)
    path.write_text(json.dumps(body))
    return str(path)


def _env(nonce: str | None = OWN) -> dict[str, str]:
    return {} if nonce is None else {SWAP_NONCE_ENV: nonce}


def _planned(marker: str, *, reason: str = "sigterm", env=None, now=NOW) -> bool:
    return planned_swap_stop(
        reason=reason,
        environ=_env() if env is None else env,
        now=now,
        marker_path=marker,
    )


def test_a_fresh_matching_marker_makes_a_sigterm_planned(tmp_path):
    assert _planned(_marker(tmp_path)) is True


def test_only_a_sigterm_can_be_planned(tmp_path):
    marker = _marker(tmp_path)
    for reason in (
        "sigint",
        "exception:RuntimeError",
        "cancelled",
        "keyboard_interrupt",
    ):
        assert _planned(marker, reason=reason) is False, reason


def test_a_missing_marker_alerts(tmp_path):
    assert _planned(str(tmp_path / "absent.json")) is False


def test_a_marker_for_another_container_alerts(tmp_path):
    assert _planned(_marker(tmp_path, runner_nonce=OTHER)) is False


def test_a_missing_or_malformed_own_nonce_alerts(tmp_path):
    marker = _marker(tmp_path)
    assert _planned(marker, env=_env(None)) is False
    assert _planned(marker, env=_env("")) is False
    assert _planned(marker, env=_env("NOT-HEX")) is False
    assert _planned(marker, env=_env(OWN.upper())) is False  # only lowercase hex
    assert _planned(marker, env=_env(OWN + "0")) is False  # wrong length


def test_a_stale_marker_alerts(tmp_path):
    old = int(NOW.timestamp()) - int(SWAP_MARKER_TTL_SECONDS) - 1
    assert _planned(_marker(tmp_path, written_at=old)) is False


def test_a_marker_just_inside_the_ttl_is_still_planned(tmp_path):
    edge = int(NOW.timestamp()) - int(SWAP_MARKER_TTL_SECONDS)
    assert _planned(_marker(tmp_path, written_at=edge)) is True


def test_a_far_future_marker_alerts_but_small_skew_does_not(tmp_path):
    assert _planned(_marker(tmp_path, written_at=int(NOW.timestamp()) + 600)) is False
    assert _planned(_marker(tmp_path, written_at=int(NOW.timestamp()) + 2)) is True


@pytest.mark.parametrize(
    "written_at",
    [None, "1766376000", 1.5, True, [1], {"t": 1}],
)
def test_a_non_integer_timestamp_alerts(tmp_path, written_at):
    marker = _marker(tmp_path)
    body = json.loads(Path(marker).read_text())
    body["written_at"] = written_at
    Path(marker).write_text(json.dumps(body))
    assert _planned(marker) is False


def test_unreadable_or_non_json_or_oversized_alerts(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"\xff\xfe not json")
    assert _planned(str(bad)) is False
    listing = tmp_path / "listing.json"
    listing.write_text("[1, 2]")
    assert _planned(str(listing)) is False
    big = tmp_path / "big.json"
    big.write_text(" " * 5000 + "{}")
    assert _planned(str(big)) is False
    assert _planned(str(tmp_path)) is False  # a directory is not a marker


def test_a_naive_timestamp_is_a_programming_error_not_a_silent_planned_stop(tmp_path):
    with pytest.raises(ValueError):
        _planned(_marker(tmp_path), now=dt.datetime(2026, 12, 22, 4))


class _Channel:
    def __init__(self) -> None:
        self.sent: list[TrendAlert] = []

    async def send(self, alert: TrendAlert) -> bool:
        self.sent.append(alert)
        return True


@pytest.mark.asyncio
async def test_a_planned_stop_logs_and_never_reaches_the_channel():
    channel = _Channel()
    monitor = TrendRunMonitor(TrendAlerter(channel=channel, enabled=True))
    await monitor.stopped(operator=False, reason="sigterm", planned=True)
    assert channel.sent == []


@pytest.mark.asyncio
async def test_an_unplanned_sigterm_still_alerts_stopped():
    channel = _Channel()
    monitor = TrendRunMonitor(TrendAlerter(channel=channel, enabled=True))
    await monitor.stopped(operator=False, reason="sigterm")
    assert [a.kind for a in channel.sent] == [AlertKind.STOPPED]


def test_the_marker_is_only_ever_read_never_written():
    source = (
        Path(__file__)
        .parents[5]
        .joinpath("app/services/brokers/binance/trend/alerting.py")
        .read_text()
    )
    body = source.split("def _read_marker_bytes", 1)[1].split(
        "def planned_stop_record", 1
    )[0]
    assert "O_RDONLY" in body and "O_WRONLY" not in body and "O_CREAT" not in body
    assert "O_NONBLOCK" in body


# --- review round 1 (hk 9524): parser and signal-path hardening ----------------------------


def test_a_huge_integer_timestamp_is_refused_without_an_overflow(tmp_path):
    # Float conversion of a 401-digit integer overflows; integer arithmetic does not.
    assert _planned(_marker(tmp_path, written_at=10**400)) is False


def test_deeply_nested_json_is_refused_not_raised(tmp_path):
    # Guard, not a fail-before test: on CPython 3.13 the json recursion limit is above
    # 5000 levels and the 4 KiB cap allows at most ~2000 bracket levels, so this input
    # never reaches RecursionError. The test pins that the parser never raises here.
    path = tmp_path / "nested.json"
    text = "[" * 2000 + "]" * 2000
    assert len(text) <= 4096
    path.write_text(text)
    assert _planned(str(path)) is False


def test_a_fifo_with_no_writer_is_refused_without_blocking(tmp_path):
    import os
    import threading

    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    result: dict[str, bool] = {}
    worker = threading.Thread(
        target=lambda: result.setdefault("planned", _planned(str(fifo))), daemon=True
    )
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive(), "reading a FIFO must not block the signal callback"
    assert result == {"planned": False}


def test_a_marker_lookup_error_never_escapes_the_signal_path(monkeypatch):
    from scripts import binance_trend_demo

    def boom(**_kwargs):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(binance_trend_demo, "planned_swap_stop", boom)
    assert binance_trend_demo._planned_stop_at_signal("sigterm") is False


def test_the_planned_stop_record_is_one_json_line_that_alerts_nothing():
    import json

    from app.services.brokers.binance.trend.alerting import planned_stop_record

    line = planned_stop_record()
    assert "\n" not in line
    assert json.loads(line) == {
        "event": "planned_stop",
        "reason": "sigterm",
        "alert": False,
    }
