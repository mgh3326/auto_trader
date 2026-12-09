"""The report renderer turns results into the markers the registry lint reads."""

from __future__ import annotations

import json

import pytest

from research.upbit_support_ladder import config as C
from research.upbit_support_ladder import report as R
from research.upbit_support_ladder.run import _listing, canonical, strip, window_results

from .test_run import WINDOW, _crash_series, _prep

pytestmark = pytest.mark.unit


def _results() -> dict:
    prep = _prep(_crash_series())
    main = window_results(prep, *WINDOW)
    sens = {
        f"slip_{s}": strip(window_results(prep, *WINDOW, slip=s)) for s in (0.0, 0.002)
    }
    return json.loads(
        canonical(
            {
                "dataset_manifest_sha256": "d" * 64,
                "constants": C.constants_line(),
                "test": strip(main),
                "sensitivity": sens,
                "dev": strip(main),
                "events": _listing(
                    main["_events"], main["_results"], main["_clusters"], prep.panels
                ),
            }
        )
    )


def test_the_report_carries_the_registry_markers_and_every_arm():
    text = R.render(
        _results(),
        None,
        manifest_sha256="a" * 64,
        conclusion="c",
        commands="x",
    )
    assert "Experiment-Manifest-Sha256: " + "a" * 64 in text
    assert "Experiment-Test-Look: yes" in text
    for arm in "abcd":
        assert f"({arm})" in text
    for regime in ("drop(", "range(", "re-drop("):
        assert regime in text


def test_the_event_day_section_says_so_when_there_is_nothing_to_show():
    case = {
        "strict": {"window": ["a", "b"], "n_events": 0, "skipped": []},
        "extended": {"window": ["a", "b"], "n_events": 0, "events": [], "skipped": []},
        "depth_profile": {},
        "d_trigger": C.D_TRIGGER,
        "d_rearm": C.D_REARM,
        "dataset_perf_sha256": "p",
        "dataset_repro_sha256": "r",
    }
    text = R.render(
        _results(), case, manifest_sha256="a" * 64, conclusion="c", commands="x"
    )
    assert "**0건**" in text
    assert "성과가 아니다" in text


def test_render_includes_one_hour_cluster_median_overall_and_by_regime():
    results = _results()
    assert results["test"]["per_regime"]["range"]["arms"]["c"]["net_1h_median"] == 0
    text = R.render(
        results, None, manifest_sha256="a" * 64, conclusion="c", commands="x"
    )
    assert text.count("| 1h 중앙값 |") >= 4


@pytest.mark.parametrize("mismatch", ["manifest", "dataset", "case"])
def test_report_cli_rejects_mismatched_artifacts_before_writing(tmp_path, mismatch):
    from research.upbit_support_ladder import cli
    from research.upbit_support_ladder.run import canonical_manifest_sha

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"hashes": {"dataset_full_manifest_sha256": "d" * 64}})
    )
    results = _results()
    results["manifest_sha256"] = canonical_manifest_sha(manifest)
    case = {
        "strict": {"window": ["a", "b"], "n_events": 0, "skipped": []},
        "extended": {"window": ["a", "b"], "n_events": 0, "events": [], "skipped": []},
        "depth_profile": {},
        "d_trigger": C.D_TRIGGER,
        "d_rearm": C.D_REARM,
        "dataset_perf_sha256": "d" * 64,
        "dataset_repro_sha256": "r",
    }
    if mismatch == "manifest":
        results["manifest_sha256"] = "f" * 64
    elif mismatch == "dataset":
        results["dataset_manifest_sha256"] = "f" * 64
    else:
        case["dataset_perf_sha256"] = "f" * 64
    (tmp_path / "results.json").write_text(json.dumps(results))
    (tmp_path / "case.json").write_text(json.dumps(case))
    (tmp_path / "fragment.md").write_text("fixture")
    out = tmp_path / "report.md"
    registered = tmp_path / "registered.md"
    with pytest.raises(ValueError, match="does not match"):
        _render_cli(cli, tmp_path, manifest, out, registered)
    assert not out.exists()
    assert not registered.exists()


def _render_cli(cli, root, manifest, out, registered):
    return cli.main(
        [
            "report",
            "--manifest",
            str(manifest),
            "--results",
            str(root / "results.json"),
            "--case",
            str(root / "case.json"),
            "--commands",
            str(root / "fragment.md"),
            "--conclusion",
            str(root / "fragment.md"),
            "--out",
            str(out),
            "--registered-out",
            str(registered),
        ]
    )
