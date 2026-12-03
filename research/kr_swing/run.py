"""CLI: ``python -m research.kr_swing.run report --export-dir ... --private-dir ...``.

``--confirm-diagnostic-look`` is required to read 2023-2024; without it the
run is exploration only and the diagnostic report is not written.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from research.kr_swing import config as C
from research.kr_swing.data import load_panel, read_manifest_pins
from research.kr_swing.replay import SplitResult, evaluate_split
from research.kr_swing.report import (
    DIAGNOSTIC_REPORT,
    EXPLORATION_REPORT,
    MANIFEST_PATH,
    REPO_ROOT,
    diagnostic_report,
    exploration_report,
    manifest_hash,
)

_PRIVATE_COLUMNS = (
    "split",
    "group",
    "symbol",
    "session",
    "status",
    "reason",
    "entry",
    "close_signal",
    "d1",
    "d1_state",
    "d5",
    "d5_state",
    "d20",
    "d20_state",
    "touch",
    "window_state",
    "unknown_bars",
    "mfe",
    "mae",
    "prior_missing",
)


class PrivateDirInsideRepo(ValueError):
    pass


def check_private_dir(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    root = REPO_ROOT.resolve()
    if resolved == root or root in resolved.parents:
        raise PrivateDirInsideRepo(f"--private-dir {resolved} is inside the repository")
    return resolved


def _code_sha() -> str:
    try:
        sha = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha} (tree clean: {not dirty})"


def _write_private(private: Path, result: SplitResult) -> None:
    private.mkdir(parents=True, exist_ok=True)
    path = private / f"kr_swing_signals_{result.name}.csv"
    if path.exists():
        raise FileExistsError(f"{path} exists; refusing to overwrite")
    result.rows.loc[:, list(_PRIVATE_COLUMNS)].to_csv(path, index=False)


def _write_new(path: Path, text: str) -> None:
    if path.exists():
        raise FileExistsError(f"{path} exists; refusing to overwrite")
    path.write_text(text, encoding="utf-8")


def report(args: argparse.Namespace) -> int:
    private = check_private_dir(args.private_dir)
    pins = read_manifest_pins(MANIFEST_PATH)
    digest = manifest_hash()
    code = _code_sha()
    out_dir: Path = args.out_dir
    # Every destination is checked before anything is written, so a collision
    # (the default out-dir already holds the committed reports) fails early.
    targets = [
        private / f"kr_swing_signals_{C.SPLITS_ORDER[0]}.csv",
        out_dir / EXPLORATION_REPORT,
    ]
    if args.confirm_diagnostic_look:
        targets += [
            private / f"kr_swing_signals_{C.SPLITS_ORDER[1]}.csv",
            out_dir / DIAGNOSTIC_REPORT,
        ]
    taken = [str(t) for t in targets if t.exists()]
    if taken:
        raise FileExistsError(f"refusing to overwrite: {', '.join(taken)}")
    out_dir.mkdir(parents=True, exist_ok=True)

    start, end = C.SPLITS["exploration"]
    panel, identity = load_panel(args.export_dir, last_session=end, pins=pins)
    ident = {
        "parquet_sha256": identity.parquet_sha256,
        "manifest_sha256": identity.manifest_sha256,
    }
    result = evaluate_split(panel, "exploration", start, end)
    _write_private(private, result)
    _write_new(
        out_dir / EXPLORATION_REPORT, exploration_report(result, ident, digest, code)
    )

    if args.confirm_diagnostic_look:
        d_start, d_end = C.SPLITS["diagnostic"]
        panel, _ = load_panel(
            args.export_dir, last_session=d_end, allow_diagnostic=True, pins=pins
        )
        d_result = evaluate_split(panel, "diagnostic", d_start, d_end)
        _write_private(private, d_result)
        _write_new(
            out_dir / DIAGNOSTIC_REPORT,
            diagnostic_report(d_result, ident, digest, code),
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research.kr_swing.run")
    sub = parser.add_subparsers(dest="cmd", required=True)
    rep = sub.add_parser("report")
    rep.add_argument("--export-dir", type=Path, required=True)
    rep.add_argument("--private-dir", type=Path, required=True)
    rep.add_argument(
        "--out-dir", type=Path, default=REPO_ROOT / "research/experiments/reports"
    )
    rep.add_argument("--confirm-diagnostic-look", action="store_true")
    rep.set_defaults(func=report)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
