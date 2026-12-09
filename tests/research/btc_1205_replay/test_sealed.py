"""hk 8591: the hk 6024 sealed window stays closed."""

from __future__ import annotations

import builtins
import gzip
import json
from datetime import date
from pathlib import Path

import pytest

from research.btc_1205_replay import sealed

# hk 6024 registry baseline when this package was written. If a look is ever
# opened legitimately (on or after 2026-12-15T01:00Z, by the hk 6024 CLI), update
# these two numbers in that PR - this package must never be the thing that moves them.
BASELINE_K = 0
BASELINE_LOOKS = 0


def test_registry_look_count_is_unchanged() -> None:
    state = sealed.registry_state()
    assert state["id"] == "HK-6024"
    assert state["status"] == "sealed"
    assert (state["k"], state["looks"]) == (BASELINE_K, BASELINE_LOOKS)
    # the registry still pins the manifest that pins the frozen replay files
    assert state["manifest_sha256"] == state["manifest_canonical_sha256"]
    assert sealed.frozen_hashes_hold() == []


def test_no_module_of_this_package_writes_the_registry() -> None:
    root = Path(sealed.__file__).parent
    for path in root.glob("*.py"):
        text = path.read_text()
        if path.name == "sealed.py":
            # reads the registry; never writes anything
            assert ".write_text(" not in text and ".write_bytes(" not in text
        else:
            assert "registry.json" not in text


@pytest.mark.parametrize(
    "day",
    [date(2026, 11, 30), date(2026, 12, 5), date(2026, 12, 13), date(2026, 12, 14)],
)
def test_sealed_days_are_refused(day: date) -> None:
    assert sealed.is_sealed(day)
    with pytest.raises(sealed.SealedWindowError):
        sealed.assert_unsealed([day])


def test_unsealed_exploration_days_pass() -> None:
    sealed.assert_unsealed(sealed.unsealed_days(date(2026, 11, 16), date(2026, 11, 24)))


def _record(market: str, received: str) -> bytes:
    return (
        json.dumps({"kind": "heartbeat", "market": market, "received_at": received})
        + "\n"
    ).encode()


def test_guard_opens_no_file_for_a_sealed_day_and_reads_only_unsealed_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a recording root that DOES contain sealed-window files, including 12-05
    for day in ("2026-11-17", "2026-11-18", "2026-11-30", "2026-12-05", "2026-12-13"):
        d = tmp_path / "upbit" / day
        d.mkdir(parents=True)
        with gzip.open(d / "KRW-BTC.jsonl.gz", "wb") as fh:
            fh.write(_record("KRW-BTC", f"{day}T00:00:00Z"))

    opened: list[str] = []
    real_gzip_open, real_open = gzip.open, builtins.open

    def spy_gzip(path, *a, **k):  # noqa: ANN001
        opened.append(str(path))
        return real_gzip_open(path, *a, **k)

    def spy_open(path, *a, **k):  # noqa: ANN001
        opened.append(str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr(gzip, "open", spy_gzip)
    monkeypatch.setattr(builtins, "open", spy_open)

    # unsealed days are read
    events = list(
        sealed.guarded_iter_market(
            tmp_path, "KRW-BTC", [date(2026, 11, 17), date(2026, 11, 18)], []
        )
    )
    assert len(events) == 2

    # a request that includes any sealed day raises before opening a single file
    opened.clear()
    with pytest.raises(sealed.SealedWindowError):
        list(
            sealed.guarded_iter_market(
                tmp_path,
                "KRW-BTC",
                [date(2026, 11, 17), date(2026, 12, 5)],
                [],
            )
        )
    assert opened == []
    assert not any("2026-11-30" in p or "2026-12-" in p for p in opened)


def test_a_fill_run_over_the_exploration_window_opens_only_unsealed_recorder_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research.btc_1205_replay import level_fill as L

    for day in ("2026-11-16", "2026-11-17", "2026-11-24", "2026-11-30", "2026-12-05"):
        d = tmp_path / "upbit" / day
        d.mkdir(parents=True)
        with gzip.open(d / "KRW-BTC.jsonl.gz", "wb") as fh:
            fh.write(_record("KRW-BTC", f"{day}T00:00:00Z"))
    opened: list[str] = []
    real = gzip.open

    def spy(path, *a, **k):  # noqa: ANN001
        opened.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(gzip, "open", spy)
    _, meta = L.run(
        tmp_path,
        first_day=date(2026, 11, 17),
        last_day=date(2026, 11, 23),
        life_s=3600,
        step_s=900,
    )
    assert (
        meta["days_read"][0] == "2026-11-16" and meta["days_read"][-1] == "2026-11-24"
    )
    assert opened and all(
        "2026-11-30" not in p and "2026-12-05" not in p for p in opened
    )
    assert {Path(p).parent.name for p in opened} <= {
        "2026-11-16",
        "2026-11-17",
        "2026-11-24",
    }


def test_a_fill_run_that_would_need_a_sealed_day_is_refused_before_any_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research.btc_1205_replay import level_fill as L

    opened: list[str] = []
    monkeypatch.setattr(gzip, "open", lambda p, *a, **k: opened.append(str(p)))
    with pytest.raises(sealed.SealedWindowError):
        L.run(
            tmp_path,
            first_day=date(2026, 11, 29),
            last_day=date(2026, 11, 29),
            life_s=3600,
            step_s=900,
        )  # reads 11-28..11-30: 11-30 is the first sealed day
    assert opened == []
