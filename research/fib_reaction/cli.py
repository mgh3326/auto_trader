"""Manual CLI: data manifest, counts, exploration, the sealed test look, report."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import config as C
from . import run as R

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parents[1]
DATA_MANIFEST = PACKAGE / "data_manifest.json"
MANIFEST = REPO / "research/experiments/manifests/hk-8846-fib-reaction.json"
REGISTRY = REPO / "research/experiments/registry.json"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fib_reaction")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("data-manifest", "counts", "explore", "test", "verify"):
        s = sub.add_parser(name)
        s.add_argument(
            "--root", required=True, type=Path, help="Binance archive artifact root"
        )
        if name in ("explore", "test"):
            s.add_argument("--out", required=True, type=Path)
    args = p.parse_args(argv)
    if args.cmd == "data-manifest":
        DATA_MANIFEST.write_bytes(R.canonical(R.build_data_manifest(args.root)))
        print(R.file_sha256(DATA_MANIFEST))
    elif args.cmd == "counts":
        print(
            json.dumps(
                R.counts(args.root, C.EXPLORE_START, C.EXPLORE_END),
                indent=1,
                sort_keys=True,
            )
        )
    elif args.cmd == "explore":
        args.out.write_bytes(R.canonical(R.explore(args.root)))
    elif args.cmd == "verify":
        print(
            R.verify_registration(
                args.root, MANIFEST, REGISTRY, DATA_MANIFEST, allow_counted=True
            )
        )
    else:
        R.test_look(args.root, args.out, MANIFEST, REGISTRY, DATA_MANIFEST)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
