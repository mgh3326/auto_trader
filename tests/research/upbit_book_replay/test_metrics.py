from __future__ import annotations

import numpy as np

from research.upbit_book_replay import metrics
from tests.research.upbit_book_replay.fixture import ASKS, BIDS, book, trade
from tests.research.upbit_book_replay.test_replay_rules import run, tail


def rows_for(records, strategies, side="buy"):
    return {
        ep.strategy: metrics.episode_row(ep)
        for ep in run(records, strategies=strategies, side=side).episodes
    }


def test_shortfall_signs_buy_and_sell() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(10, 2998, 999, "ASK"),
    ] + tail()
    buy = rows_for(recs, ("taker_now", "join_touch"))
    # mid 3,000: taking the 3,001 ask costs 3.3333 bp, the 2,999 bid fill gains it
    assert buy["taker_now"]["is_bp_300"] == "3.3333"
    assert buy["join_touch"]["is_bp_300"] == "-3.3333"
    assert (
        buy["join_touch"]["improve_mid_bp"] == "3.3333"
        and buy["join_touch"]["improve_far_bp"] == "6.6667"
    )
    assert (
        buy["join_touch"]["markout_bp_60"] == "3.3344"
    )  # mid 3,000 one minute after buying at 2,999
    sell = rows_for(recs, ("taker_now",), side="sell")
    assert sell["taker_now"]["is_bp_300"] == "3.3333"


def test_unfilled_quantity_is_completed_at_the_far_touch() -> None:
    recs = [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS)] + tail()
    r = rows_for(recs, ("join_touch",))["join_touch"]
    assert r["fill_rate_300"] == "0.000000" and r["fill_rate"] == "0.000000"
    assert r["is_bp_300"] == r["nonfill_bp_300"] == "3.3333"
    assert r["improve_mid_bp"] == "" and r["markout_bp_60"] == ""  # unknown, never 0


def test_unknown_mark_and_excluded_episode_are_empty() -> None:
    recs = [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS), book(100, BIDS, ASKS)]
    r = rows_for(recs, ("taker_now",))["taker_now"]
    assert r["valid"] == 0 and r["is_bp_60"] == "" and r["is_bp_900"] == ""
    assert (
        r["fill_rate"]
        == r["fill_rate_60"]
        == r["full_fill"]
        == r["improve_mid_bp"]
        == ""
    )


def test_pairing_uses_the_same_decision_and_side() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(10, 2998, 999, "ASK"),
    ] + tail()
    rp = run(recs, strategies=("taker_now", "join_touch"))
    rows = [metrics.episode_row(ep) for ep in rp.episodes]
    ps = metrics.pair(rows, "KRW-XRP", "join_touch", 100_000, 300)
    assert ps.deltas.tolist() == [-6.6666]


def test_bootstrap_is_deterministic_and_verdicts_follow_the_ci() -> None:
    rng = np.random.default_rng(1)
    deltas = rng.normal(-2.0, 1.0, 2_000)
    clusters = np.repeat(np.arange(200), 10)
    a = metrics.cluster_bootstrap_ci(deltas, clusters, 0.99)
    assert a == metrics.cluster_bootstrap_ci(deltas, clusters, 0.99)
    days = [f"d{i}" for i in range(7)]
    ps = metrics.PairSet(
        "KRW-BTC", "join_touch", 1_000_000, 300, deltas, clusters, tuple(days)
    )
    assert metrics.verdict(ps, days)["verdict"] == "PASSIVE_CHEAPER"
    ps_up = metrics.PairSet(
        "KRW-BTC", "join_touch", 1_000_000, 300, -deltas, clusters, tuple(days)
    )
    assert metrics.verdict(ps_up, days)["verdict"] == "TAKER_CHEAPER"
    flat = metrics.PairSet(
        "KRW-BTC", "join_touch", 1_000_000, 300, deltas + 2.0, clusters, tuple(days)
    )
    assert metrics.verdict(flat, days)["verdict"] == "INCONCLUSIVE"
    assert metrics.verdict(ps, days[:6])["verdict"] == "INSUFFICIENT_SAMPLE"
    few = metrics.PairSet(
        "KRW-BTC",
        "join_touch",
        1_000_000,
        300,
        deltas[:499],
        clusters[:499],
        tuple(days),
    )
    assert metrics.verdict(few, days)["verdict"] == "INSUFFICIENT_SAMPLE"


def test_family_is_twelve_and_level_is_bonferroni() -> None:
    assert metrics.FAMILY_SIZE == 12
    v = metrics.verdict(
        metrics.PairSet(
            "KRW-BTC", "join_touch", 1, 300, np.array([]), np.array([]), ()
        ),
        [],
    )
    assert (
        v["ci_level"] == round(1 - 0.05 / 12, 6)
        and v["verdict"] == "INSUFFICIENT_SAMPLE"
    )


def test_pairs_can_be_limited_to_covered_days() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(10, 2998, 999, "ASK"),
    ] + tail()
    rows = [
        metrics.episode_row(ep)
        for ep in run(recs, strategies=("taker_now", "join_touch")).episodes
    ]
    assert (
        metrics.pair(
            rows, "KRW-XRP", "join_touch", 100_000, 300, ["2026-11-18"]
        ).deltas.size
        == 0
    )
    assert (
        metrics.pair(
            rows, "KRW-XRP", "join_touch", 100_000, 300, ["2026-11-17"]
        ).deltas.size
        == 1
    )
