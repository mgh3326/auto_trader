from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.events import cluster_events, in_window
from research.upbit_support_ladder.run import (
    Prepared,
    counts,
    prepare,
    window_results,
)
from research.upbit_support_ladder.stats import bootstrap_diff, verdict

from .helpers import T0, series_panel

pytestmark = pytest.mark.unit


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _crash_series(n: int = 1500, crash_at: int = 1000, seed: int = 0) -> list[float]:
    rng = np.random.default_rng(seed)
    closes = list(1000.0 + rng.normal(0, 1.0, n))
    closes[500] = 850.0  # an unbroken swing low inside the 672-slot lookback, far below
    for i in range(crash_at, crash_at + 20):
        closes[i] = 1000.0 - 6.0 * (i - crash_at + 1)
    for i in range(crash_at + 20, n):
        closes[i] = 880.0 + rng.normal(0, 1.0)
    return closes


def _prep(closes: list[float]) -> Prepared:
    return prepare({"KRW-BTC": series_panel(closes)})


WINDOW = (_iso(T0), _iso(T0 + 1500 * 900))


def test_a_crash_with_a_support_below_becomes_one_event_with_all_arms_run():
    prep = _prep(_crash_series())
    out = window_results(prep, *WINDOW)
    assert out["counts"]["events"] >= 1
    first = out["_events"][0]
    # a decline out of a quiet 48 h is labelled by its context at the trigger: range
    assert first.regime == "range"
    assert first.supports and first.supports[0].level < first.p0
    results = out["_results"][(first.market, first.slot)]
    assert set(results) == {"a", "b", "c", "d"}
    assert results["c"].h24.net == 0.0


def test_window_results_do_not_depend_on_bars_after_the_window_end():
    base = _crash_series()
    changed = list(base)
    for i in range(1400, len(changed)):
        changed[i] += 120.0  # after the window below ends
    end = _iso(T0 + 1200 * 900)
    a = window_results(_prep(base), _iso(T0), end)
    b = window_results(_prep(changed), _iso(T0), end)
    keyed = lambda out: [  # noqa: E731
        (e.market, e.slot, out["_results"][(e.market, e.slot)]["a"].h24.net)
        for e in out["_events"]
    ]
    assert keyed(a) == keyed(b)


def test_counts_never_simulate_an_arm():
    prep = _prep(_crash_series())
    out = counts(prep, *WINDOW)
    assert {"events", "clusters", "n_supports", "skipped"} <= set(out)
    assert not any("net" in key for key in out)


def test_events_outside_a_window_are_not_in_its_results():
    prep = _prep(_crash_series())
    early = (_iso(T0), _iso(T0 + 900 * 900))  # ends before the crash
    out = window_results(prep, *early)
    assert out["counts"]["events"] == 0
    assert out["primary"]["verdict"] == "INSUFFICIENT_SAMPLE"


def test_clusters_are_the_unit_of_inference():
    prep = _prep(_crash_series())
    events = in_window(prep.events, 0, 2**40)
    clusters = cluster_events(events)
    out = window_results(prep, *WINDOW)
    assert out["primary"]["n_clusters"] == len(clusters)
    assert out["primary"]["n_clusters"] <= len(events)


def test_verdict_rules():
    def pair(lo, hi):
        return {"n": 40, "mean": (lo + hi) / 2, "lo": lo, "hi": hi}

    good = {"d-a": pair(0.1, 0.5), "d-b": pair(0.2, 0.6), "d-c": pair(0.05, 0.4)}
    assert verdict(good, 40) == "SUPPORTED"
    assert verdict(good, C.MIN_CLUSTERS - 1) == "INSUFFICIENT_SAMPLE"
    mixed = {**good, "d-b": pair(-0.2, 0.3)}
    assert verdict(mixed, 40) == "INCONCLUSIVE"
    worse = {**good, "d-c": pair(-0.5, -0.1)}
    assert verdict(worse, 40) == "NOT_SUPPORTED"


def test_bootstrap_is_seeded_and_paired():
    x = np.array([0.5, 0.6, 0.4, 0.55] * 10)
    y = np.array([0.1, 0.2, 0.0, 0.15] * 10)
    a = bootstrap_diff(x, y)
    b = bootstrap_diff(x, y)
    assert a == b
    assert a["lo"] > 0 and a["mean"] == pytest.approx(0.4)


def test_the_window_results_are_json_serialisable_for_the_one_test_look():
    """The sealed run writes ``canonical(results)``; a key type that fails there would burn the look."""

    import json

    from research.upbit_support_ladder.run import canonical, strip

    prep = _prep(_crash_series())
    out = strip(window_results(prep, *WINDOW))
    assert json.loads(canonical(out))["counts"]["events"] == out["counts"]["events"]
    assert all(isinstance(k, str) for k in out["counts"]["skipped"])


def _registration(tmp_path, *, looks=None, tamper=None):
    """A tiny registered world: dataset root, manifest and registry that agree."""

    import json

    from research.upbit_support_ladder import config as C
    from research.upbit_support_ladder.run import (
        HYPOTHESIS_ID,
        canonical_manifest_sha,
        frozen_code_hashes,
        manifest_sha,
    )

    root = tmp_path / "data"
    root.mkdir()
    (root / "manifest.json").write_text("{}")
    hashes = {
        f"code_{name.removesuffix('.py')}_sha256": h
        for name, h in frozen_code_hashes().items()
    }
    hashes["rule_constants"] = C.constants_line()
    hashes["dataset_full_manifest_sha256"] = manifest_sha(root)
    hashes.update(tamper or {})
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps(
            {"hypothesis_id": HYPOTHESIS_ID, "status": "sealed", "hashes": hashes}
        )
    )
    registry = tmp_path / "r.json"
    registry.write_text(
        json.dumps(
            {
                "hypotheses": [
                    {
                        "id": HYPOTHESIS_ID,
                        "manifest_sha256": canonical_manifest_sha(manifest),
                        "test_looks": looks or [],
                    }
                ]
            }
        )
    )
    return root, manifest, registry


def test_registration_check_passes_only_for_the_registered_code_data_and_manifest(
    tmp_path,
):
    from research.upbit_support_ladder.run import verify_registration

    root, manifest, registry = _registration(tmp_path)
    assert len(verify_registration(root, manifest, registry)) == 64

    (tmp_path / "x").mkdir()
    root, manifest, registry = _registration(
        tmp_path / "x", tamper={"code_events_sha256": "0" * 64}
    )
    with pytest.raises(RuntimeError, match="frozen code changed"):
        verify_registration(root, manifest, registry)


def test_registration_check_refuses_a_counted_look_and_a_changed_dataset(tmp_path):
    from research.upbit_support_ladder.run import verify_registration

    root, manifest, registry = _registration(tmp_path, looks=[{"seq": 1}])
    with pytest.raises(RuntimeError, match="already counts a look"):
        verify_registration(root, manifest, registry)

    (tmp_path / "y").mkdir()
    root, manifest, registry = _registration(tmp_path / "y")
    (root / "manifest.json").write_text('{"changed": true}')
    with pytest.raises(RuntimeError, match="not the registered one"):
        verify_registration(root, manifest, registry)


def test_the_sealed_test_claim_survives_failure_and_ignores_output_location(
    tmp_path, monkeypatch
):
    from research.upbit_support_ladder import run

    root, manifest, registry = _registration(tmp_path)
    monkeypatch.setattr(run.Path, "home", lambda: tmp_path)
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second = second_dir / "results.json"

    def fail_during_load(_root):
        # A second invocation while the first is inside the look must lose.
        with pytest.raises(RuntimeError, match="already opened"):
            run.test_look(root, second, manifest, registry)
        raise ValueError("synthetic load failure")

    monkeypatch.setattr(run, "load_perf", fail_during_load)
    with pytest.raises(ValueError, match="synthetic load failure"):
        run.test_look(root, tmp_path / "results.json", manifest, registry)
    with pytest.raises(RuntimeError, match="already opened"):
        run.test_look(root, second, manifest, registry)
    assert not second.exists()


def test_regime_uses_all_and_only_members_of_clusters_anchored_in_it():
    from .helpers import event, make_panel, rebuild, set_minute

    btc_panel, _ = make_panel()
    _, eth_minutes = make_panel(market="KRW-ETH")
    anchor = event(regime="drop")
    member = event(market="KRW-ETH", regime="range", slot=anchor.slot + 1)
    set_minute(eth_minutes, (member.slot + 1) * 15, 1000, 1000, 989, 1000)
    prep = Prepared(
        {"KRW-BTC": btc_panel, "KRW-ETH": rebuild(eth_minutes, "KRW-ETH")},
        [anchor, member],
        [],
    )
    rows = window_results(prep, *WINDOW)["per_regime"]
    assert rows["drop"]["n_events"] == 2
    assert rows["drop"]["n_clusters"] == 1
    assert rows["drop"]["arms"]["a"]["fill_rate_events"] == 0.5
    assert rows["range"]["n_events"] == rows["range"]["n_clusters"] == 0
