"""market_event and notice folding into closed event reasons (hk 7356)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates import events as ev
from app.services.upbit_market_event import classify_market_event
from tests.services.upbit_exec_candidates._fixtures import NOW

pytestmark = pytest.mark.unit

FEED_OK = ev.NoticeFeed(state=ev.NOTICE_FEED_OK, newest_received_at=NOW)


def _state(
    *, warning=False, caution=None, observed=NOW - timedelta(hours=1), payload=True
):
    market_event = (
        {"warning": warning, "caution": caution or {"PRICE_FLUCTUATIONS": False}}
        if payload
        else None
    )
    return classify_market_event(
        market="KRW-AAA", market_event=market_event, observed_at=observed, now=NOW
    )


def _notice(kind: str, hours_ago: float, notice_id: str = "1") -> ev.Notice:
    return ev.Notice(
        base="AAA",
        kind=kind,
        released_at=NOW - timedelta(hours=hours_ago),
        source_event_id=notice_id,
        first_received_at=NOW - timedelta(hours=hours_ago),
    )


def test_clean_market_has_no_reasons_and_token_unlock_is_unknown() -> None:
    view = ev.judge(market="KRW-AAA", market_event=_state(), notices=(), feed=FEED_OK)
    assert view.reasons == ()
    assert view.deposit_withdrawal == ev.DEPOSIT_NONE_NOTICED
    assert view.delisting_notice is False
    assert view.as_dict()["token_unlock"] == {
        "state": "unknown",
        "reason": "source_absent",
    }


def test_deposit_suspension_is_its_own_flag_not_a_halt() -> None:
    view = ev.judge(
        market="KRW-AAA",
        market_event=_state(),
        notices=[_notice("deposit_withdrawal_suspend", 2)],
        feed=FEED_OK,
    )
    assert view.reasons == (c.REASON_DEPOSIT_WITHDRAWAL_SUSPENDED,)
    assert view.deposit_withdrawal == ev.DEPOSIT_SUSPENDED
    assert view.as_dict()["trading_halt_inferred_from_deposit_withdrawal"] is False


def test_a_later_resume_clears_the_suspension() -> None:
    view = ev.judge(
        market="KRW-AAA",
        market_event=_state(),
        notices=[
            _notice("deposit_withdrawal_resume", 1, "2"),
            _notice("deposit_withdrawal_suspend", 5, "1"),
        ],
        feed=FEED_OK,
    )
    assert view.deposit_withdrawal == ev.DEPOSIT_RESUMED
    assert view.reasons == ()


def test_delisting_notice_and_caution_and_warning() -> None:
    view = ev.judge(
        market="KRW-AAA",
        market_event=_state(warning=True, caution={"TRADING_VOLUME_SOARING": True}),
        notices=[_notice("delisting", 3)],
        feed=FEED_OK,
    )
    assert view.reasons == (
        c.REASON_WARNING,
        c.REASON_CAUTION,
        c.REASON_DELISTING_NOTICE,
    )


def test_designation_notice_newer_than_the_stored_state_is_a_warning() -> None:
    view = ev.judge(
        market="KRW-AAA",
        market_event=_state(observed=NOW - timedelta(hours=10)),
        notices=[_notice("warning_designation", 1)],
        feed=FEED_OK,
    )
    assert view.reasons == (c.REASON_WARNING,)
    older = ev.judge(
        market="KRW-AAA",
        market_event=_state(observed=NOW - timedelta(minutes=10)),
        notices=[_notice("warning_designation", 1)],
        feed=FEED_OK,
    )
    assert older.reasons == ()


@pytest.mark.parametrize(
    "market_event",
    [
        None,
        "absent_payload",
        "stale",
    ],
)
def test_unknown_or_stale_market_event_is_unknown_event_state(market_event) -> None:
    if market_event == "absent_payload":
        state = _state(payload=False)
    elif market_event == "stale":
        state = _state(observed=NOW - timedelta(hours=40), caution={"X": True})
    else:
        state = None
    view = ev.judge(market="KRW-AAA", market_event=state, notices=(), feed=FEED_OK)
    assert view.reasons == (c.REASON_UNKNOWN_EVENT_STATE,)


@pytest.mark.parametrize(
    "feed_state",
    [ev.NOTICE_FEED_STALE, ev.NOTICE_FEED_EMPTY, ev.NOTICE_FEED_UNREADABLE],
)
def test_unknown_notice_feed_makes_deposit_and_delisting_unknown(feed_state) -> None:
    view = ev.judge(
        market="KRW-AAA",
        market_event=_state(),
        notices=(),
        feed=ev.NoticeFeed(state=feed_state, newest_received_at=None),
    )
    assert view.reasons == (c.REASON_UNKNOWN_EVENT_STATE,)
    assert view.deposit_withdrawal == ev.DEPOSIT_UNKNOWN
    assert view.delisting_notice is None


def test_notice_feed_state_by_newest_receipt() -> None:
    assert ev.notice_feed_state(None, NOW) == ev.NOTICE_FEED_EMPTY
    assert ev.notice_feed_state(NOW - timedelta(hours=47), NOW) == ev.NOTICE_FEED_OK
    assert ev.notice_feed_state(NOW - timedelta(hours=49), NOW) == ev.NOTICE_FEED_STALE


def test_event_change_against_the_previous_snapshot() -> None:
    assert ev.event_change((c.REASON_WARNING,), None, "KRW-AAA") == {"previous": None}
    assert ev.event_change(
        (c.REASON_WARNING,), {"KRW-AAA": [c.REASON_CAUTION]}, "KRW-AAA"
    ) == {
        "previous": "present",
        "added": [c.REASON_WARNING],
        "removed": [c.REASON_CAUTION],
    }
    # A market that was not a candidate last time had no event reasons read, so
    # nothing is called added (a month-old warning is not "new").
    assert ev.event_change((c.REASON_WARNING,), {"KRW-BBB": []}, "KRW-AAA") == {
        "previous": "not_a_candidate",
        "added": None,
        "removed": None,
    }
    # A stored snapshot with no candidate rows is still a previous snapshot.
    assert ev.event_change((c.REASON_WARNING,), {}, "KRW-AAA")["previous"] == (
        "not_a_candidate"
    )


def test_group_notices_drops_other_kinds() -> None:
    grouped = ev.group_notices([_notice("listing", 1), _notice("delisting", 2)])
    assert [n.kind for n in grouped["AAA"]] == ["delisting"]
