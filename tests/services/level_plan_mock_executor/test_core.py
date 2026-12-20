"""Decision table of the level-plan mock executor core (hk 8211)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from app.services.level_plan_mock_executor import core

from .helpers import NOW, D, leg, plan, quote

pytestmark = pytest.mark.unit


def decide(episode, q=None, *, superseded=False, entries_left=5, now=NOW, **options):
    return core.decide(
        episode=episode,
        quote=q,
        now=now,
        superseded=superseded,
        entries_left=entries_left,
        **options,
    )


def kinds(decision):
    return [(type(a).__name__, a.leg) for a in decision.actions]


def test_a_plan_cannot_ask_for_an_older_quote_than_the_send_check_accepts():
    # hk 8683: the plan may allow 30 s, the venues' send checks never accept past
    # the ceiling, so the decision step must not plan an entry the send refuses.
    params = {**plan().trigger_params, "max_quote_age_seconds": "30"}
    loose = plan(trigger_params=params)
    episode = core.Episode(loose)
    assert decide(episode, quote(ask="99.9", age=4)).reason == "entry"
    stale = decide(episode, quote(ask="99.9", age=6))
    assert kinds(stale) == [] and stale.reason == "quote_stale"
    # a plan that asks for a fresher quote still wins
    tight = plan(trigger_params={**params, "max_quote_age_seconds": "2"})
    assert decide(core.Episode(tight), quote(ask="99.9", age=3)).reason == "quote_stale"


# ----- entry ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "quote_args", "overrides", "expected"),
    [
        ("touch below limit", {"ask": "99.9"}, {}, "entry"),
        ("touch at limit", {"ask": "100"}, {}, "entry"),
        ("no touch", {"ask": "100.5"}, {}, "ask_above_buy_limit"),
        ("stale quote", {"age": 6}, {}, "quote_stale"),
        ("quote from future", {"age": -3}, {}, "quote_from_future"),
        ("other session", {"session": "us_regular"}, {}, "quote_other_session"),
        ("other venue", {"venue": "UPBIT"}, {}, "quote_other_venue"),
        (
            "invalidated",
            {"ask": "89", "bid": "88.5"},
            {},
            "invalidated",
        ),
        (
            "ask at invalidation",
            {"ask": "90", "bid": "89.5"},
            {},
            "invalidated",
        ),
        (
            "bid already at stop",
            {"ask": "96", "bid": "95"},
            {"price_lower": D("99")},
            "bid_at_or_below_stop",
        ),
        ("expired plan", {}, {"expiry": NOW - timedelta(seconds=1)}, "expired"),
        ("watch plan", {}, {"state": "watch"}, "plan_not_active"),
        (
            "old trigger kind",
            {},
            {"trigger_kind": "price_at_or_below"},
            "trigger_not_supported",
        ),
        (
            "notional above locked cap",
            {},
            {"quantity": D("20"), "price_lower": D("100"), "price_upper": D("101")},
            "notional_cap",
        ),
        ("not mock", {}, {"mock_only": False}, "plan_not_mock_buy"),
        ("missing target", {}, {"target_price": None}, "plan_field_missing"),
    ],
)
def test_new_entry_table(label, quote_args, overrides, expected):
    decision = decide(core.Episode(plan(**overrides)), quote(**quote_args))
    if expected == "entry":
        (action,) = decision.actions
        assert isinstance(action, core.Place)
        assert (action.leg, action.side, action.seq) == ("entry", "buy", 0)
        # limit at the plan order price, never above the plan upper bound
        assert action.price == D("100") <= D("101")
        assert action.qty == D("2")
    else:
        assert decision.actions == (), label
        assert decision.reason == expected, label


def test_entry_price_never_exceeds_upper_bound():
    # lower bound above upper bound would be invalid; a lower == upper plan prices at it
    decision = decide(
        core.Episode(plan(price_lower=D("100"), price_upper=D("100"))),
        quote(ask="99"),
    )
    assert decision.actions[0].price == D("100")


def test_no_quote_blocks_entry():
    assert decide(core.Episode(plan()), None).reason == "quote_unavailable"


def test_entry_budget_exhausted():
    decision = decide(core.Episode(plan()), quote(), entries_left=0)
    assert decision.reason == "entry_budget_exhausted"


def test_superseded_version_never_enters():
    decision = decide(core.Episode(plan()), quote(), superseded=True)
    assert decision.actions == ()
    assert decision.reason == "superseded"


# ----- target -----------------------------------------------------------------


def test_target_only_after_proven_fill():
    base = plan()
    q = quote(bid="99.5", ask="99.9")
    for status, filled in (("accepted", "0"), ("partially_filled", "1")):
        episode = core.Episode(base, entry=leg("entry", status, filled=filled))
        assert decide(episode, q).actions == (), status

    for status in ("canceled", "rejected"):
        episode = core.Episode(base, entry=leg("entry", status))
        assert decide(episode, q).actions == (), status

    episode = core.Episode(base, entry=leg("entry", "filled", filled="2", net="1.998"))
    (action,) = decide(episode, q).actions
    assert isinstance(action, core.Place)
    assert (action.leg, action.side, action.price) == ("target", "sell", D("110"))
    # the proven net position, not the plan quantity
    assert action.qty == D("1.998")


def test_target_for_partial_fill_after_entry_cancelled():
    episode = core.Episode(
        plan(), entry=leg("entry", "filled", filled="0.5", net="0.4995")
    )
    (action,) = decide(episode, quote()).actions
    assert action.qty == D("0.4995")


def test_a_terminal_target_gets_a_replacement_with_a_fresh_leg():
    # hk 8411 review: an expired or refused DAY target must not leave the proven
    # position without a profit exit; the old row is kept and its fills still
    # count, so the replacement is a new leg (seq 1) for the remaining position.
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "canceled"),
    )
    (action,) = decide(episode, quote(), replace_day_targets=True).actions
    assert (action.leg, action.seq, action.side, action.qty) == (
        "target",
        1,
        "sell",
        D("2"),
    )
    assert action.reason == "target_replacement"
    assert decide(episode, quote()).actions == ()


def test_a_partially_filled_terminal_target_replaces_only_the_remainder():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "canceled", filled="0.5", qty="2"),
    )
    (action,) = decide(episode, quote(), replace_day_targets=True).actions
    assert (action.leg, action.seq, action.qty) == ("target", 1, D("1.5"))


def test_working_target_holds():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "accepted"),
    )
    assert decide(episode, quote()).reason == "target_working"


# ----- stop -------------------------------------------------------------------


def test_stop_cancels_working_entry_and_target_first():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "partially_filled", filled="1"),
        target=leg("target", "accepted", qty="1"),
    )
    decision = decide(episode, quote(bid="94", ask="94.5"))
    assert kinds(decision) == [("Cancel", "entry"), ("Cancel", "target")]
    assert decision.reason == "stop_cancel"


def test_stop_sells_remaining_position_at_min_bid_stop():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2", net="1.998"),
        target=leg("target", "canceled", qty="1.998"),
    )
    (action,) = decide(episode, quote(bid="94", ask="94.5")).actions
    assert (action.leg, action.side, action.seq) == ("stop", "sell", 0)
    assert action.price == D("94")  # min(bid, stop)
    assert action.qty == D("1.998")


def test_stop_price_is_capped_at_stop_when_bid_equals_it():
    episode = core.Episode(plan(), entry=leg("entry", "filled", filled="2"))
    (action,) = decide(episode, quote(bid="95", ask="95.5")).actions
    assert action.price == D("95")


def test_stop_needs_fresh_quote():
    # A stale or missing bid never triggers a stop: the episode just carries on.
    episode = core.Episode(plan(), entry=leg("entry", "filled", filled="2"))
    stale = decide(episode, quote(bid="90", age=9))
    assert [a.leg for a in stale.actions] == ["target"]
    assert [a.leg for a in decide(episode, None).actions] == ["target"]

    # Once latched, the remainder is only sold on a fresh quote.
    latched = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        stops=(leg("stop", "canceled", side="sell", filled="0.5", qty="2"),),
    )
    for q in (quote(bid="90", age=9), None):
        decision = decide(latched, q)
        assert decision.actions == ()
        assert decision.reason == "stop_waiting_for_fresh_quote"


def test_stop_nets_partial_target_fill():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2", net="2"),
        target=leg("target", "filled", qty="2", filled="0.5"),
    )
    (action,) = decide(episode, quote(bid="90", ask="91")).actions
    assert action.qty == D("1.5")


def test_stop_latch_blocks_new_target_and_keeps_exiting():
    stopped = leg("stop", "canceled", side="sell", filled="0.5", qty="2")
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        stops=(stopped,),
    )
    # bid has recovered above the stop; the latch still finishes the exit
    (action,) = decide(episode, quote(bid="99", ask="99.5")).actions
    assert (action.leg, action.seq, action.price, action.qty) == (
        "stop",
        1,
        D("95"),
        D("1.5"),
    )
    assert action.reason == "stop_latched_remainder"


def test_latched_episode_waits_for_working_stop():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        stops=(leg("stop", "accepted", side="sell"),),
    )
    assert decide(episode, quote(bid="90", ask="91")).reason == "stop_working"


def test_stop_attempts_are_bounded():
    stops = tuple(leg("stop", "canceled", seq=i, side="sell") for i in range(3))
    episode = core.Episode(
        plan(), entry=leg("entry", "filled", filled="2"), stops=stops
    )
    decision = decide(episode, quote(bid="90", ask="91"))
    assert decision.actions == ()
    assert decision.reason == "stop_attempts_exhausted"


def test_flat_after_stop_fill():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2", net="2"),
        stops=(leg("stop", "filled", side="sell", filled="2"),),
    )
    assert decide(episode, quote(bid="90", ask="91")).reason == "flat"


def test_stop_with_no_fill_retires_planned_target():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "planned"),
    )
    decision = decide(episode, quote(bid="90", ask="91"))
    assert kinds(decision) == [("Retire", "target")]


# ----- expiry / supersede -----------------------------------------------------


def test_expiry_cancels_working_entry_only():
    expired = NOW + timedelta(hours=7)
    working = core.Episode(plan(), entry=leg("entry", "accepted"))
    decision = decide(working, quote(), now=expired)
    assert kinds(decision) == [("Cancel", "entry")]
    assert decision.actions[0].reason == "expired"

    # exits continue after expiry: a filled entry still gets its target
    filled = core.Episode(plan(), entry=leg("entry", "filled", filled="2"))
    (action,) = decide(filled, quote(age=0), now=expired).actions
    assert action.leg == "target"


def test_superseded_cancels_working_entry_but_exits_continue():
    working = core.Episode(plan(), entry=leg("entry", "accepted"))
    decision = decide(working, quote(), superseded=True)
    assert kinds(decision) == [("Cancel", "entry")]
    assert decision.actions[0].reason == "superseded"

    filled = core.Episode(plan(), entry=leg("entry", "filled", filled="2"))
    (action,) = decide(filled, quote(), superseded=True).actions
    assert action.leg == "target"

    resting = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "accepted"),
    )
    # the stop still works for a superseded version
    decision = decide(resting, quote(bid="94", ask="95"), superseded=True)
    assert kinds(decision) == [("Cancel", "target")]


# ----- unresolved / planned ---------------------------------------------------


@pytest.mark.parametrize("status", ["sending", "uncertain"])
def test_unresolved_leg_blocks_everything(status):
    for entry in (None, leg("entry", status)):
        episode = core.Episode(
            plan(),
            entry=entry,
            target=leg("target", status) if entry is None else None,
        )
        decision = decide(episode, quote(bid="1", ask="1"))
        assert decision.actions == ()
        assert decision.reason.startswith("leg_unresolved")

    stopped = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        stops=(leg("stop", status, side="sell"),),
    )
    assert decide(stopped, quote(bid="1", ask="1")).actions == ()


def test_planned_entry_resumes_with_journal_values():
    episode = core.Episode(
        plan(), entry=leg("entry", "planned", qty="1.5", price="99.99")
    )
    (action,) = decide(episode, quote()).actions
    assert (action.leg, action.price, action.qty) == ("entry", D("99.99"), D("1.5"))
    # but only while the entry would still be allowed
    assert decide(episode, quote(ask="105")).actions == ()
    assert decide(episode, quote(), superseded=True).actions == ()


def test_position_is_proven_net_less_sell_fills():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2", net="1.998"),
        target=leg("target", "canceled", filled="0.998", qty="1.998"),
    )
    assert episode.position == Decimal("1.000")
    assert core.Episode(plan()).position == 0


def test_a_journaled_stop_cancel_keeps_the_stop_latched_without_a_quote_or_stop_row():
    # the target was cancelled for the stop, then the fresh bid was lost; no stop row
    # exists yet. The stop is still latched: it waits for a fresh quote, and sells the
    # proven position even if that quote has recovered above the stop.
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "canceled", side="sell", stop_cancel=True),
    )
    assert decide(episode, None).reason == "stop_waiting_for_fresh_quote"
    (action,) = decide(episode, quote(bid="101", ask="101.5")).actions
    assert (action.leg, action.side, action.qty) == ("stop", "sell", D("2"))
    assert action.reason == "stop_latched_remainder"


def test_a_target_cancelled_without_a_stop_trigger_does_not_latch_the_stop():
    episode = core.Episode(
        plan(),
        entry=leg("entry", "filled", filled="2"),
        target=leg("target", "canceled", side="sell"),
    )
    assert decide(episode, quote(bid="101", ask="101.5")).actions == ()


def test_stop_cooldown_holds_new_plan_until_the_exact_end():
    end = NOW + timedelta(hours=24)
    episode = core.Episode(plan(version=5, expiry=end + timedelta(hours=1)))
    before = end - timedelta(minutes=1)
    q = replace(quote(), observed_at=before)
    blocked = decide(episode, q, now=before, stop_cooldown_until=end)
    assert blocked.reason == "stop_cooldown"
    assert blocked.stop_cooldown_until == end
    assert blocked.actions == ()
    allowed = decide(
        episode, replace(q, observed_at=end), now=end, stop_cooldown_until=end
    )
    assert kinds(allowed) == [("Place", "entry")]


def test_stop_cooldown_leaves_targets_and_stop_retries_active():
    end = NOW + timedelta(hours=24)
    entry = leg("entry", "filled", filled="2")
    position = core.Episode(plan(), entry=entry)
    assert kinds(decide(position, quote(), stop_cooldown_until=end)) == [
        ("Place", "target")
    ]
    partial_stop = core.Episode(
        plan(), entry=entry, stops=(leg("stop", "filled", filled="0.5"),)
    )
    [retry] = decide(partial_stop, quote(), stop_cooldown_until=end).actions
    assert isinstance(retry, core.Place)
    assert (retry.leg, retry.seq, retry.qty) == ("stop", 1, D("1.5"))
