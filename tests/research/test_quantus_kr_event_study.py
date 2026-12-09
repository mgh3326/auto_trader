import gzip
import json
from dataclasses import replace
from datetime import date, datetime

import pytest

from research.quantus_kr_event_study import (
    KST,
    Session,
    Signal,
    entry_index,
    read_signals,
    study,
)


def close(day):
    return datetime(2026, 12, day, 15, 30, tzinfo=KST)


def signal(symbol, published):
    return Signal(symbol, date(2026, 12, 7), published, ("strong",), 90)


def session(day, prices):
    return Session(close(day), frozenset({"A", "B"}), prices)


def test_entry_is_strictly_after_publication():
    sessions = [close(8), close(9), close(10)]
    assert entry_index(signal("A", close(8).replace(hour=12)), sessions) == 0
    assert entry_index(signal("A", close(8)), sessions) == 1
    assert entry_index(signal("A", None), sessions) == 1
    late_digest = replace(signal("A", None), digest_date=date(2026, 12, 9))
    assert entry_index(late_digest, sessions) == 2


def test_missing_bar_is_unmeasured():
    sessions = [session(8, {"A": 100, "B": 100}), session(9, {"B": 100})]
    result = study([signal("A", close(7))], sessions, close(9))[
        "badge/strong", 1, 0.0045
    ]
    assert result.events == result.unmeasured == result.baseline_unmeasured_members == 1
    assert result.mean_net_excess is None
    assert result.win_rate is None


def test_events_on_same_date_share_cluster_weight():
    sessions = [
        session(8, {"A": 100, "B": 100}),
        session(9, {"A": 120, "B": 100}),
        session(10, {"A": 120, "B": 140}),
    ]
    signals = [signal("A", close(7))] * 3 + [signal("A", close(8))]
    result = study(signals, sessions, close(10))["badge/strong", 1, 0.0045]
    assert result.events == 4
    assert result.dates == 2
    assert result.mean_net_excess == pytest.approx(-0.0545)
    assert result.interval == pytest.approx((-0.2045, 0.0955))


def test_unsettled_exits_and_longer_horizons_are_excluded():
    sessions = [session(8, {"A": 100, "B": 100}), session(9, {"A": 101, "B": 100})]
    signals = [signal("A", close(7))]
    assert study(signals, sessions, close(9).replace(hour=12)) == {}
    assert {key[1] for key in study(signals, sessions, close(9))} == {1}


def test_incompatible_mixed_source_endpoint_is_unmeasured():
    entry = session(8, {"A": 100, "B": 100})
    exit_session = replace(
        session(9, {"A": 120, "B": 100}),
        official_symbols=frozenset({"A"}),
        incompatible_official=frozenset({"A"}),
    )
    result = study([signal("A", close(7))], [entry, exit_session], close(9))[
        "badge/strong",
        1,
        0.0045,
    ]
    assert result.unmeasured == 1
    assert result.baseline_unmeasured_members == 1


def test_quantus_code_matches_settled_krx_short_code(tmp_path):
    archive = tmp_path / "digest.json.gz"
    with gzip.open(archive, "wt") as stream:
        json.dump(
            {
                "digests": {
                    "2026-12-07": {
                        "close_dates": {"KR": "2026-12-07"},
                        "rows": [
                            {
                                "country": "KR",
                                "code": "A0256C0",
                                "badges": ["strong"],
                                "rs": 90,
                            }
                        ],
                    }
                }
            },
            stream,
        )
    signals, excluded = read_signals(archive, {})
    assert excluded == 0
    assert signals[0].symbol == "0256C0"
