"""Cluster sums, bootstrap and the pre-registered verdict (hk 8862)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.order_block import config as C
from research.order_block import stats as S

pytestmark = pytest.mark.unit


def _rows(spec):
    """``spec`` = (kind, week, net_R, retest, swept) tuples -> a rows frame."""

    out = []
    for i, (kind, week, net, retest, swept) in enumerate(spec):
        out.append(
            {
                "symbol": "BTCUSDT",
                "tf": "1h",
                "kind": kind,
                "sign": 1,
                "anchor": f"a{i}",
                "week": week,
                "swept": swept,
                "at_channel": False,
                "formed_t": i,
                "state": "expired_touched",
                "retest": retest,
                "deepest": 1 if retest else 0,
                "stopped": net < 0,
                "t1": net > 0,
                "exit": "stopped" if net < 0 else "expiry_open",
                "gross_R": net,
                "net_R": net,
                "amb_fill_stop": False,
                "amb_fill_target": False,
                "amb_stop_target": False,
                "amb_t1_stop": False,
            }
        )
    return pd.DataFrame(out)


def test_cluster_sums_and_the_point_difference_are_per_candidate_means():
    rows = _rows(
        [
            ("E", "w1", 1.0, True, False),
            ("E", "w1", -1.0, True, True),
            ("E", "w2", 0.0, False, False),
            ("C", "w1", -1.0, True, False),
            ("C", "w2", 0.0, False, True),
        ]
    )
    M, cols = S.cluster_matrix(rows, "week")
    assert M.shape == (2, len(cols))
    est = S._est(M.sum(axis=0), cols)
    assert est["E.net"] == pytest.approx(0.0)
    assert est["C.net"] == pytest.approx(-0.5)
    assert est["D.net"] == pytest.approx(0.5)
    assert est["E.retest"] == pytest.approx(2 / 3)
    # ES holds the swept block only, CS the swept control only
    assert est["ES.n"] == 1 and est["CS.n"] == 1
    assert est["DS.net"] == pytest.approx(-1.0 - 0.0)


def test_invalidated_boxes_count_as_zero_in_the_board_semantics_column():
    rows = _rows([("E", "w1", -1.0, True, False), ("E", "w1", 1.0, True, False)])
    rows.loc[0, "state"] = "invalidated"
    M, cols = S.cluster_matrix(rows, "week")
    est = S._est(M.sum(axis=0), cols)
    assert est["E.net"] == pytest.approx(0.0) and est["E.inv0"] == pytest.approx(0.5)


def test_bootstrap_is_deterministic_and_resamples_whole_clusters():
    rng = np.random.default_rng(1)
    spec = []
    for w in range(40):
        for _ in range(5):
            spec.append(("E", f"w{w}", float(rng.normal(0.3, 1)), True, False))
            spec.append(("C", f"w{w}", float(rng.normal(0.0, 1)), True, False))
    rows = _rows(spec)
    a = S.bootstrap(rows, "week", draws=400)
    b = S.bootstrap(rows, "week", draws=400)
    assert a == b and a["n_clusters"] == 40
    lo, hi = a["ci"]["D.net"]
    assert lo < a["point"]["D.net"] < hi


def _boot(lo, hi):
    return {"ci": {"D.net": [lo, hi]}}


def test_the_verdict_rule():
    big = C.MIN_CANDIDATES
    assert S.verdict(_boot(0.1, 0.2), big - 1, big) == "INSUFFICIENT_SAMPLE"
    assert S.verdict(_boot(0.1, 0.2), big, big - 1) == "INSUFFICIENT_SAMPLE"
    assert S.verdict(_boot(0.01, 0.2), big, big) == "E_BETTER"
    assert S.verdict(_boot(-0.2, -0.01), big, big) == "CONTROL_BETTER"
    assert S.verdict(_boot(-0.04, 0.04), big, big) == "NO_DIFFERENCE"
    assert S.verdict(_boot(-0.04, 0.2), big, big) == "INCONCLUSIVE"
    assert S.verdict({"ci": {"D.net": [None, None]}}, big, big) == "INSUFFICIENT_SAMPLE"


def test_analyze_reports_both_timeframes_and_the_three_arms():
    rows = _rows([("E", "w1", 1.0, True, True), ("C", "w1", 0.0, False, True)])
    out = S.analyze(rows)
    assert set(out) == {"1h", "4h"}
    assert out["1h"]["candidates_E"] == 1 and out["4h"]["candidates_E"] == 0
    assert set(out["1h"]["arms"]) == {"E", "ES", "EC"}
    assert out["1h"]["verdict"] == "INSUFFICIENT_SAMPLE"
    assert out["1h"]["arms"]["E"]["arm"]["retest_rate"] == 1.0
