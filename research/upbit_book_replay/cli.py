"""Command line for the hk 6024 order-placement replay.

    python -m research.upbit_book_replay.cli explore --rec-root REC --out OUT
    python -m research.upbit_book_replay.cli test --rec-root REC --out OUT --confirm-test-look

``REC`` is the fillwire recording root (the directory holding ``upbit/``).
The command only opens recorder files for reading; it never writes under
``REC``, opens no network connection and touches no database. ``OUT`` must be
outside ``REC`` and outside this repository: it receives per-episode rows,
which stay out of git.

``explore`` replays the exploration window (PREREG.md §2) and prints
descriptive statistics only; it is not a test look. ``test`` replays the
sealed prospective test window once: it refuses before the window's last
markout can exist, refuses when the frozen files differ from the manifest,
refuses a second run into the same OUT, and needs ``--confirm-test-look``
(register the look in research/experiments/registry.json first).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from research.upbit_book_replay import metrics
from research.upbit_book_replay.records import (
    NS,
    RecordError,
    day_path,
    day_range,
    iter_market,
)
from research.upbit_book_replay.replay import (
    DECISION_STEP_S,
    HORIZONS_S,
    SIZES_KRW,
    MarketReplay,
)

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parents[1]
MANIFEST = REPO_ROOT / "research/experiments/manifests/hk-6024-upbit-book-replay.json"
FROZEN_FILES = (
    "PREREG.md",
    "cli.py",
    "records.py",
    "replay.py",
    "metrics.py",
    "ticks.py",
)
REGISTRY = REPO_ROOT / "research/experiments/registry.json"
HYPOTHESIS_ID = "HK-6024"

EXPLORE_WINDOW = (date(2026, 11, 17), date(2026, 11, 23))
TEST_WINDOW = (date(2026, 11, 30), date(2026, 12, 13))
MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP", "KRW-USDT")
#: The test opens once the day after the window has closed and gzipped.
TEST_OPENS_AT = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)


def frozen_hashes() -> dict[str, str]:
    return {
        name: hashlib.sha256((PACKAGE_DIR / name).read_bytes()).hexdigest()
        for name in FROZEN_FILES
    }


def manifest_key(name: str) -> str:
    """The manifest ``hashes`` key that pins frozen file ``name``."""
    return "frozen_" + name.replace(".", "_") + "_sha256"


def registered_look_error() -> str | None:
    """Why the registry does not allow the test look, or None if it does: the
    entry must hold exactly one look (k = 1; a look is never repeated), made
    under the registered manifest hash, which must be this manifest's hash."""
    entries = [
        e
        for e in json.loads(REGISTRY.read_text())["hypotheses"]
        if e.get("id") == HYPOTHESIS_ID
    ]
    if len(entries) != 1:
        return f"{HYPOTHESIS_ID} is not registered exactly once"
    e = entries[0]
    canon = json.dumps(
        json.loads(MANIFEST.read_text()),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if e.get("manifest_sha256") != hashlib.sha256(canon.encode()).hexdigest():
        return "the registered manifest hash is not this manifest's"
    looks = e.get("test_looks") or []
    if e.get("k") != 1 or len(looks) != 1:
        return f"the registry must hold exactly one test look (k={e.get('k')}, looks={len(looks)})"
    if looks[0].get("manifest_sha256") != e.get("manifest_sha256"):
        return "the registered look is under another manifest hash"
    return None


def pinned_hashes() -> dict[str, str]:
    hashes = json.loads(MANIFEST.read_text())["hashes"]
    return {name: hashes.get(manifest_key(name), "") for name in FROZEN_FILES}


def decision_times(first: date, last: date) -> list[int]:
    start = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp())
    end = (
        int(datetime(last.year, last.month, last.day, tzinfo=UTC).timestamp()) + 86_400
    )
    return [t * NS for t in range(start, end, DECISION_STEP_S)]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def run_window(
    rec_root: Path,
    out: Path,
    window: tuple[date, date],
    markets: tuple[str, ...],
    label: str,
) -> dict:
    first, last = window
    days = day_range(first - timedelta(days=1), last + timedelta(days=1))
    taus = decision_times(first, last)
    inputs = []
    for m in markets:
        for d in days:
            p = day_path(rec_root, d, m)
            if p is not None:
                inputs.append(
                    {
                        "market": m,
                        "day": d.isoformat(),
                        "file": str(p.relative_to(rec_root)),
                        "bytes": p.stat().st_size,
                        "sha256": _sha256(p),
                    }
                )
    (out / "input_manifest.json").write_text(
        json.dumps({"rec_root": str(rec_root), "files": inputs}, indent=2) + "\n"
    )

    decisions: dict[str, list] = {}
    per_market: dict[str, dict] = {}
    table: list[dict[str, object]] = []
    pairs: list[dict[str, object]] = []
    dec_fh = gzip.open(out / "decisions.csv.gz", "wt", newline="")
    ep_fh = gzip.open(out / "episodes.csv.gz", "wt", newline="")
    dec_w = csv.writer(dec_fh)
    dec_w.writerow(["market", "tau", "valid", "reason", "book_age_ms", "bid", "ask"])
    ep_w: csv.DictWriter | None = None
    try:
        for m in markets:
            missing: list[str] = []
            rp = MarketReplay(m, taus)
            try:
                for ev in iter_market(rec_root, m, days, missing):
                    if ev.market != m:
                        raise RecordError(f"{m} file holds a {ev.market} record")
                    rp.feed(ev)
            except RecordError as exc:
                per_market[m] = {"error": str(exc)}
                print(f"{m}: unreadable recording: {exc}", file=sys.stderr)
                continue
            rp.finish()
            decisions[m] = rp.decisions
            reasons: dict[str, int] = {}
            for d in rp.decisions:
                reasons[d.reason or "valid"] = reasons.get(d.reason or "valid", 0) + 1
                age = "" if d.book_age_ns is None else d.book_age_ns // 1_000_000
                dec_w.writerow(
                    [m, d.tau, int(d.valid), d.reason, age, d.bid or "", d.ask or ""]
                )
            days_ok = metrics.covered_days(decisions, m)
            per_market[m] = {
                "missing_days": missing,
                "counts": rp.counts,
                "decisions": reasons,
                "covered_days": days_ok,
                "episodes": len(rp.episodes),
            }
            rows = [metrics.episode_row(ep) for ep in rp.episodes]
            del rp
            if rows:
                if ep_w is None:
                    ep_w = csv.DictWriter(ep_fh, fieldnames=list(rows[0].keys()))
                    ep_w.writeheader()
                ep_w.writerows(rows)
            table.extend(metrics.summarize(rows))
            for cand in metrics.CANDIDATES:
                for size in SIZES_KRW:
                    for h in HORIZONS_S:
                        rec = metrics.verdict(
                            metrics.pair(rows, m, cand, size, h, days_ok), days_ok
                        )
                        rec["primary"] = (
                            m in metrics.PRIMARY_MARKETS
                            and size == metrics.PRIMARY_SIZE_KRW
                            and h == metrics.PRIMARY_HORIZON_S
                        )
                        if label != "test" or not rec["primary"]:
                            rec["verdict"] = "descriptive_only"
                        pairs.append(rec)
            print(f"{m}: {len(rows)} episodes, decisions {reasons}", file=sys.stderr)
            del rows
    finally:
        dec_fh.close()
        ep_fh.close()
    summary = {
        "label": label,
        "window": [first.isoformat(), last.isoformat()],
        "markets": per_market,
        "frozen_sha256": frozen_hashes(),
        "table": table,
        "paired": pairs,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="research.upbit_book_replay.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("explore", "test"):
        p = sub.add_parser(name)
        p.add_argument("--rec-root", required=True, type=Path)
        p.add_argument("--out", required=True, type=Path)
        if name == "explore":
            p.add_argument(
                "--markets",
                default=",".join(MARKETS),
                help="comma list (subset of the registered markets)",
            )
        else:
            p.add_argument("--confirm-test-look", action="store_true")
    a = ap.parse_args(argv)
    rec, out = a.rec_root, a.out
    if not (rec / "upbit").is_dir():
        print(f"{rec}/upbit is not a directory", file=sys.stderr)
        return 2
    if _inside(out, rec) or _inside(out, rec / "upbit") or _inside(out, REPO_ROOT):
        print(
            "--out must be outside the recording root and outside the repository",
            file=sys.stderr,
        )
        return 2
    if a.cmd == "explore":
        markets = tuple(m.strip() for m in a.markets.split(",") if m.strip())
        unknown = [m for m in markets if m not in MARKETS]
        if unknown or not markets:
            print(f"unknown markets {unknown}; registered: {MARKETS}", file=sys.stderr)
            return 2
        out.mkdir(parents=True, exist_ok=True)
        run_window(rec, out, EXPLORE_WINDOW, markets, "explore")
        return 0
    if not a.confirm_test_look:
        print(
            "test is a counted look: register it in the registry, then pass --confirm-test-look",
            file=sys.stderr,
        )
        return 2
    if datetime.now(UTC) < TEST_OPENS_AT:
        print(
            f"the test window's data is complete only from {TEST_OPENS_AT.isoformat()}",
            file=sys.stderr,
        )
        return 2
    if pinned_hashes() != frozen_hashes():
        print(
            "frozen code changed since the manifest was sealed; a new manifest version is needed",
            file=sys.stderr,
        )
        return 2
    why = registered_look_error()
    if why is not None:
        print(f"registry: {why}", file=sys.stderr)
        return 2
    marker = out / "test_look.done"
    if marker.exists():
        print(f"{marker} exists: the test window is opened once", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    marker.write_text(datetime.now(UTC).isoformat() + "\n")
    run_window(rec, out, TEST_WINDOW, MARKETS, "test")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
