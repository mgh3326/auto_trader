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
