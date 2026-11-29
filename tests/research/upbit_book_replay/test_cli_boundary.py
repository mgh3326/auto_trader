from __future__ import annotations

import ast
import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

from research.upbit_book_replay import cli
from tests.research.upbit_book_replay.fixture import ASKS, BIDS, book, lines, trade

PKG = Path(cli.__file__).resolve().parent
ALLOWED_TOP = {
    "__future__",
    "argparse",
    "collections",
    "csv",
    "dataclasses",
    "datetime",
    "decimal",
    "gzip",
    "hashlib",
    "heapq",
    "itertools",
    "json",
    "pathlib",
    "sys",
    "typing",
    "numpy",
    "research",
}


def test_package_imports_only_stdlib_numpy_and_itself() -> None:
    for path in PKG.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for n in names:
                assert n.split(".")[0] in ALLOWED_TOP, f"{path.name} imports {n}"
                if n.startswith("research"):
                    assert n.startswith("research.upbit_book_replay"), (
                        f"{path.name} imports {n}"
                    )


def test_manifest_pins_the_frozen_files() -> None:
    assert cli.pinned_hashes() == cli.frozen_hashes()


def _recording(root: Path) -> None:
    d = root / "upbit" / "2026-11-17"
    d.mkdir(parents=True)
    recs = [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS), trade(10, 2998, 999, "ASK")]
    recs += [book(s, BIDS, ASKS) for s in range(30, 3600, 30)]
    with gzip.open(d / "KRW-XRP.jsonl.gz", "wb") as fh:
        fh.writelines(lines(recs))


def test_explore_writes_descriptive_outputs(tmp_path: Path) -> None:
    rec, out = tmp_path / "rec", tmp_path / "out"
    _recording(rec)
    assert (
        cli.main(
            [
                "explore",
                "--rec-root",
                str(rec),
                "--out",
                str(out),
                "--markets",
                "KRW-XRP",
            ]
        )
        == 0
    )
    summary = json.loads((out / "summary.json").read_text())
    m = summary["markets"]["KRW-XRP"]
    assert "2026-11-16" in m["missing_days"] and m["decisions"]["valid"] >= 1
    assert {p["verdict"] for p in summary["paired"]} == {"descriptive_only"}
    files = json.loads((out / "input_manifest.json").read_text())["files"]
    assert [f["file"] for f in files] == ["upbit/2026-11-17/KRW-XRP.jsonl.gz"]
    with gzip.open(out / "episodes.csv.gz", "rt") as fh:
        assert fh.readline().startswith("market,tau,day")


def test_refusals(tmp_path: Path, monkeypatch) -> None:
    rec = tmp_path / "rec"
    _recording(rec)
    assert cli.main(["explore", "--rec-root", str(rec), "--out", str(rec / "o")]) == 2
    assert (
        cli.main(
            ["explore", "--rec-root", str(rec), "--out", str(cli.REPO_ROOT / "tmp-out")]
        )
        == 2
    )
    assert (
        cli.main(
            [
                "explore",
                "--rec-root",
                str(rec),
                "--out",
                str(tmp_path / "o"),
                "--markets",
                "KRW-DOGE",
            ]
        )
        == 2
    )
    assert (
        cli.main(
            [
                "explore",
                "--rec-root",
                str(tmp_path / "nope"),
                "--out",
                str(tmp_path / "o"),
            ]
        )
        == 2
    )
    assert cli.main(["test", "--rec-root", str(rec), "--out", str(tmp_path / "t")]) == 2
    monkeypatch.setattr(cli, "TEST_OPENS_AT", datetime(2999, 1, 1, tzinfo=UTC))
    assert (
        cli.main(
            [
                "test",
                "--rec-root",
                str(rec),
                "--out",
                str(tmp_path / "t"),
                "--confirm-test-look",
            ]
        )
        == 2
    )
    monkeypatch.setattr(cli, "TEST_OPENS_AT", datetime(2000, 1, 1, tzinfo=UTC))
    done = tmp_path / "t2"
    done.mkdir()
    (done / "test_look.done").write_text("x")
    assert (
        cli.main(
            ["test", "--rec-root", str(rec), "--out", str(done), "--confirm-test-look"]
        )
        == 2
    )
    assert not (tmp_path / "t" / "test_look.done").exists()


def test_windows_match_the_preregistration() -> None:
    text = (PKG / "PREREG.md").read_text()
    assert "2026-11-17 ~ 2026-11-23" in text and "2026-11-30 ~ 2026-12-13" in text
    assert (
        cli.EXPLORE_WINDOW[0].isoformat() == "2026-11-17"
        and cli.TEST_WINDOW[1].isoformat() == "2026-12-13"
    )


def test_out_through_a_symlinked_recording_tree_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "data" / "upbit"
    real.mkdir(parents=True)
    rec = tmp_path / "rec"
    rec.mkdir()
    (rec / "upbit").symlink_to(real)
    assert cli.main(["explore", "--rec-root", str(rec), "--out", str(real / "x")]) == 2


def test_test_needs_exactly_one_registered_look(tmp_path: Path, monkeypatch) -> None:
    reg = json.loads(cli.REGISTRY.read_text())
    (entry,) = [e for e in reg["hypotheses"] if e["id"] == cli.HYPOTHESIS_ID]
    assert entry["k"] == 0
    assert "exactly one test look" in (cli.registered_look_error() or "")
    look = {
        "seq": 1,
        "at": "2026-12-15",
        "manifest_sha256": entry["manifest_sha256"],
        "report": "r.md",
        "report_sha256": "0" * 64,
    }
    entry.update(k=1, test_looks=[look])
    fake = tmp_path / "registry.json"
    fake.write_text(json.dumps(reg))
    monkeypatch.setattr(cli, "REGISTRY", fake)
    assert cli.registered_look_error() is None
    entry.update(k=2, test_looks=[look, dict(look, seq=2)])
    fake.write_text(json.dumps(reg))
    assert cli.registered_look_error() is not None
