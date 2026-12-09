"""Manual commands for upbit-support-ladder-v1. No scheduler, no orders, no DB.

python -m research.upbit_support_ladder.cli fetch --root DIR --dataset perf|repro
python -m research.upbit_support_ladder.cli counts --root DIR
python -m research.upbit_support_ladder.cli develop --root DIR --out FILE
python -m research.upbit_support_ladder.cli test --root DIR --out FILE
python -m research.upbit_support_ladder.cli case --root DIR --repro-root DIR --out FILE
python -m research.upbit_support_ladder.cli report --results FILE --case FILE ...
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import fetch as fetch_mod
from .public_http import make_urllib_fetch, with_retries

# perf dataset window: ends at KST 2026-12-05 00:00 so no bar of the event day
# is ever on disk next to the performance data.
WINDOWS = {
    "perf": (
        datetime(2025, 6, 24, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 4, 15, 0, tzinfo=UTC),
    ),
    "repro": (
        datetime(2026, 12, 4, 15, 0, tzinfo=UTC),
        datetime(2026, 12, 8, 15, 0, tzinfo=UTC),
    ),
}
DEFAULT_MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP", "KRW-LINK")


def _cmd_fetch(args: argparse.Namespace) -> int:
    start, end = WINDOWS[args.dataset]
    fetch = with_retries(make_urllib_fetch(), attempts=6, base_delay=2.0)
    manifest = fetch_mod.collect(
        fetch,
        Path(args.root),
        start,
        end,
        markets=list(args.market or DEFAULT_MARKETS),
        dataset=f"upbit-support-ladder-{args.dataset}",
        workers=args.workers,
        pacer=fetch_mod.Pacer(args.interval),
        progress=lambda m: print(m, file=sys.stderr, flush=True),
    )
    print(
        f"markets={len(manifest['markets'])} failures={len(manifest['failures'])}",
        file=sys.stderr,
    )
    return 1 if manifest["failures"] else 0


REPO = Path(__file__).resolve().parents[2]
MANIFEST = REPO / "research/experiments/manifests/hk-8590-upbit-support-ladder.json"
REGISTRY = REPO / "research/experiments/registry.json"


def _cmd_counts(args: argparse.Namespace) -> int:
    from . import config as C
    from . import run

    prep = run.load_perf(Path(args.root))
    out = {
        "dev": run.counts(prep, C.DEV_START, C.DEV_END),
        "test": run.counts(prep, C.TEST_START, C.TEST_END),
    }
    print(json.dumps(out, sort_keys=True, indent=1, default=str))
    return 0


def _cmd_develop(args: argparse.Namespace) -> int:
    from . import run

    out = run.develop(Path(args.root))
    Path(args.out).write_bytes(run.canonical(out))
    print(json.dumps(out["primary"], sort_keys=True, indent=1))
    return 0


def _cmd_test(args: argparse.Namespace) -> int:
    from . import run

    results = run.test_look(
        Path(args.root),
        Path(args.out),
        Path(args.manifest or MANIFEST),
        Path(args.registry or REGISTRY),
    )
    print(json.dumps(results["test"]["primary"], sort_keys=True, indent=1))
    return 0


def _cmd_case(args: argparse.Namespace) -> int:
    from . import caseday, run

    out = caseday.reproduction(Path(args.root), Path(args.repro_root))
    Path(args.out).write_bytes(run.canonical(out))
    print(
        json.dumps(
            {
                "strict_events": out["strict"]["n_events"],
                "extended_events": out["extended"]["n_events"],
                "extended_skipped": out["extended"]["skipped"],
            },
            indent=1,
        )
    )
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    from . import report as R
    from . import run

    results = json.loads(Path(args.results).read_text())
    case = json.loads(Path(args.case).read_text()) if args.case else None
    manifest = Path(args.manifest or MANIFEST)
    sha = run.canonical_manifest_sha(manifest)
    spec = json.loads(manifest.read_text())
    dataset_sha = spec["hashes"]["dataset_full_manifest_sha256"]
    if results["manifest_sha256"] != sha:
        raise ValueError("results manifest hash does not match the selected manifest")
    if results["dataset_manifest_sha256"] != dataset_sha:
        raise ValueError("results dataset hash does not match the selected manifest")
    if case is not None and case["dataset_perf_sha256"] != dataset_sha:
        raise ValueError(
            "case performance dataset hash does not match the selected manifest"
        )
    kwargs = {
        "manifest_sha256": sha,
        "exploratory": spec.get("hypothesis_id") == run.HYPOTHESIS_ID
        and spec.get("version") == 1,
        "conclusion": Path(args.conclusion).read_text(),
        "commands": Path(args.commands).read_text(),
    }
    registered = args.registered_out
    Path(registered).write_text(R.render(results, case, **kwargs), encoding="utf-8")
    Path(args.out).write_text(
        R.render(results, case, registered_copy=Path(registered).as_posix(), **kwargs),
        encoding="utf-8",
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research.upbit_support_ladder.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_fetch = sub.add_parser("fetch")
    p_fetch.add_argument("--root", required=True)
    p_fetch.add_argument("--dataset", choices=sorted(WINDOWS), required=True)
    p_fetch.add_argument("--market", action="append")
    p_fetch.add_argument("--workers", type=int, default=4)
    p_fetch.add_argument("--interval", type=float, default=0.12)
    p_fetch.set_defaults(func=_cmd_fetch)
    p_counts = sub.add_parser("counts", help="event counts only, no arm simulation")
    p_counts.add_argument("--root", required=True)
    p_counts.set_defaults(func=_cmd_counts)
    p_dev = sub.add_parser("develop", help="arms on the development window only")
    p_dev.add_argument("--root", required=True)
    p_dev.add_argument("--out", required=True)
    p_dev.set_defaults(func=_cmd_develop)
    p_test = sub.add_parser("test", help="the single opening of the sealed test window")
    p_test.add_argument("--root", required=True)
    p_test.add_argument("--out", required=True)
    p_test.add_argument("--manifest")
    p_test.add_argument("--registry")
    p_test.set_defaults(func=_cmd_test)
    p_case = sub.add_parser(
        "case", help="frozen rules over KST 2026-12-05 (not performance)"
    )
    p_case.add_argument("--root", required=True, help="perf dataset root")
    p_case.add_argument("--repro-root", required=True)
    p_case.add_argument("--out", required=True)
    p_case.set_defaults(func=_cmd_case)
    p_rep = sub.add_parser("report", help="render the markdown report")
    p_rep.add_argument("--results", required=True)
    p_rep.add_argument("--case")
    p_rep.add_argument("--conclusion", required=True)
    p_rep.add_argument("--commands", required=True)
    p_rep.add_argument("--manifest")
    p_rep.add_argument(
        "--out", required=True, help="docs copy, without registry markers"
    )
    p_rep.add_argument(
        "--registered-out", required=True, help="registered copy, with the markers"
    )
    p_rep.set_defaults(func=_cmd_report)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
