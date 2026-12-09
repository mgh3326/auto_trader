"""hk 8591: the hk 6024 sealed window stays closed."""

from __future__ import annotations

import builtins
import gzip
import json
import os
import re
from datetime import date
from pathlib import Path

import pytest

from research.btc_1205_replay import sealed
from research.upbit_book_replay.records import format_ns


def _exercise_the_package(tmp_path: Path) -> None:
    """Everything this package does with recordings, on exploration-window fixtures."""
    d = tmp_path / "ex" / "upbit" / "2026-11-17"
    d.mkdir(parents=True)
    with gzip.open(d / "KRW-BTC.jsonl.gz", "wb") as fh:
        fh.write(_record("KRW-BTC", "2026-11-17T00:00:00Z"))
    list(
        sealed.guarded_iter_market(tmp_path / "ex", "KRW-BTC", [date(2026, 11, 17)], [])
    )
    with pytest.raises(sealed.SealedWindowError):
        list(
            sealed.guarded_iter_market(
                tmp_path / "ex", "KRW-BTC", [date(2026, 12, 5)], []
            )
        )


def test_this_package_leaves_the_hk_6024_registry_and_manifest_untouched(
    tmp_path: Path,
) -> None:
    """The look count is compared before/after against the same live snapshot, so the
    authorized first look (registry k=1) does not break this test; only a change made
    by this package does."""
    before_bytes = sealed.REGISTRY.read_bytes()
    before = sealed.registry_state()
    _exercise_the_package(tmp_path)
    after = sealed.registry_state()
    assert sealed.REGISTRY.read_bytes() == before_bytes
    assert after == before
    assert before["id"] == "HK-6024"
    # the registry still pins the manifest that pins the frozen replay files
    assert before["manifest_sha256"] == before["manifest_canonical_sha256"]
    assert sealed.frozen_hashes_hold() == []


def test_a_pinned_zero_look_registry_reads_as_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = {
        "hypotheses": [
            {
                "id": "HK-6024",
                "status": "sealed",
                "k": 0,
                "test_looks": [],
                "manifest": "research/experiments/manifests/hk-6024-upbit-book-replay.json",
                "manifest_sha256": "x",
            }
        ]
    }
    fake = tmp_path / "registry.json"
    fake.write_text(json.dumps(reg))
    monkeypatch.setattr(sealed, "REGISTRY", fake)
    # the manifest path is relative to the repo root and still real
    state = sealed.registry_state()
    assert (state["k"], state["looks"]) == (0, 0)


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


class OpenSpy:
    """Records every way a recording could be opened: os.open (also relative to a directory
    descriptor), open, gzip.open and Path reads, as (kind, name) pairs."""

    DAY = re.compile(r"^\d{4}-\d\d-\d\d$")

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.events: list[tuple[str, str]] = []
        real = {
            "os.open": os.open,
            "builtins.open": builtins.open,
            "gzip.open": gzip.open,
            "read_bytes": Path.read_bytes,
            "path_open": Path.open,
        }

        def note(kind: str, path) -> None:  # noqa: ANN001
            name = Path(str(path)).name
            if "KRW-BTC.jsonl" in name or self.DAY.match(name):
                self.events.append((kind, name))

        def os_open(path, *a, **k):  # noqa: ANN001
            note("os.open", path)
            return real["os.open"](path, *a, **k)

        def b_open(path, *a, **k):  # noqa: ANN001
            note("open", path)
            return real["builtins.open"](path, *a, **k)

        def g_open(path, *a, **k):  # noqa: ANN001
            note("gzip.open", path)
            return real["gzip.open"](path, *a, **k)

        def read_bytes(self_path):  # noqa: ANN001
            note("read_bytes", self_path)
            return real["read_bytes"](self_path)

        def path_open(self_path, *a, **k):  # noqa: ANN001
            note("path_open", self_path)
            return real["path_open"](self_path, *a, **k)

        mp.setattr(os, "open", os_open)
        mp.setattr(builtins, "open", b_open)
        mp.setattr(gzip, "open", g_open)
        mp.setattr(Path, "read_bytes", read_bytes)
        mp.setattr(Path, "open", path_open)

    def clear(self) -> None:
        self.events.clear()

    def day_opens(self) -> set[str]:
        return {n for k, n in self.events if k == "os.open" and self.DAY.match(n)}

    def recording_kinds(self) -> list[str]:
        return [k for k, n in self.events if "KRW-BTC.jsonl" in n]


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
    spy = OpenSpy(monkeypatch)
    hashes: dict[str, str] = {}
    events = list(
        sealed.guarded_iter_market(
            tmp_path, "KRW-BTC", [date(2026, 11, 17), date(2026, 11, 18)], [], hashes
        )
    )
    assert len(events) == 2
    assert spy.day_opens() == {"2026-11-17", "2026-11-18"}
    assert set(hashes) == {"2026-11-17", "2026-11-18"}
    spy.clear()
    with pytest.raises(sealed.SealedWindowError):
        list(
            sealed.guarded_iter_market(
                tmp_path, "KRW-BTC", [date(2026, 11, 17), date(2026, 12, 5)], []
            )
        )
    assert spy.events == []  # not even a directory was opened


def test_the_recording_hash_is_of_the_bytes_decoded_and_the_file_is_opened_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    d = tmp_path / "upbit" / "2026-11-17"
    d.mkdir(parents=True)
    path = d / "KRW-BTC.jsonl.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(_record("KRW-BTC", "2026-11-17T00:00:00Z"))
    want = hashlib.sha256(path.read_bytes()).hexdigest()
    spy = OpenSpy(monkeypatch)
    hashes: dict[str, str] = {}
    list(
        sealed.guarded_iter_market(
            tmp_path, "KRW-BTC", [date(2026, 11, 17)], [], hashes
        )
    )
    assert hashes["2026-11-17"] == want
    # one handle: a single O_NOFOLLOW os.open, no second read of the pathname
    assert spy.recording_kinds() == ["os.open"]
    # a full replay run hashes what it replayed, again with a single open per day
    spy.clear()
    from research.btc_1205_replay import level_fill as L

    _, meta = L.run(
        tmp_path,
        first_day=date(2026, 11, 17),
        last_day=date(2026, 11, 17),
        life_s=3600,
        step_s=900,
    )
    assert meta["recording_sha256"]["2026-11-17"] == want
    assert spy.recording_kinds() == ["os.open"]


def test_a_hard_link_to_a_sealed_recording_is_refused(tmp_path: Path) -> None:
    root, sealed_dir = _fixture_tree(tmp_path)
    day = root / "upbit" / "2026-11-17"
    day.mkdir()
    os.link(sealed_dir / "KRW-BTC.jsonl.gz", day / "KRW-BTC.jsonl.gz")
    with pytest.raises(sealed.SealedWindowError, match="single-link"):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))


def test_a_fill_run_over_the_exploration_window_opens_only_unsealed_recorder_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research.btc_1205_replay import level_fill as L

    for day in ("2026-11-16", "2026-11-17", "2026-11-24", "2026-11-30", "2026-12-05"):
        d = tmp_path / "upbit" / day
        d.mkdir(parents=True)
        with gzip.open(d / "KRW-BTC.jsonl.gz", "wb") as fh:
            fh.write(_record("KRW-BTC", f"{day}T00:00:00Z"))
    spy = OpenSpy(monkeypatch)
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
    opened = spy.day_opens()
    assert opened.isdisjoint({"2026-11-30", "2026-12-05"})
    assert max(opened) == "2026-11-24" and "2026-11-16" in opened
    # only the three exploration files exist here and only they were opened as files
    assert spy.recording_kinds() == ["os.open"] * 3


def test_a_fill_run_that_would_need_a_sealed_day_is_refused_before_any_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from research.btc_1205_replay import level_fill as L

    spy = OpenSpy(monkeypatch)
    with pytest.raises(sealed.SealedWindowError):
        L.run(
            tmp_path,
            first_day=date(2026, 11, 29),
            last_day=date(2026, 11, 29),
            life_s=3600,
            step_s=900,
        )  # reads 11-28..11-30: 11-30 is the first sealed day
    assert spy.recording_kinds() == []


def _fixture_tree(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "ex"
    sealed_dir = tmp_path / "elsewhere" / "upbit" / "2026-12-05"
    sealed_dir.mkdir(parents=True)
    with gzip.open(sealed_dir / "KRW-BTC.jsonl.gz", "wb") as fh:
        fh.write(_record("KRW-BTC", "2026-12-05T00:00:00Z"))
    (root / "upbit").mkdir(parents=True)
    return root, sealed_dir


def test_an_allowed_day_file_that_is_a_symlink_to_a_sealed_recording_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sealed_dir = _fixture_tree(tmp_path)
    day = root / "upbit" / "2026-11-17"
    day.mkdir()
    (day / "KRW-BTC.jsonl.gz").symlink_to(sealed_dir / "KRW-BTC.jsonl.gz")
    spy = OpenSpy(monkeypatch)
    with pytest.raises(sealed.SealedWindowError):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))
    assert set(spy.recording_kinds()) <= {
        "os.open"
    }  # the refused O_NOFOLLOW attempt only


def test_an_allowed_day_directory_that_is_a_symlink_to_a_sealed_day_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sealed_dir = _fixture_tree(tmp_path)
    (root / "upbit" / "2026-11-17").symlink_to(sealed_dir, target_is_directory=True)
    spy = OpenSpy(monkeypatch)
    with pytest.raises(sealed.SealedWindowError):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))
    assert spy.recording_kinds() == []


def test_a_symlinked_recording_root_component_is_refused(tmp_path: Path) -> None:
    root, sealed_dir = _fixture_tree(tmp_path)
    (root / "upbit").rmdir()
    (root / "upbit").symlink_to(sealed_dir.parent, target_is_directory=True)
    (sealed_dir.parent / "2026-11-17").mkdir()
    with gzip.open(sealed_dir.parent / "2026-11-17" / "KRW-BTC.jsonl.gz", "wb") as fh:
        fh.write(_record("KRW-BTC", "2026-11-17T00:00:00Z"))
    with pytest.raises(sealed.SealedWindowError):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))


def _ancestor_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """root with an approved 11-17 recording, and a sealed 12-05 recording elsewhere."""
    root, sealed_dir = _fixture_tree(tmp_path)
    day = root / "upbit" / "2026-11-17"
    day.mkdir()
    with gzip.open(day / "KRW-BTC.jsonl.gz", "wb") as fh:
        fh.write(_record("KRW-BTC", "2026-11-17T00:00:00Z"))
    return root, day, sealed_dir


def test_an_ancestor_swapped_for_a_link_before_it_is_opened_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, day, sealed_dir = _ancestor_tree(tmp_path)
    real_open = os.open
    swapped: list[bool] = []

    def swap_then_open(path, *a, **k):  # noqa: ANN001
        if str(path) == "2026-11-17" and not swapped:  # between "upbit" and the day dir
            day.rename(day.with_name("moved"))
            day.symlink_to(sealed_dir, target_is_directory=True)
            swapped.append(True)
        return real_open(path, *a, **k)

    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(sealed.SealedWindowError):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))
    assert swapped


def test_an_ancestor_swapped_after_its_descriptor_is_held_cannot_redirect_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, day, sealed_dir = _ancestor_tree(tmp_path)
    real_open = os.open
    swapped: list[bool] = []

    def swap_after_day_dir_opened(path, *a, **k):  # noqa: ANN001
        if str(path).startswith("KRW-BTC.jsonl") and not swapped:
            day.rename(
                day.with_name("moved")
            )  # the day folder path now leads elsewhere
            day.symlink_to(sealed_dir, target_is_directory=True)
            swapped.append(True)
        return real_open(path, *a, **k)

    monkeypatch.setattr(os, "open", swap_after_day_dir_opened)
    events = list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))
    assert swapped
    # the held directory descriptor still names the approved folder: 11-17 content, not 12-05
    assert len(events) == 1 and format_ns(events[0].at).startswith("2026-11-17")


def test_a_market_path_outside_the_requested_day_is_refused_before_recording_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, day, _ = _ancestor_tree(tmp_path)
    other_day = day.with_name("2026-11-18")
    other_day.mkdir()
    (other_day / "KRW-BTC.jsonl.gz").write_bytes(
        (day / "KRW-BTC.jsonl.gz").read_bytes()
    )
    spy = OpenSpy(monkeypatch)
    with pytest.raises(sealed.SealedWindowError, match="requested day"):
        list(
            sealed.guarded_iter_market(
                root, str(other_day / "KRW-BTC"), [date(2026, 11, 17)], []
            )
        )
    assert spy.recording_kinds() == []
