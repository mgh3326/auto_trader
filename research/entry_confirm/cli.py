"""Manual CLI: explore, the single test look, verify (hk 8853)."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import run as R

MANIFEST = R.REPO / "research/experiments/manifests/hk-8853-entry-confirm.json"
REGISTRY = R.REPO / "research/experiments/registry.json"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="entry_confirm")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("explore", "test", "verify"):
        s = sub.add_parser(name)
        s.add_argument(
            "--root", required=True, type=Path, help="Binance archive artifact root"
        )
        if name in ("explore", "test"):
            s.add_argument("--out", required=True, type=Path)
    args = p.parse_args(argv)
    if args.cmd == "explore":
        args.out.write_bytes(R.canonical(R.explore(args.root)))
    elif args.cmd == "verify":
        print(R.verify_registration(args.root, MANIFEST, REGISTRY, allow_counted=True))
    else:
        R.test_look(args.root, args.out, MANIFEST, REGISTRY)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
