import json
from datetime import datetime
from pathlib import Path

import pytest

from app.services.kis_live_p2_evidence import (
    KST,
    BrokerOrderIdentity,
    OrderClaim,
    read_confirmed_order,
    resolve_lost_ack,
    session_deadlines,
)


@pytest.fixture
def broker_row():
    fixture = Path(__file__).parents[3] / "fixtures" / "kis_live_p2_nxt.json"
    return json.loads(fixture.read_text())["daily_order_filled"]


@pytest.fixture
def claim():
    return OrderClaim(
        signal_id="synthetic-claim",
        symbol="005930",
        side="buy",
        price=70_000,
        sent_from=datetime(2026, 12, 1, 8, 1, 0, 200_000, tzinfo=KST),
        sent_through=datetime(2026, 12, 1, 8, 1, 10, tzinfo=KST),
    )


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        ("nxt_pre", ("08:00", "08:35", "08:45", "08:50")),
        ("nxt_after", ("15:40", "19:45", "19:55", "20:00")),
    ],
)
def test_deadlines(session, expected):
    deadlines = session_deadlines(session, datetime(2026, 12, 1, tzinfo=KST))
    assert (
        tuple(
            moment.strftime("%H:%M")
            for moment in (
                deadlines.opens,
                deadlines.new_order_cutoff,
                deadlines.cancel_cutoff,
                deadlines.closes,
            )
        )
        == expected
    )


def test_unique_exact_daily_match_recovers_identity(claim, broker_row):
    assert resolve_lost_ack(claim, [broker_row], complete=True) == BrokerOrderIdentity(
        order_no="0000000001", branch_no="99999"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pdno", "000660"),
        ("sll_buy_dvsn_cd", "01"),
        ("ord_qty", "2"),
        ("ord_unpr", "70100"),
        ("excg_id_dvsn_Cd", "SOR"),
        # hk 7436: rows at/after the send lower bound stay eligible — only a
        # row *before* the claim's send can be ruled out by time.
        ("ord_tmd", "080059"),
        ("ord_dt", "20261130"),
        ("orgn_odno", "0000000002"),
    ],
)
def test_mismatched_echo_stays_unresolved(claim, broker_row, field, value):
    assert resolve_lost_ack(claim, [broker_row | {field: value}], complete=True) is None


def test_incomplete_or_ambiguous_results_stay_unresolved(claim, broker_row):
    assert resolve_lost_ack(claim, [broker_row], complete=False) is None
    another_order = broker_row | {"odno": "0000000003"}
    assert resolve_lost_ack(claim, [broker_row, another_order], complete=True) is None


def test_repeated_readback_row_is_one_broker_identity(claim, broker_row):
    assert resolve_lost_ack(claim, [broker_row, broker_row], complete=True) == (
        BrokerOrderIdentity(order_no="0000000001", branch_no="99999")
    )


def test_matching_row_with_malformed_order_time_prevents_recovery(claim, broker_row):
    malformed = broker_row | {"ord_tmd": "80100", "odno": "0000000003"}
    assert resolve_lost_ack(claim, [broker_row, malformed], complete=True) is None


def test_fill_requires_positive_quantity_price_and_nxt_echo(claim, broker_row):
    identity = BrokerOrderIdentity("0000000001", "99999")
    result = read_confirmed_order(claim, identity, [broker_row])
    assert result is not None
    assert (result.status, result.fill_price) == ("filled", 70_000)
    for field, value in (
        ("tot_ccld_qty", "0"),
        ("avg_prvs", "0"),
        ("tot_ccld_amt", "1"),
        ("excg_id_dvsn_Cd", "SOR"),
    ):
        assert (
            read_confirmed_order(claim, identity, [broker_row | {field: value}]) is None
        )


def test_linked_nxt_cancel_confirmation_closes_only_a_nonfilled_original(
    claim, broker_row
):
    identity = BrokerOrderIdentity("0000000001", "99999")
    original = broker_row | {"tot_ccld_qty": "0", "rmn_qty": "1", "cncl_yn": "N"}
    child = original | {
        "odno": "0000000002",
        "orgn_odno": "0000000001",
        "sll_buy_dvsn_cd_name": "매수취소",
        "rmn_qty": "0",
    }
    result = read_confirmed_order(claim, identity, [original, child])
    assert result is not None and result.status == "cancelled"
    assert read_confirmed_order(claim, identity, [broker_row, child]) is None
