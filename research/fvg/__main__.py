"""Manual counts, exploration and single-look commands for hk 8916."""

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from research.fib_reaction.run import (
    canonical,
    canonical_manifest_sha,
    file_sha256,
    verify_dataset,
)
from research.order_block import config as C
from research.order_block.run import DATA_MANIFEST, DEPENDENCIES, REPO
from research.order_block.run import FROZEN_FILES as OB_FILES

from .study import collect, explore, summarize

HYPOTHESIS = "HK-8916-fvg"
REGISTRY = REPO / "research/experiments/registry.json"
MANIFEST = REGISTRY.parent / "manifests/hk-8916-fvg.json"
PACKAGE = Path(__file__).resolve().parent
PINNED = [
    *(PACKAGE / name for name in ("PREREG.md", "__main__.py", "detect.py", "study.py")),
    *(REPO / "research/order_block" / name for name in OB_FILES),
    *DEPENDENCIES.values(),
    DATA_MANIFEST,
]


def pins() -> dict[str, str]:
    return {
        f"file:{path.relative_to(REPO).as_posix()}": file_sha256(path)
        for path in PINNED
    }


def registered() -> str:
    sha = canonical_manifest_sha(MANIFEST)
    manifest = json.loads(MANIFEST.read_text())
    registry = json.loads(REGISTRY.read_text())
    entry = next(item for item in registry["hypotheses"] if item["id"] == HYPOTHESIS)
    if (
        manifest["status"] != "sealed"
        or manifest["hypothesis_id"] != HYPOTHESIS
        or entry["manifest_sha256"] != sha
        or {k: v for k, v in manifest["hashes"].items() if k.startswith("file:")}
        != pins()
    ):
        raise RuntimeError("the manifest, registered hash or frozen files differ")
    return sha


def test_once(root: Path, out: Path, sha: str) -> None:
    registry = json.loads(REGISTRY.read_text())
    entry = next(item for item in registry["hypotheses"] if item["id"] == HYPOTHESIS)
    if entry["status"] != "sealed" or entry["k"] or entry["test_looks"]:
        raise RuntimeError(
            "the registry already counts a look or the trial is not sealed"
        )
    claims = Path.home() / ".local/state/fvg/test-looks"
    claims.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (claims / f"{sha}.claim").open("x") as claim:
        claim.write(datetime.now(UTC).isoformat() + "\n")
        claim.flush()
        os.fsync(claim.fileno())
    fd = os.open(claims, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    rows, audit = collect(root, C.TEST_START, C.TEST_END, counts_only=False)
    out.write_bytes(
        canonical(
            {
                "test": summarize(rows),
                "audit": audit,
                "manifest_sha256": sha,
            }
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="fvg")
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("counts", "verify", "explore", "test"):
        cmd = modes.add_parser(mode)
        cmd.add_argument("--root", required=True, type=Path)
        if mode in ("explore", "test"):
            cmd.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    verify_dataset(args.root, DATA_MANIFEST)
    if args.mode == "counts":
        _, audit = collect(args.root, C.EXPLORE_START, C.EXPLORE_END, counts_only=True)
        print(canonical(audit).decode(), end="")
        return
    sha = registered()
    if args.mode == "verify":
        print(sha)
    elif args.mode == "explore":
        args.out.write_bytes(canonical(explore(args.root)))
    else:
        if args.out.exists() or not args.out.parent.is_dir():
            parser.error("--out must be a new file in an existing directory")
        test_once(args.root, args.out, sha)


if __name__ == "__main__":
    main()
