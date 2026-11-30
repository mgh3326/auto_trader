"""hk 7589: session reconstruction of one KR day from stored minute bars."""

from __future__ import annotations

from datetime import time
from decimal import Decimal

import pytest

from app.services.kr_session_replay.model import KRX, NTX
from app.services.kr_session_replay.segments import (
    AMBIGUOUS_AT_CLOSE,
    KRX_CLOSING_PRICE_TRADE,
    NXT_CONTINUOUS,
    UNCLASSIFIED_NO_CLOSE,
    at_kst,
    classify_closing_window,
    first_touch,
    krx_regular_close,
    reconstruct,
)
from tests.services.kr_session_replay.fixtures import (
    DAY,
    OFFICIAL_000660,
    bar,
    minutes_000660,
)

pytestmark = pytest.mark.unit


def test_000660_nxt_after_matches_the_stated_facts() -> None:
    session = reconstruct(minutes_000660(), DAY, OFFICIAL_000660)
    after = session["nxt_after"]
    assert after["first_bar_start"] == "2026-11-30T16:31:00+09:00"
    assert after["open"] == "1238000"
    assert after["close"] == "1249000"
    assert after["close_bar_start"] == "2026-11-30T19:58:00+09:00"
    assert after["high"] == "1249000"
    # 236 of 240 minutes have no stored row: reported, not called missing.
    assert after["minutes_without_row"] == 236

    touch = first_touch(
        minutes_000660(),
        Decimal("1245000"),
        side="at_or_above",
        after=at_kst(DAY, time(16, 30)),
        before=at_kst(DAY, time(20, 0)),
    )
    assert touch is not None and touch.venue == NTX
    assert touch.start == at_kst(DAY, time(19, 39))


def test_regular_close_prefers_the_auction_revision_and_checks_krx_file() -> None:
    close = krx_regular_close(minutes_000660(), DAY, OFFICIAL_000660)
    assert close["close"] == "1240000"
    assert close["basis"] == "auction_revision"
    assert close["auction_bar_close"] == "1236000"  # the partial stored row
    assert close["agreement"] == "agree"
    assert close["confirmed"] is True


def test_regular_close_disagreement_is_not_confirmed() -> None:
    official = type(OFFICIAL_000660)(
        close=Decimal("1241000"), first_received_at=OFFICIAL_000660.first_received_at
    )
    close = krx_regular_close(minutes_000660(), DAY, official)
    assert close["agreement"] == "disagree"
    assert close["confirmed"] is False


def test_unrevised_auction_bar_alone_is_not_a_confirmed_close() -> None:
    rows = [
        bar(time(15, 30), KRX, 1_236_000, 1_236_000, 1_236_000, 1_236_000),
    ]
    close = krx_regular_close(rows, DAY, None)
    assert close["basis"] == "unrevised_auction_bar"
    assert close["confirmed"] is False


def test_closing_window_split_by_venue_and_official_close() -> None:
    window = reconstruct(minutes_000660(), DAY, OFFICIAL_000660)["window_1540_1600"]
    assert window["label_counts"] == {
        KRX_CLOSING_PRICE_TRADE: 1,
        AMBIGUOUS_AT_CLOSE: 1,
        NXT_CONTINUOUS: 1,
    }
    assert {row["stored_segment"] for row in window["bars"]} == {"UNKNOWN"}
    assert window["nxt_continuous_summary"]["rows"] == 1


def test_closing_window_without_official_close_stays_unclassified() -> None:
    ntx = bar(time(15, 41), NTX, 1_240_000, 1_241_000, 1_239_000, 1_239_000)
    assert classify_closing_window(ntx, None) == UNCLASSIFIED_NO_CLOSE
    # Only the unrevised bar is known: it is not used as the reference.
    rows = [bar(time(15, 30), KRX, 1_236_000, 1_236_000, 1_236_000, 1_236_000), ntx]
    window = reconstruct(rows, DAY, None)["window_1540_1600"]
    assert window["close_reference"] is None
    assert window["label_counts"] == {UNCLASSIFIED_NO_CLOSE: 1}


def test_empty_day_reports_no_stored_bars() -> None:
    session = reconstruct([], DAY, None)
    assert session["krx_regular_close"]["basis"] == "missing"
    assert session["nxt_after"]["readiness"] == "no_stored_bars"


def test_window_split_uses_the_official_close_when_the_revision_disagrees() -> None:
    # hk 7589 review: revision 1,240,000 vs KRX official 1,241,000. A flat NTX
    # bar at the official close is ambiguous, not proven NXT continuous.
    official = type(OFFICIAL_000660)(
        close=Decimal("1241000"), first_received_at=OFFICIAL_000660.first_received_at
    )
    rows = [
        *[row for row in minutes_000660() if row.start != at_kst(DAY, time(15, 41))],
        bar(time(15, 41), NTX, 1_241_000, 1_241_000, 1_241_000, 1_241_000),
    ]
    window = reconstruct(rows, DAY, official)["window_1540_1600"]
    assert window["close_reference"] == "1241000"
    assert window["close_reference_basis"] == "krx_official_daily"
    labels = {
        (row["venue"], row["bar_start"][11:16]): row["label"] for row in window["bars"]
    }
    assert labels[("NTX", "15:41")] == AMBIGUOUS_AT_CLOSE
    assert labels[("NTX", "15:40")] == NXT_CONTINUOUS  # 1,240,000 is off the close


def test_window_starts_at_1540_for_krx_too() -> None:
    rows = [
        *minutes_000660(),
        bar(time(15, 35), KRX, 1_240_000, 1_240_000, 1_240_000, 1_240_000),
    ]
    window = reconstruct(rows, DAY, OFFICIAL_000660)["window_1540_1600"]
    assert window["label_counts"][KRX_CLOSING_PRICE_TRADE] == 1
    assert all(row["bar_start"][11:16] >= "15:40" for row in window["bars"])
