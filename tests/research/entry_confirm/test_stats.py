from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.entry_confirm import config as C
from research.entry_confirm import stats as S

pytestmark = pytest.mark.unit


def _events(n_legs: int, per_leg: int = 5, k_edge: float = 0.0, seed: int = 0):
    rng = np.random.default_rng(seed)
    rows = []
    for leg in range(n_legs):
        shock = rng.normal(0, 0.5)  # signals of one leg move together
        for s in C.SETS:
            for _ in range(per_leg):
                row = {
                    "tf": "1h",
                    "leg_id": f"L{leg}",
                    "set": s,
                    "status": "touched",
                    "k_status": "filled",
                }
                base = shock + rng.normal(0, 0.3)
                for arm, off in (("Tc", 0.0), ("To", 0.0), ("K", k_edge)):
                    filled = 1.0 if rng.random() < 0.8 else 0.0
                    row[f"{arm}_fill"] = filled
                    row[f"{arm}_risk"] = filled * 1.0
                    for m in ("1", "2"):
                        row[f"{arm}{m}_R"] = filled * (base + off)
                        row[f"{arm}{m}_win"] = filled * float(base + off > 0)
                        row[f"{arm}{m}_mae"] = filled * 0.5
                        row[f"{arm}{m}_exit"] = "target" if filled else ""
                rows.append(row)
    return pd.DataFrame(rows)


def test_point_estimates_are_ratios_of_sums():
    ev = _events(40)
    boot = S.bootstrap(ev, draws=50)
    f = ev[ev["set"] == "F"]
    n = len(f)
    assert boot["point"]["F.n"] == n
    assert boot["point"]["F.K.fill_rate"] == pytest.approx(f["K_fill"].sum() / n)
    assert boot["point"]["F.K.1.expectancy"] == pytest.approx(f["K1_R"].sum() / n)
    assert boot["point"]["F.K.1.avg_R"] == pytest.approx(
        f["K1_R"].sum() / f["K_fill"].sum()
    )
    assert boot["point"]["F.K_minus_To.2"] == pytest.approx(
        (f["K2_R"].sum() - f["To2_R"].sum()) / n
    )
    assert boot["n_legs_with_signals"] == 40


def test_the_bootstrap_is_seeded_and_resamples_whole_legs():
    ev = _events(60)
    a = S.bootstrap(ev, draws=100)
    b = S.bootstrap(ev, draws=100)
    assert a == b
    # legs, not signals, are the clusters: a leg's signals move together, so the
    # interval is wider than one that pretends every signal is independent
    ev2 = ev.copy()
    ev2["leg_id"] = [f"S{i}" for i in range(len(ev2))]
    wide = a["ci"]["F.Tc.1.expectancy"]
    narrow = S.bootstrap(ev2, draws=100)["ci"]["F.Tc.1.expectancy"]
    assert wide[1] - wide[0] > narrow[1] - narrow[0]


def _boot(to, tc):
    ci = {}
    for s in C.SETS:
        for k, (lo, hi) in zip(S.KEYS, to, strict=True):
            ci[f"{s}.K_minus_To.{k}"] = [lo, hi]
        for k, (lo, hi) in zip(S.KEYS, tc, strict=True):
            ci[f"{s}.K_minus_Tc.{k}"] = [lo, hi]
    return {"ci": ci}


def test_verdict_rules():
    big = C.MIN_CLUSTERS
    assert S.verdict(_boot([(0.1, 0.2)] * 2, [(0.2, 0.3)] * 2), big - 1) == (
        "INSUFFICIENT_SAMPLE"
    )
    # K beats even the optimistic T for both targets
    assert S.verdict(_boot([(0.01, 0.2)] * 2, [(0.1, 0.3)] * 2), big) == "K_BETTER"
    # one target short of it
    assert (
        S.verdict(_boot([(0.01, 0.2), (-0.01, 0.2)], [(0.1, 0.3)] * 2), big)
        == "INCONCLUSIVE"
    )
    # T beats K even against the conservative T
    assert S.verdict(_boot([(-0.3, -0.1)] * 2, [(-0.2, -0.01)] * 2), big) == "T_BETTER"
    m = C.EQUIVALENCE_MARGIN_R
    inside = [(-m + 0.01, m - 0.01)] * 2
    assert S.verdict(_boot(inside, inside), big) == "NO_DIFFERENCE"
    assert (
        S.verdict(_boot(inside, [(-m - 0.01, 0.0), (0.0, 0.0)]), big) == "INCONCLUSIVE"
    )
    missing = _boot(inside, inside)
    missing["ci"]["F.K_minus_Tc.1"] = [None, None]
    assert S.verdict(missing, big) == "INSUFFICIENT_SAMPLE"


def test_analyze_reports_both_sets_and_both_timeframes():
    ev = _events(30)
    ev2 = ev.copy()
    ev2["tf"] = "4h"
    out = S.analyze(pd.concat([ev, ev2], ignore_index=True))
    assert set(out) == set(C.TIMEFRAMES)
    for tf in C.TIMEFRAMES:
        assert set(out[tf]["verdict"]) == set(C.SETS)
        assert out[tf]["verdict"]["F"] == "INSUFFICIENT_SAMPLE"  # 30 legs < 300
        assert out[tf]["exit_mix"]["F.K.1"]["target"] > 0
