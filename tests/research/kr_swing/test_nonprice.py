from datetime import datetime, timedelta
from types import SimpleNamespace

from research.kr_swing.nonprice import (
    KST,
    Evidence,
    Signal,
    attach,
    compare,
    direct_positive,
)

CAPTURE = datetime(2026, 12, 4, 21, tzinfo=KST)
BEFORE = CAPTURE - timedelta(seconds=1)
AFTER = CAPTURE + timedelta(seconds=1)


def test_join_requires_strict_receipt_and_same_day_collection_proof():
    signal = Signal(1, CAPTURE.date(), "A", CAPTURE)
    inputs = attach(
        signal,
        [
            Evidence("news", BEFORE, "industry", 1),
            Evidence("news", CAPTURE, "direct", 1),
            Evidence("toss_ai", AFTER, "direct", 1),
            Evidence("dart", BEFORE - timedelta(days=1), "direct", 1),
        ],
        {"dart": BEFORE, "naver_disclosure": CAPTURE, "toss_ai": AFTER},
    )

    assert inputs["dart"].state == "confirmed_none"
    assert inputs["naver_disclosure"].state == "not_collected"
    assert inputs["toss_ai"].state == "not_collected"
    assert inputs["peer_strength"].state == "not_collected"
    assert inputs["news"].state == "present"
    assert len(inputs["news"].evidence) == 1
    assert not direct_positive(inputs)


def test_compare_matches_within_each_group_and_date_and_reports_stored_returns():
    signals, inputs, outcomes = [], {}, {}
    for group in ("A", "B"):
        for offset, count in enumerate((1, 2, 0)):
            capture = CAPTURE + timedelta(days=offset)
            for index in range(3):
                signal = Signal(len(signals), capture.date(), group, capture)
                signals.append(signal)
                inputs[signal.id] = attach(
                    signal,
                    [Evidence("toss_ai", capture - timedelta(seconds=1), "direct", 1)]
                    if index < count
                    else [],
                    {},
                )
                outcomes[signal.id] = [
                    SimpleNamespace(
                        kind="horizon",
                        horizon=20,
                        net_return=offset + index / 10,
                        fill_status="filled",
                    )
                ]
    result = compare(signals, inputs, outcomes)
    assert result == compare(list(reversed(signals)), inputs, outcomes)
    for data in result["groups"].values():
        assert data["price_only"]["signals"] == 9
        assert (
            data["direct_positive"]["signals"] == data["matched_count"]["signals"] == 3
        )
        assert data["direct_positive"]["horizons"][20]["mean"] == (0 + 1 + 1.1) / 3
        assert data["matched_count"]["horizons"][20]["median"] >= 1
        assert data["direct_positive"]["horizons"][5]["missing_outcome"] == 3
        assert data["coverage"]["toss_ai"]["not_collected"] == 6
