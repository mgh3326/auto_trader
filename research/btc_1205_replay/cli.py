"""Commands for the hk 8591 replay. Outputs go outside the repository.

    fetch-bars    public REST bars for 2026-12-05..06 (and, with --unsealed-bars,
                  the exploration window) -> OUT/*.json
    table         reproduction table from OUT/*.json and OUT/stored_at_rows.json
    fills         resting-limit fill behaviour on UNSEALED recordings only

Nothing here reads a sealed-window recording (see ``sealed.py``) or writes to a
database or to the hk 6024 registry.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from research.btc_1205_replay import fetch as F
from research.btc_1205_replay import level_fill as L
from research.btc_1205_replay import options as O
from research.btc_1205_replay import sealed


def _load_bars(path: Path) -> list[F.Bar]:
    return F.bars_from_json(json.loads(path.read_text()))


def cmd_fetch_unsealed_bars(out: Path) -> None:
    start = datetime(2026, 11, 16, 15, 0, tzinfo=UTC)  # 11-17 00:00 KST
    end = datetime(2026, 11, 26, 0, 0, tzinfo=UTC)
    bars, hashes = F.fetch_upbit(F.real_fetch(), "KRW-BTC", 1, start, end)
    body = json.dumps(F.bars_to_json(bars)).encode()
    (out / "KRW-BTC.upbit_1m.unsealed.json").write_bytes(body)
    print(json.dumps({"rows": len(bars), "pages": len(hashes)}))


def cmd_fills(out: Path, rec_root: Path, life_s: int, step_s: int) -> None:
    bars = _load_bars(out / "KRW-BTC.upbit_1m.unsealed.json")
    results, meta = L.run(
        rec_root,
        first_day=date(2026, 11, 17),
        last_day=date(2026, 11, 23),
        life_s=life_s,
        step_s=step_s,
    )
    slip = L.taker_half_spread_bp(results)
    rows = L.aggregate(results, bars, life_s=life_s, slip_bp=slip)
    bench = L.taker_benchmark(results, bars, slip_bp=slip)
    payload = {
        "data": "UNSEALED recordings 2026-11-16..11-24 (hk 6024 exploration window + state days)",
        "sealed_registry_state": sealed.registry_state(),
        "meta": meta,
        "taker_half_spread_bp_median": str(slip),
        "rows": rows,
        "taker_benchmark": bench,
    }
    name = f"fills_life{life_s}_step{step_s}.json"
    (out / name).write_text(json.dumps(payload, indent=1, default=str))
    print(name, json.dumps({"episodes": len(results)}))


def conversions(fills_json: Path) -> tuple[dict[str, Decimal], Decimal]:
    """Fill fractions of a reach, from an UNSEALED fills run: ``through`` pooled over
    distances >= 25 bp (where the order is not at the touch); ``touch`` is 0 because
    hk 6024's queue rule gives a limit below the displayed depth no queue fill."""
    d = json.loads(fills_json.read_text())
    rows = [r for r in d["rows"] if r["dist_bp"] >= 25 and r["n_reach_through"]]
    n = sum(r["n_reach_through"] for r in rows)
    frac = (
        sum(r["n_reach_through"] * r["mean_fraction_given_through"] for r in rows) / n
    )
    return (
        {"through": Decimal(str(round(frac, 6))), "touch": Decimal(0)},
        Decimal(d["taker_half_spread_bp_median"]) / 10000,
    )


def cmd_options(out: Path, fills_json: Path) -> None:
    b1 = _load_bars(out / "KRW-BTC.upbit_1m.json")
    b15 = _load_bars(out / "KRW-BTC.upbit_15m.json")
    conv, slip = conversions(fills_json)
    rr = O.recovery_and_retest(b15)
    levels = O.ladder_levels(b15)
    report = {
        "setup": O.SETUP,
        "ladder_levels": [str(x) for x in levels],
        "atr15_at_t0": str(O.atr(O.confirmed_before(b15, 15, O.T0))),
        "recovery_retest": {
            k: (
                v.astimezone(O.KST).strftime("%m-%d %H:%M")
                if hasattr(v, "astimezone")
                else str(v)
            )
            for k, v in rr.items()
        },
        "conversions_from_unsealed": {k: str(v) for k, v in conv.items()},
        "slippage_each_taker_leg_bp": str(slip * 10000),
        "results": [],
    }
    imm: dict[str, dict] = {}
    for opt in ("immediate", "ladder", "recover_retest", "combo", "cash"):
        tr = O.tranches_for(opt, b1, b15, slip)
        for reading in O.READINGS:
            ev = O.evaluate(opt, tr, b1, reading, conv, slip)
            if opt == "immediate":
                imm[reading] = ev
            ev["cost_of_unfilled_at_immediate_return"] = (
                O.cost_of_unfilled(ev, imm[reading]) if imm else None
            )
            report["results"].append(ev)
    (out / "options.json").write_text(json.dumps(report, indent=1, default=str))
    print("options.json", len(report["results"]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("fetch-unsealed-bars")
    a.add_argument("--out", type=Path, required=True)
    b = sub.add_parser("fills")
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--rec-root", type=Path, required=True)
    b.add_argument("--life-s", type=int, default=3600)
    b.add_argument("--step-s", type=int, default=900)
    c = sub.add_parser("options")
    c.add_argument("--out", type=Path, required=True)
    c.add_argument("--fills-json", type=Path, required=True)
    args = ap.parse_args(argv)
    repo = Path(__file__).resolve().parents[2]
    if args.out.resolve().is_relative_to(repo):
        print("--out must be outside the repository", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    try:
        if args.cmd == "fetch-unsealed-bars":
            cmd_fetch_unsealed_bars(args.out)
        elif args.cmd == "options":
            cmd_options(args.out, args.fills_json)
        elif args.cmd == "fills":
            cmd_fills(args.out, args.rec_root, args.life_s, args.step_s)
    except sealed.SealedWindowError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
