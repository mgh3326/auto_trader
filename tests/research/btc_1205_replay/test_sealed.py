"""hk 8591: the hk 6024 sealed window stays closed."""

from __future__ import annotations

import builtins
import gzip
import json
import os
from datetime import date
from pathlib import Path

import pytest

from research.btc_1205_replay import sealed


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
    """Records every way a recording could be opened: os.open, open, gzip.open, Path reads."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.paths: list[str] = []
        real = {
            "os.open": os.open,
            "builtins.open": builtins.open,
            "gzip.open": gzip.open,
            "read_bytes": Path.read_bytes,
            "path_open": Path.open,
        }

        self.kinds: list[str] = []

        def note(path, kind: str = "") -> None:  # noqa: ANN001
            text = str(path)
            if "/upbit/" in text:
                self.paths.append(text)
                self.kinds.append(kind)

        def os_open(path, *a, **k):  # noqa: ANN001
            note(path, "os.open")
            return real["os.open"](path, *a, **k)

        def b_open(path, *a, **k):  # noqa: ANN001
            note(path, "open")
            return real["builtins.open"](path, *a, **k)

        def g_open(path, *a, **k):  # noqa: ANN001
            note(path, "gzip.open")
            return real["gzip.open"](path, *a, **k)

        def read_bytes(self_path):  # noqa: ANN001
            note(self_path, "read_bytes")
            return real["read_bytes"](self_path)

        def path_open(self_path, *a, **k):  # noqa: ANN001
            note(self_path, "path_open")
            return real["path_open"](self_path, *a, **k)

        mp.setattr(os, "open", os_open)
        mp.setattr(builtins, "open", b_open)
        mp.setattr(gzip, "open", g_open)
        mp.setattr(Path, "read_bytes", read_bytes)
        mp.setattr(Path, "open", path_open)

    def clear(self) -> None:
        self.paths.clear()
        self.kinds.clear()

    def recording_opens(self) -> list[str]:
        return [p for p in self.paths if "KRW-BTC.jsonl" in p]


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
    assert {Path(p).parent.name for p in spy.recording_opens()} == {
        "2026-11-17",
        "2026-11-18",
    }
    assert set(hashes) == {"2026-11-17", "2026-11-18"}
    spy.clear()
    with pytest.raises(sealed.SealedWindowError):
        list(
            sealed.guarded_iter_market(
                tmp_path, "KRW-BTC", [date(2026, 11, 17), date(2026, 12, 5)], []
            )
        )
    assert spy.recording_opens() == []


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
    assert [k for p, k in zip(spy.paths, spy.kinds, strict=True) if "KRW-BTC" in p] == [
        "os.open"
    ]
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
    assert [k for p, k in zip(spy.paths, spy.kinds, strict=True) if "KRW-BTC" in p] == [
        "os.open"
    ]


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
    opened = spy.recording_opens()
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

    spy = OpenSpy(monkeypatch)
    with pytest.raises(sealed.SealedWindowError):
        L.run(
            tmp_path,
            first_day=date(2026, 11, 29),
            last_day=date(2026, 11, 29),
            life_s=3600,
            step_s=900,
        )  # reads 11-28..11-30: 11-30 is the first sealed day
    assert spy.recording_opens() == []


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
    assert spy.recording_opens() == []


def test_an_allowed_day_directory_that_is_a_symlink_to_a_sealed_day_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sealed_dir = _fixture_tree(tmp_path)
    (root / "upbit" / "2026-11-17").symlink_to(sealed_dir, target_is_directory=True)
    spy = OpenSpy(monkeypatch)
    with pytest.raises(sealed.SealedWindowError):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))
    assert spy.recording_opens() == []


def test_a_symlinked_recording_root_component_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sealed_dir = _fixture_tree(tmp_path)
    (root / "upbit").rmdir()
    (root / "upbit").symlink_to(sealed_dir.parent, target_is_directory=True)
    # upbit/2026-11-17 does not exist behind the link, so nothing is read ...
    assert (
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))[
            0
        ].kind
        == "gap"
    )
    # ... and the link itself is refused as soon as an allowed day exists behind it
    (sealed_dir.parent / "2026-11-17").mkdir()
    with gzip.open(sealed_dir.parent / "2026-11-17" / "KRW-BTC.jsonl.gz", "wb") as fh:
        fh.write(_record("KRW-BTC", "2026-11-17T00:00:00Z"))
    with pytest.raises(sealed.SealedWindowError):
        list(sealed.guarded_iter_market(root, "KRW-BTC", [date(2026, 11, 17)], []))
