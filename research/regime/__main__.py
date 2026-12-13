"""Manual preregistration and one-look entry point for hk 8922."""

import argparse
import json
import os
import subprocess
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from research.fib_reaction.bars import epoch
from research.fib_reaction.run import (
    canonical,
    canonical_manifest_sha,
    file_sha256,
    verify_dataset,
)
from research.fvg.__main__ import PINNED
from research.fvg.detect import CONTACT_STATES
from research.fvg.study import collect, eligible
from research.order_block import config as C
from research.order_block.data import load_symbol
from research.order_block.detect import find_candidates
from research.order_block.run import DATA_MANIFEST, REPO, build_rows
from research.order_block.stats import bootstrap

from . import HOUR, Thresholds, at_confirmation, classify, freeze

ID = "HK-8922-regime"
REGISTRY = REPO / "research/experiments/registry.json"
MANIFEST = REGISTRY.parent / "manifests/hk-8922-regime.json"
ARMS = ("FVG E", "OB E", "FVG C")
METRICS = ("retest", "stopped", "t1", "gross_R", "net_R")
PACKAGE = Path(__file__).resolve().parent


def pins():
    paths = [
        *PINNED,
        *(PACKAGE / name for name in ("PREREG.md", "__init__.py", "__main__.py")),
    ]
    return {f"file:{p.relative_to(REPO).as_posix()}": file_sha256(p) for p in paths}


def thresholds(root):
    result = {}
    for symbol in C.SYMBOLS:
        bars = load_symbol(root, symbol, C.EXPLORE_START, C.EXPLORE_END)[0]["1h"]
        fit = freeze(bars, epoch(C.EXPLORE_START), epoch(C.EXPLORE_END))
        result[symbol] = {"drop": repr(fit.drop), "range": repr(fit.range)}
    return result


def count_symbol(by_tf, hourly, labels):
    totals = {}
    for tf, series in by_tf.items():
        fvg = {"FVG E": [], "FVG C": []}
        for kind, box, _ in eligible(series, Counter()):
            fvg[f"FVG {kind}"].append(box.confirmed_at)
        ob, _, _ = find_candidates(series)
        for arm, times in {**fvg, "OB E": [c.formed_t for c in ob]}.items():
            totals[tf, arm] = [
                sum(at_confirmation(hourly, labels, t) == "R" for t in times),
                len(times),
            ]
    return totals


def counts(root, frozen):
    def share(r, n):
        return {"R": r, "n": n, "fraction_R": r / n if n else None}

    result = {}
    grids = {}
    earlier = (
        (datetime.fromisoformat(C.TEST_START) - timedelta(days=7)).date().isoformat()
    )
    for symbol in C.SYMBOLS:
        prefix = load_symbol(root, symbol, earlier, C.TEST_START)[0]["1h"]
        by_tf, _ = load_symbol(root, symbol, C.TEST_START, C.TEST_END)
        main = by_tf["1h"]
        extra = (main.t0 - prefix.t0) // HOUR
        hourly = replace(
            main,
            t0=prefix.t0,
            **{
                key: np.concatenate([getattr(prefix, key)[:extra], getattr(main, key)])
                for key in ("ok", "o", "h", "lo", "c")
            },
        )
        labels = classify(
            hourly, Thresholds(**{k: float(v) for k, v in frozen[symbol].items()})
        )
        ends = hourly.t0 + (np.arange(len(hourly)) + 1) * HOUR
        selected = (
            hourly.ok & (ends >= epoch(C.TEST_START)) & (ends < epoch(C.TEST_END))
        )
        result[symbol] = {
            "bars": share(int((labels & selected).sum()), int(selected.sum())),
            "candidates": {
                f"{tf}/{arm}": share(*ns)
                for (tf, arm), ns in count_symbol(by_tf, hourly, labels).items()
            },
        }
        grids[symbol] = (hourly, labels)
    return result, grids


def attach(rows, grids):
    """Preserve every resolved candidate and its original arm."""
    labels = [
        at_confirmation(*grids[row.symbol], row.formed_t)
        for row in rows.itertuples(index=False)
    ]
    return rows.assign(regime=labels)


def summarize(rows, insufficient):
    tables = {}
    primary = {}
    for tf in C.TIMEFRAMES:
        period = rows[rows["tf"] == tf]
        for arm in ARMS:
            sub = period[period["arm"] == arm]
            for regime in ("R", "N"):
                group = sub[sub["regime"] == regime]
                tables[f"{tf}/{arm}/{regime}"] = {
                    "n": len(group),
                    **{
                        k: float(group[k].mean()) if len(group) else None
                        for k in METRICS
                    },
                    "contacts": {
                        state: int(group[f"contact_{state}"].eq(True).sum())
                        for state in CONTACT_STATES
                    }
                    if arm.startswith("FVG")
                    else {},
                }
            if tf != "1h" or arm == "FVG C":
                continue
            boot = bootstrap(
                sub.assign(kind=sub["regime"].map({"R": "E", "N": "C"})), "week"
            )
            lo, hi = boot["ci"]["D.net"]
            verdict = "INCONCLUSIVE"
            if insufficient[arm]:
                verdict = "INSUFFICIENT_SAMPLE"
            elif hi is not None and hi < 0:
                verdict = "REGIME_WORSE"
            elif lo is not None and lo > 0:
                verdict = "REGIME_BETTER"
            primary[arm] = {
                "D": boot["point"]["D.net"],
                "ci": [lo, hi],
                "weeks": boot["n_clusters"],
                "verdict": verdict,
            }
    return {"primary": primary, "tables": tables}


def registered():
    manifest = json.loads(MANIFEST.read_text())
    registry = json.loads(REGISTRY.read_text())
    entry = next(h for h in registry["hypotheses"] if h["id"] == ID)
    digest = canonical_manifest_sha(MANIFEST)
    if (
        manifest["status"] != "sealed"
        or manifest["hypothesis_id"] != ID
        or entry["manifest_sha256"] != digest
        or {k: v for k, v in manifest["hashes"].items() if k.startswith("file:")}
        != pins()
        or entry["k"] != 1
        or entry["status"] != "sealed"
        or len(entry["test_looks"]) != 1
    ):
        raise RuntimeError(
            "expected the frozen manifest and its pre-committed look reservation"
        )
    look = entry["test_looks"][0]
    if (
        look["manifest_sha256"] != digest
        or file_sha256(REPO / look["report"]) != look["report_sha256"]
    ):
        raise RuntimeError("the look reservation differs from the registry")
    subprocess.run(
        [
            "git",
            "diff",
            "--quiet",
            "HEAD",
            "--",
            str(MANIFEST),
            str(REGISTRY),
            look["report"],
            str(PACKAGE),
        ],
        cwd=REPO,
        check=True,
    )
    return manifest, digest


def test_once(root, output):
    manifest, digest = registered()
    if not output.is_dir():
        raise ValueError("output must be an existing directory")
    claims = Path.home() / ".local/state/regime/test-looks"
    claims.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (claims / f"{digest}.claim").open("x") as claim:
        claim.write(datetime.now(UTC).isoformat() + "\n")
        claim.flush()
        os.fsync(claim.fileno())
    fd = os.open(claims, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    frozen = json.loads(manifest["hashes"]["regime_thresholds"])
    tally, grids = counts(root, frozen)
    insufficient = {
        arm: sum(row["candidates"][f"1h/{arm}"]["R"] for row in tally.values())
        < C.MIN_CANDIDATES
        for arm in ("FVG E", "OB E")
    }
    snapshot = {
        "symbols": tally,
        "insufficient": insufficient,
        "manifest_sha256": digest,
    }
    with (output / "counts.json").open("xb") as out:
        out.write(canonical(snapshot))
        out.flush()
        os.fsync(out.fileno())
    print(canonical(snapshot).decode(), flush=True)
    fvg, fvg_audit = collect(root, C.TEST_START, C.TEST_END, counts_only=False)
    ob, ob_audit = build_rows(root, C.TEST_START, C.TEST_END)
    fvg = attach(fvg.assign(arm="FVG " + fvg["kind"]), grids)
    ob = attach(ob[ob["kind"] == "E"].assign(arm="OB E"), grids)
    result = summarize(pd.concat([fvg, ob], ignore_index=True), insufficient)
    with (output / "results.json").open("xb") as out:
        out.write(
            canonical(
                {
                    **result,
                    "manifest_sha256": digest,
                    "fvg_audit": fvg_audit,
                    "ob_audit": ob_audit,
                }
            )
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("freeze", "test"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.mode == "test" and (
        args.out is None
        or not args.out.is_dir()
        or any((args.out / name).exists() for name in ("counts.json", "results.json"))
    ):
        parser.error("test requires an existing output directory without results")
    verify_dataset(args.root, DATA_MANIFEST)
    if args.mode == "freeze":
        print(canonical(thresholds(args.root)).decode(), end="")
    else:
        test_once(args.root, args.out)


if __name__ == "__main__":
    main()
