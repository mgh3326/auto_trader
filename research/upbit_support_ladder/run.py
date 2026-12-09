"""Pipelines: event counts, development run, the sealed test, the 12-05 case.

``counts`` never simulates an arm: it only reports how many events, supports and
clusters a window has. ``develop`` runs the arms on the development window only.
``test_look`` runs the frozen rules once on the test window and refuses to run a
second time. ``case_day`` reproduces the 2026-12-05 event and is never part of
the performance sample.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import config as C
from . import stats as S
from .arms import ARMS, ArmRun, simulate
from .bars import (
    SLOT,
    DatasetError,
    Panel,
    _epoch,
    build_panel,
    file_sha256,
    load_panels,
    read_minutes,
)
from .events import Cluster, Event, Skip, cluster_events, detect, in_window

FROZEN_FILES = (
    "config.py",
    "ticks.py",
    "bars.py",
    "events.py",
    "arms.py",
    "stats.py",
    "run.py",
)
PACKAGE = Path(__file__).resolve().parent


def frozen_code_hashes() -> dict[str, str]:
    return {
        name: hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest()
        for name in FROZEN_FILES
    }


def epoch(iso: str) -> int:
    return int(
        datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC).timestamp()
    )


@dataclass
class Prepared:
    panels: dict[str, Panel]
    events: list[Event]
    skips: list[Skip]


def prepare(panels: dict[str, Panel]) -> Prepared:
    events: list[Event] = []
    skips: list[Skip] = []
    for market in C.MARKETS:
        if market not in panels:
            continue
        ev, sk = detect(panels[market])
        events += ev
        skips += sk
    return Prepared(panels=panels, events=events, skips=skips)


def evaluate(
    prep: Prepared, events: list[Event], *, slip: float = C.SLIP_TAKER
) -> dict[tuple[str, int], dict[str, ArmRun]]:
    return {
        (ev.market, ev.slot): {
            arm: simulate(prep.panels[ev.market], ev, arm, slip=slip) for arm in ARMS
        }
        for ev in events
    }


def _skips_in(prep: Prepared, start: int, end: int) -> list[Skip]:
    return [s for s in prep.skips if start <= s.t_decision < end]


def counts(prep: Prepared, start_iso: str, end_iso: str) -> dict[str, Any]:
    """Event, support and cluster counts for a window. No arm is simulated."""

    start, end = epoch(start_iso), epoch(end_iso)
    events = in_window(prep.events, start, end)
    skips = _skips_in(prep, start, end)
    clusters = cluster_events(events)
    by_market: dict[str, Counter[str]] = {}
    for ev in events:
        by_market.setdefault(ev.market, Counter())[ev.regime] += 1
    return {
        "window": [start_iso, end_iso],
        "events": len(events),
        "events_by_market_regime": {m: dict(c) for m, c in by_market.items()},
        "events_by_regime": dict(Counter(e.regime for e in events)),
        "n_supports": dict(Counter(e.n for e in events)),
        "skipped": dict(Counter(f"{s.regime}/{s.reason}" for s in skips)),
        "clusters": len(clusters),
        "clusters_by_regime": dict(Counter(c.regime for c in clusters)),
        "cluster_sizes": dict(Counter(len(c.markets) for c in clusters)),
    }


def window_results(
    prep: Prepared, start_iso: str, end_iso: str, *, slip: float = C.SLIP_TAKER
) -> dict[str, Any]:
    start, end = epoch(start_iso), epoch(end_iso)
    events = in_window(prep.events, start, end)
    results = evaluate(prep, events, slip=slip)
    clusters = cluster_events(events)
    per_regime: dict[str, Any] = {}
    for regime in ("drop", "range", "re_drop"):
        cl_r = [c for c in clusters if c.regime == regime]
        ev_r = [event for cluster in cl_r for event in cluster.members]
        per_regime[regime] = S.table(ev_r, cl_r, results)
    btc_events = [e for e in events if e.market == "KRW-BTC"]
    btc_clusters = cluster_events(btc_events)
    return {
        "window": [start_iso, end_iso],
        "slip": slip,
        "counts": counts(prep, start_iso, end_iso),
        "all": S.table(events, clusters, results),
        "per_regime": per_regime,
        "btc_only": S.table(btc_events, btc_clusters, results),
        "primary": S.primary(clusters, results),
        "btc_primary": S.primary(btc_clusters, results),
        "clusters": [
            {
                "id": c.cluster_id,
                "regime": c.regime,
                "start": datetime.fromtimestamp(c.start, UTC).isoformat(),
                "markets": list(c.markets),
                "n_events": len(c.members),
            }
            for c in clusters
        ],
        "_results": results,
        "_clusters": clusters,
        "_events": events,
    }


def strip(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if not k.startswith("_")}


def load_perf(root: Path) -> Prepared:
    return prepare(load_panels(root, list(C.MARKETS)))


def load_joined(perf_root: Path, repro_root: Path) -> Prepared:
    """Perf bars followed by the reproduction bars, one dense panel per market."""

    perf = json.loads((perf_root / "manifest.json").read_text())
    repro = json.loads((repro_root / "manifest.json").read_text())
    if perf["window"]["end_exclusive_utc"] != repro["window"]["start_utc"]:
        raise DatasetError("the reproduction window does not follow the perf window")
    start = epoch(perf["window"]["start_utc"])
    end = epoch(repro["window"]["end_exclusive_utc"])
    panels: dict[str, Panel] = {}
    for market in C.MARKETS:
        frames = []
        for root, manifest in ((perf_root, perf), (repro_root, repro)):
            entry = manifest["markets"][market]
            path = root / entry["file"]
            if file_sha256(path) != entry["sha256"]:
                raise DatasetError(f"{market}: file hash differs from the manifest")
            frames.append(read_minutes(path))
        frame = pd.concat(frames, ignore_index=True)
        epochs = _epoch(frame["time_utc"])
        arr = {
            k: frame[k].astype(float).to_numpy()
            for k in ("open", "high", "low", "close")
        }
        panels[market] = build_panel(
            market,
            epochs,
            arr["open"],
            arr["high"],
            arr["low"],
            arr["close"],
            t0=(start // SLOT) * SLOT,
            end_epoch=end,
        )
    return prepare(panels)


def manifest_sha(root: Path) -> str:
    return hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()


def canonical(obj: Any) -> bytes:
    return (
        json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"
    ).encode()


HYPOTHESIS_ID = "HK-8590-upbit-support-ladder"


def canonical_manifest_sha(manifest_path: Path) -> str:
    obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_registration(
    root: Path, manifest_path: Path, registry_path: Path, *, allow_counted: bool = False
) -> str:
    """Refuse to run unless the code, data and manifest are the registered ones.

    Returns the registered manifest sha256. The sealed test is opened by exactly
    one run: the registry must hold the hypothesis with this manifest and no
    counted look yet (the look is counted in the same commit as its report).
    """

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("hypothesis_id") != HYPOTHESIS_ID
        or manifest.get("status") != "sealed"
    ):
        raise RuntimeError("manifest is not the sealed manifest of this hypothesis")
    sha = canonical_manifest_sha(manifest_path)
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    entry = next((h for h in registry["hypotheses"] if h["id"] == HYPOTHESIS_ID), None)
    if entry is None or entry["manifest_sha256"] != sha:
        raise RuntimeError("the registry does not hold this manifest hash")
    if entry["test_looks"] and not allow_counted:
        raise RuntimeError("the registry already counts a look for this hypothesis")
    hashes = manifest["hashes"]
    code = frozen_code_hashes()
    for name in FROZEN_FILES:
        if hashes[f"code_{name.removesuffix('.py')}_sha256"] != code[name]:
            raise RuntimeError(f"frozen code changed since registration: {name}")
    if hashes["rule_constants"] != C.constants_line():
        raise RuntimeError("rule constants differ from the manifest")
    if hashes["dataset_full_manifest_sha256"] != manifest_sha(root):
        raise RuntimeError("the dataset is not the registered one")
    return sha


def develop(root: Path) -> dict[str, Any]:
    prep = load_perf(root)
    return strip(window_results(prep, C.DEV_START, C.DEV_END))


def test_look(
    root: Path, out: Path, manifest_path: Path, registry_path: Path
) -> dict[str, Any]:
    """Claim one look per registered manifest on this host before reading candles."""

    sha = verify_registration(root, manifest_path, registry_path)
    claims = Path.home() / ".local/state/upbit-support-ladder/test-looks"
    claims.mkdir(mode=0o700, parents=True, exist_ok=True)
    guard = claims / f"{sha}.claim"
    try:
        with guard.open("x", encoding="utf-8") as claim:
            claim.write(datetime.now(UTC).isoformat() + "\n")
            claim.flush()
            os.fsync(claim.fileno())
    except FileExistsError as exc:
        raise RuntimeError("the sealed test window was already opened") from exc
    dir_fd = os.open(claims, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    prep = load_perf(root)
    main = window_results(prep, C.TEST_START, C.TEST_END)
    sens = {
        f"slip_{slip}": strip(window_results(prep, C.TEST_START, C.TEST_END, slip=slip))
        for slip in (0.0, 2 * C.SLIP_TAKER)
    }
    dev = strip(window_results(prep, C.DEV_START, C.DEV_END))
    listing = _listing(
        main["_events"], main["_results"], main["_clusters"], prep.panels
    )
    results = {
        "manifest_sha256": sha,
        "dataset_manifest_sha256": manifest_sha(root),
        "constants": C.constants_line(),
        "code_sha256": frozen_code_hashes(),
        "test": strip(main),
        "sensitivity": sens,
        "dev": dev,
        "events": listing,
        "skipped": [
            {
                "market": s.market,
                "t": datetime.fromtimestamp(s.t_decision, UTC).isoformat(),
                "regime": s.regime,
                "reason": s.reason,
            }
            for s in prep.skips
            if epoch(C.TEST_START) <= s.t_decision < epoch(C.TEST_END)
        ],
    }
    out.write_bytes(canonical(results))
    return results


def _forward(panel: Panel, ev: Event) -> dict[str, float | None]:
    m0 = panel.minute_of(ev.t_decision)
    lows = panel.m_low[m0 : m0 + C.H24_MINUTES]
    closes = panel.m_close

    def last(minute: int) -> float | None:
        window = closes[max(0, minute - 30) : minute]
        vals = window[~np.isnan(window)]
        return float(vals[-1]) if len(vals) else None

    return {
        "fwd_min_low_24h": float(np.nanmin(lows))
        if not np.all(np.isnan(lows))
        else None,
        "fwd_close_1h": last(m0 + C.H1_MINUTES),
        "fwd_close_24h": last(m0 + C.H24_MINUTES),
    }


def _event_row(ev: Event, runs: dict[str, ArmRun], panel: Panel) -> dict[str, Any]:
    t0 = panel.t0
    row: dict[str, Any] = {
        "market": ev.market,
        "decision_utc": datetime.fromtimestamp(ev.t_decision, UTC).isoformat(),
        "regime": ev.regime,
        "p0": ev.p0,
        "depth_atr": round(ev.depth, 2),
        "supports": [[s.kind, s.level] for s in ev.supports],
        "limits": list(ev.limits),
        "stop_level": ev.stop_level,
        **_forward(panel, ev),
    }
    for arm, run in runs.items():
        row[arm] = {
            "net_1h": run.h1.net,
            "net_24h": run.h24.net,
            "deployed_24h": run.h24.deployed,
            "n_filled": run.h24.n_filled,
            "worst_dd": run.worst_dd,
            "missed_24h": run.h24.missed,
            "stopped": run.stop_minute is not None,
            "halted": run.halt_slot is not None,
            "releases": len(run.release_slots),
            "fills": [
                {
                    "tranche": f.tranche,
                    "utc": datetime.fromtimestamp(t0 + f.minute * 60, UTC).isoformat(),
                    "price": f.price,
                    "kind": f.kind,
                }
                for f in run.fills
            ],
        }
    return row


def _listing(
    events: list[Event],
    results: dict[tuple[str, int], dict[str, ArmRun]],
    clusters: list[Cluster],
    panels: dict[str, Panel],
) -> list[dict[str, Any]]:
    cid = {(m.market, m.slot): c.cluster_id for c in clusters for m in c.members}
    rows = []
    for ev in events:
        row = _event_row(ev, results[(ev.market, ev.slot)], panels[ev.market])
        row["cluster"] = cid[(ev.market, ev.slot)]
        rows.append(row)
    return rows


def case_day(perf_root: Path, repro_root: Path) -> dict[str, Any]:
    """The 2026-12-05 (KST) event, frozen rules, bars before and after. Not performance."""

    prep = load_joined(perf_root, repro_root)
    start, end = epoch(C.CASE_START), epoch(C.CASE_END)
    events = in_window(prep.events, start, end)
    skips = _skips_in(prep, start, end)
    results = evaluate(prep, events)
    clusters = cluster_events(events)
    return {
        "window": [C.CASE_START, C.CASE_END],
        "n_events": len(events),
        "skipped": [
            {
                "market": s.market,
                "t": datetime.fromtimestamp(s.t_decision, UTC).isoformat(),
                "regime": s.regime,
                "reason": s.reason,
            }
            for s in skips
        ],
        "events": _listing(events, results, clusters, prep.panels),
        "clusters": [
            {"id": c.cluster_id, "regime": c.regime, "markets": list(c.markets)}
            for c in clusters
        ],
        "table": S.table(events, clusters, results),
        "dataset_perf_sha256": manifest_sha(perf_root),
        "dataset_repro_sha256": manifest_sha(repro_root),
        "_prep": prep,
        "_results": results,
        "_events": events,
    }


__all__ = [
    "Prepared",
    "case_day",
    "counts",
    "develop",
    "evaluate",
    "frozen_code_hashes",
    "load_joined",
    "load_perf",
    "np",
    "prepare",
    "test_look",
    "window_results",
]
