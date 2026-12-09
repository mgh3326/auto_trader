"""read_retro_decisions: one row per recorded decision, under the contract."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.services.retro_v1 import RetroReadError, read_retro_decisions
from app.services.retro_v1.envelope import make_ref
from app.services.retro_v1.retro_decisions import read_latest_decision
from tests.services.retro_v1.support import (
    FakeSession,
    WithParams,
    bar_row,
    ledger,
    live_order,
    ns,
    operational_error,
    proposal,
    rung,
    validate,
)

pytestmark = pytest.mark.unit
DECIDED = datetime(2026, 1, 5, 0, 30, tzinfo=UTC)  # 09:30 KST
FILL_AT = datetime(2026, 1, 5, 2, 0, tzinfo=UTC)  # 11:00 KST
DECISION_A = UUID(int=1)
DECISION_B = UUID(int=2)
PROPOSAL_A = UUID(int=10)
SEND_KEY = "send-1"


def decision(id_: int, did: UUID = DECISION_A, **kw):
    values = {
        "id": id_,
        "decision_id": did,
        "decision_kind": "proposal",
        "decided_at": DECIDED,
        "decided_by": "order_proposals",
        "market": "equity_kr",
        "account_mode": "kis_live",
        "symbol": "005930",
        "side": "buy",
        "strategy": "swing-etf",
        "sleeve_id": None,
        "candidate_call_id": None,
        "candidate_symbol": None,
        "candidate_link_basis": None,
        "currency": "KRW",
        "stop_price": Decimal("69000"),
        "stop_basis": "absolute",
        "stop_source": "policy",
        "target_price": None,
        "horizon_sessions": 20,
        "forecast_ids": None,
        "report_item_uuid": None,
        "policy_version": None,
        "policy_content_hash": None,
    }
    values.update(kw)
    return ns(**values)


def decision_rung(did: UUID = DECISION_A, index: int = 0, **kw):
    values = {
        "decision_id": did,
        "rung_index": index,
        "side": "buy",
        "planned_quantity": Decimal("3"),
        "planned_notional": Decimal("210000"),
        "limit_price": Decimal("70000"),
    }
    values.update(kw)
    return ns(**values)


def ref_price(did: UUID = DECISION_A, **kw):
    values = {
        "id": 1,
        "decision_id": did,
        "rung_index": 0,
        "kind": "limit",
        "price": Decimal("70000"),
        "asof": DECIDED,
    }
    values.update(kw)
    return ns(**values)


def attempt(n: int, did: UUID, proposal_id: UUID | None, rung_index=None):
    return ns(
        attempt_id=UUID(int=n),
        decision_id=did,
        account_scope="kis_live",
        send_key=SEND_KEY,
        proposal_id=proposal_id,
        rung_index=rung_index if proposal_id is not None else None,
    )


def session(decisions, **extra):
    routes = {
        # the longer fragment first: decision_evidence is a prefix of the
        # rungs table name, so ordering decides which route matches.
        "FROM review.decision_evidence_rungs": [],
        "FROM review.decision_reference_prices": [],
        "FROM review.decision_evidence": decisions,
        "FROM review.order_proposals ": [],
        "FROM review.order_proposal_rungs": [],
        "FROM review.decision_order_links": [],
        "FROM review.decision_order_link_outcomes": [],
        "FROM review.kis_live_order_ledger": [],
        "FROM review.live_order_ledger": [],
        "FROM review.toss_live_order_ledger": [],
        "FROM review.strategy_sleeve_versions": [],
        "FROM review.lot_exit_plans": [],
        "FROM review.screener_pick_log": [],
        "FROM review.trade_retrospectives": [],
        "FROM review.execution_ledger": [],
        "FROM public.kr_candles_1d": [],
        "FROM public.us_candles_1d": [],
        "FROM public.crypto_candles_1d": [],
    }
    routes.update(extra)
    return FakeSession(routes)


def linked_session(decisions=None, **extra):
    """One recorded decision → proposal → sent order → filled order."""
    base = {
        "FROM review.decision_evidence_rungs": [decision_rung()],
        "FROM review.decision_reference_prices": [ref_price()],
        "FROM review.order_proposals ": [
            proposal(
                10,
                "005930",
                datetime(2026, 1, 5, 1, 0, tzinfo=UTC),
                proposal_id=PROPOSAL_A,
                decision_id=DECISION_A,
            )
        ],
        "FROM review.order_proposal_rungs": [rung(100, 10)],
        "FROM review.decision_order_links": [attempt(1, DECISION_A, PROPOSAL_A, 0)],
        "FROM review.decision_order_link_outcomes": [
            ns(attempt_id=UUID(int=1), outcome="sent")
        ],
        "FROM review.kis_live_order_ledger": [
            live_order(100, FILL_AT, idempotency_key=SEND_KEY, status="filled")
        ],
        "FROM review.execution_ledger": [ledger(1000, FILL_AT)],
        "FROM public.kr_candles_1d": [
            bar_row("005930", datetime(2026, 1, 5, tzinfo=UTC), "71000"),
            *[
                bar_row(
                    "005930",
                    datetime(2026, 1, 6, tzinfo=UTC) + timedelta(days=i),
                    str(72000 + i * 100),
                )
                for i in range(25)
            ],
        ],
    }
    base.update(extra)
    return session(decisions or [decision(1)], **base)


@pytest.mark.asyncio
async def test_linked_decision_row_is_exact_and_opaque() -> None:
    response = await read_retro_decisions(
        linked_session(), from_="2026-01-01", to="2026-01-31"
    )
    validate(response, "RetroDecisionsResponse")
    assert response["total"] == 1 and response["truncated"] is False
    row = response["data"][0]
    assert row["decision_ref"] == make_ref("decision", DECISION_A)
    assert row["proposal_ref"] == make_ref("proposal", 10)
    assert row["decision_kind"] == "proposal" and row["market"] == "kr"
    # risk = (reference - stop) * planned quantity = (70000-69000)*3, exact text
    assert row["planned_risk_amount"] == "3000"
    assert row["risk_basis"] == "recorded" and row["risk_reason"] is None
    assert row["reference_price"] == "70000"
    assert row["reference_kind"] == "limit"
    assert row["order_count"] == 1 and row["order_states"] == ["filled"]
    assert row["entry_avg_price"] == "70000" and row["filled_quantity"] == "3"
    assert row["fill_time_basis"] == "broker_order_time"
    assert row["candidate_reason"] == "no_candidate_ref"
    blob = json.dumps(response)
    assert "0000123456" not in blob and SEND_KEY not in blob


@pytest.mark.asyncio
async def test_mfe_mae_come_from_closed_sessions_only() -> None:
    response = await read_retro_decisions(
        linked_session(), from_="2026-01-01", to="2026-01-31"
    )
    row = response["data"][0]
    # risk per unit = 3000/3 = 1000; first closed session's bar is 72000
    one = row["mfe"]["1"]
    assert one["status"] == "complete"
    assert one["amount"] == "2000" and one["r"] == "2"
    assert row["mae"]["1"]["amount"] == "0"  # never below entry → clamped
    assert row["excursion_basis"] == "inference"


def _kr_bars(skip_days: tuple[int, ...] = ()) -> list[dict]:
    """Entry-session bar plus one bar per calendar day from Jan 6, minus skips."""
    rows = [bar_row("005930", datetime(2026, 1, 5, tzinfo=UTC), "71000")]
    for i in range(25):
        day = datetime(2026, 1, 6, tzinfo=UTC) + timedelta(days=i)
        if day.day in skip_days:
            continue
        rows.append(bar_row("005930", day, str(72000 + i * 100)))
    return rows


@pytest.mark.asyncio
async def test_horizon_counts_exchange_sessions_not_stored_bars() -> None:
    # Jan 9 (a KRX session, Fri) has no bar. The fifth KRX session after the
    # Jan 5 entry is Jan 12. Counting stored bars would shift that horizon onto
    # Jan 10/11/12 and report a value, so the horizon must be unknown instead.
    response = await read_retro_decisions(
        linked_session(**{"FROM public.kr_candles_1d": _kr_bars(skip_days=(9,))}),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["mfe"]["1"]["status"] == "complete"
    assert row["mfe"]["5"] == {
        "amount": None,
        "pct": None,
        "r": None,
        "status": "unknown",
        "reason": "missing_data",
    }
    assert row["mae"]["5"]["status"] == "unknown"
    assert row["mae"]["5"]["reason"] == "missing_data"


@pytest.mark.asyncio
async def test_crypto_horizon_uses_utc_days_for_a_kst_morning_fill() -> None:
    # Fill 2026-01-05 16:00 UTC is 2026-01-06 01:00 KST. Crypto sessions are UTC
    # days, so the entry session is Jan 5 and the first horizon session is Jan 6
    # (high 73000 → MFE 3000). Keying the entry by KST day would start at Jan 7
    # (high 72000 → MFE 2000).
    fill_at = datetime(2026, 1, 5, 16, 0, tzinfo=UTC)
    src = session(
        [decision(1, market="crypto", account_mode="upbit_live", symbol="KRW-BTC")],
        **{
            "FROM review.decision_evidence_rungs": [decision_rung()],
            "FROM review.decision_reference_prices": [ref_price()],
            "FROM review.order_proposals ": [
                proposal(
                    10,
                    "KRW-BTC",
                    datetime(2026, 1, 5, 15, 0, tzinfo=UTC),
                    proposal_id=PROPOSAL_A,
                    decision_id=DECISION_A,
                    market="crypto",
                    account_mode="upbit_live",
                )
            ],
            "FROM review.order_proposal_rungs": [rung(100, 10)],
            "FROM review.decision_order_links": [
                ns(
                    attempt_id=UUID(int=1),
                    decision_id=DECISION_A,
                    account_scope="upbit_live",
                    send_key=SEND_KEY,
                    proposal_id=PROPOSAL_A,
                    rung_index=0,
                )
            ],
            "FROM review.decision_order_link_outcomes": [
                ns(attempt_id=UUID(int=1), outcome="sent")
            ],
            "FROM review.live_order_ledger": [
                live_order(
                    100,
                    fill_at,
                    idempotency_key=SEND_KEY,
                    status="filled",
                    broker="upbit",
                    symbol="KRW-BTC",
                    currency="KRW",
                )
            ],
            "FROM review.execution_ledger": [
                ledger(
                    1000,
                    fill_at,
                    broker="upbit",
                    venue="upbit",
                    instrument_type="crypto",
                    symbol="KRW-BTC",
                    raw_symbol="KRW-BTC",
                    currency="KRW",
                    broker_order_id="0000123456",
                )
            ],
            "FROM public.crypto_candles_1d": [
                bar_row(
                    "KRW-BTC", datetime(2026, 1, 5, tzinfo=UTC), "70000", venue="UPBIT"
                ),
                bar_row(
                    "KRW-BTC", datetime(2026, 1, 6, tzinfo=UTC), "73000", venue="UPBIT"
                ),
                bar_row(
                    "KRW-BTC", datetime(2026, 1, 7, tzinfo=UTC), "72000", venue="UPBIT"
                ),
            ],
        },
    )
    response = await read_retro_decisions(src, from_="2026-01-01", to="2026-01-31")
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["entry_avg_price"] == "70000"
    assert row["mfe"]["1"]["status"] == "complete"
    assert row["mfe"]["1"]["amount"] == "3000"


@pytest.mark.asyncio
async def test_declined_decision_has_no_risk_and_no_orders() -> None:
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        side=None,
        stop_price=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    response = await read_retro_decisions(
        linked_session(
            decisions=[decision(1), declined],
            **{"FROM review.decision_evidence_rungs": [decision_rung()]},
        ),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = response["data"][1]
    assert row["decision_kind"] == "declined"
    assert row["planned_risk_amount"] is None
    assert row["risk_reason"] == "not_applicable"
    assert row["order_count"] == 0 and row["order_states"] == []
    assert row["retrospective_reason"] == "no_decision_link"


@pytest.mark.asyncio
async def test_shared_send_key_between_two_decisions_resolves_neither() -> None:
    other = decision(2, DECISION_B, decided_at=DECIDED + timedelta(hours=1))
    src = linked_session(
        decisions=[decision(1), other],
        **{
            "FROM review.decision_evidence_rungs": [
                decision_rung(),
                decision_rung(DECISION_B),
            ],
            "FROM review.decision_order_links": [
                attempt(1, DECISION_A, PROPOSAL_A, 0),
                attempt(2, DECISION_B, PROPOSAL_A, 0),
            ],
            "FROM review.decision_order_link_outcomes": [
                ns(attempt_id=UUID(int=1), outcome="sent")
            ],
        },
    )
    response = await read_retro_decisions(src, from_="2026-01-01", to="2026-01-31")
    validate(response, "RetroDecisionsResponse")
    for row in response["data"]:
        # the key is ambiguous: no positive order attribution for either side
        assert row["order_count"] == 0 and row["order_states"] == []
        assert row["filled_quantity"] is None
        assert row["fill_reason"] == "no_linked_order"


@pytest.mark.asyncio
async def test_failed_link_read_is_unavailable_not_silent() -> None:
    src = linked_session(**{"FROM review.decision_order_links": operational_error()})
    response = await read_retro_decisions(src, from_="2026-01-01", to="2026-01-31")
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["order_count"] is None
    assert row["order_count_reason"] == "attempts_unavailable"
    assert row["order_states"] is None
    assert row["filled_quantity"] is None
    assert any(
        item["field"] == "source.decision_links" for item in response["unknowns"]
    )
    assert {"field": "data.0.order_count", "reason": "count_unavailable"} in response[
        "unknowns"
    ]


@pytest.mark.asyncio
async def test_inferred_retrospective_link_via_one_correlation() -> None:
    order = live_order(
        100, FILL_AT, idempotency_key=SEND_KEY, status="filled", correlation_id="c-1"
    )
    review = ns(
        id=77,
        decision_id=None,
        correlation_id="c-1",
        account_mode="kis_live",
        created_at=FILL_AT + timedelta(days=9),
    )
    response = await read_retro_decisions(
        linked_session(
            **{
                "FROM review.kis_live_order_ledger": [order],
                "FROM review.trade_retrospectives": [review],
            }
        ),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["retrospective_ref"] == make_ref("review", 77)
    assert row["retrospective_link_basis"] == "inference"


@pytest.mark.asyncio
async def test_date_symbol_and_pagination() -> None:
    rows = [decision(1), decision(2, DECISION_B)]
    src = linked_session(decisions=rows)
    src.routes["FROM review.decision_evidence"] = WithParams(
        lambda sql, params: [] if "999999" in params.values() else list(rows)
    )
    first = await read_retro_decisions(
        src, from_="2026-01-01", to="2026-01-31", limit=1
    )
    validate(first, "RetroDecisionsResponse")
    assert first["total"] == 2 and first["truncated"] is True
    second = await read_retro_decisions(
        src,
        from_="2026-01-01",
        to="2026-01-31",
        limit=1,
        cursor=first["next_cursor"],
    )
    assert [r["decision_ref"] for r in second["data"]] != [
        r["decision_ref"] for r in first["data"]
    ]
    filtered = await read_retro_decisions(
        src, from_="2026-01-01", to="2026-01-31", symbol="999999"
    )
    assert filtered["data"] == [] and filtered["total"] == 0
    sql = "\n".join(src.statements)
    assert "decision_evidence.symbol" in sql


@pytest.mark.asyncio
async def test_queries_are_select_only_and_snapshot_is_read_only() -> None:
    src = linked_session()
    await read_retro_decisions(src, from_="2026-01-01", to="2026-01-31")
    assert any("REPEATABLE READ" in s and "READ ONLY" in s for s in src.statements)
    writes = [
        s
        for s in src.statements
        if s.lstrip().split(" ", 1)[0] not in {"SELECT", "SET", "SAVEPOINT", "RELEASE"}
    ]
    assert writes == []


@pytest.mark.asyncio
async def test_us_symbol_filter_is_normalized_to_db_form() -> None:
    rows = [decision(1, market="equity_us", symbol="BRK.B")]
    seen: list[dict] = []
    src = session(rows)
    src.routes["FROM review.decision_evidence"] = WithParams(
        lambda sql, params: (seen.append(dict(params)), list(rows))[1]
    )
    result = await read_retro_decisions(
        src, from_="2026-01-01", to="2026-01-31", market="us", symbol="BRK-B"
    )
    validate(result, "RetroDecisionsResponse")
    assert result["total"] == 1
    assert "BRK.B" in seen[0].values() and "BRK-B" not in seen[0].values()


@pytest.mark.asyncio
async def test_failed_order_ledger_read_withholds_the_count() -> None:
    src = linked_session(**{"FROM review.kis_live_order_ledger": operational_error()})
    response = await read_retro_decisions(src, from_="2026-01-01", to="2026-01-31")
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["order_count"] is None
    assert row["order_states"] is None
    assert row["filled_quantity"] is None
    assert row["fill_reason"] == "attempts_unavailable"


@pytest.mark.asyncio
async def test_failed_rungs_read_withholds_plan_fields() -> None:
    src = linked_session(**{"FROM review.decision_evidence_rungs": operational_error()})
    response = await read_retro_decisions(src, from_="2026-01-01", to="2026-01-31")
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["planned_quantity"] is None
    assert row["planned_reason"] == "attempts_unavailable"
    assert row["planned_risk_amount"] is None
    assert row["risk_reason"] == "attempts_unavailable"


@pytest.mark.asyncio
async def test_invalid_market_rejected() -> None:
    with pytest.raises(RetroReadError):
        await read_retro_decisions(
            FakeSession(), from_="2026-01-01", to="2026-01-31", market="moon"
        )


@pytest.mark.asyncio
async def test_declined_would_be_entry_fills_plan_fields_but_is_no_order() -> None:
    # hk 5719: a declined decision now stores the would-be BUY rung and its
    # limit price. The plan fields may fill in; the decision is still no order.
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        account_mode="kis_live",
        side="buy",
        stop_price=None,
        stop_source=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    rung_b = decision_rung(
        DECISION_B,
        planned_quantity=Decimal("3"),
        planned_notional=None,
        limit_price=Decimal("70000"),
    )
    response = await read_retro_decisions(
        linked_session(
            decisions=[decision(1), declined],
            **{
                "FROM review.decision_evidence_rungs": [decision_rung(), rung_b],
                "FROM review.decision_reference_prices": [
                    ref_price(),
                    ref_price(DECISION_B),
                ],
            },
        ),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = response["data"][1]
    assert row["decision_kind"] == "declined"
    assert row["order_count"] == 0 and row["order_states"] == []
    assert row["retrospective_reason"] == "no_decision_link"
    assert row["planned_quantity"] == "3"
    assert row["reference_price"] == "70000"
    assert row["reference_kind"] == "limit"
    assert row["planned_risk_amount"] is None


# --------------------------------------------------------------------------- #
# hk 6040 — sell decisions report their own sell fills; declined side honesty
# --------------------------------------------------------------------------- #
NEW_OPTIONAL_KEYS = {
    "side_reason",
    "sell_filled_quantity",
    "sell_avg_price",
    "sell_fill_reason",
}


def _sell_session(**extra):
    """The 041510 shape: a sell proposal whose order has two sell fills."""
    base = {
        "FROM review.decision_evidence_rungs": [decision_rung(side="sell")],
        "FROM review.order_proposal_rungs": [rung(100, 10, side="sell")],
        "FROM review.kis_live_order_ledger": [
            live_order(
                100, FILL_AT, idempotency_key=SEND_KEY, status="filled", side="sell"
            )
        ],
        "FROM review.execution_ledger": [
            ledger(
                1000,
                FILL_AT,
                side="sell",
                fill_seq=0,
                filled_qty=Decimal("1"),
                filled_price=Decimal("70000"),
                filled_notional=Decimal("70000"),
            ),
            ledger(
                1001,
                FILL_AT + timedelta(minutes=1),
                side="sell",
                fill_seq=1,
                filled_qty=Decimal("3"),
                filled_price=Decimal("72000"),
                filled_notional=Decimal("216000"),
            ),
        ],
    }
    base.update(extra)
    return linked_session(decisions=[decision(1, side="sell")], **base)


@pytest.mark.asyncio
async def test_sell_decision_reports_its_own_sell_fills_not_a_buy_zero() -> None:
    # Fails on 3b37df6ff: the reader keeps buy fills only, so this row came back
    # with filled_quantity "0" and fill_reason "no_fills" despite two sell fills.
    response = await read_retro_decisions(
        _sell_session(), from_="2026-01-01", to="2026-01-31"
    )
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["side"] == "sell"
    assert row["sell_filled_quantity"] == "4"
    assert row["sell_avg_price"] == "71500"
    assert row["sell_fill_reason"] is None
    assert row["filled_quantity"] is None and row["entry_avg_price"] is None
    assert row["fill_reason"] == "sell_decision"
    assert row["order_count"] == 1 and row["order_states"] == ["filled"]
    assert "side_reason" not in row


@pytest.mark.asyncio
async def test_sell_decision_without_fills_reports_no_fills_not_a_buy_field() -> None:
    response = await read_retro_decisions(
        _sell_session(**{"FROM review.execution_ledger": []}),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = response["data"][0]
    assert row["sell_filled_quantity"] == "0"
    assert row["sell_avg_price"] is None and row["sell_fill_reason"] == "no_fills"
    assert row["filled_quantity"] is None and row["fill_reason"] == "sell_decision"


@pytest.mark.asyncio
async def test_sell_decision_never_counts_a_buy_fill_of_the_same_order() -> None:
    mixed = [
        ledger(1000, FILL_AT, side="sell", filled_qty=Decimal("3")),
        ledger(1002, FILL_AT, side="buy", fill_seq=5, filled_qty=Decimal("9")),
    ]
    response = await read_retro_decisions(
        _sell_session(**{"FROM review.execution_ledger": mixed}),
        from_="2026-01-01",
        to="2026-01-31",
    )
    row = response["data"][0]
    assert row["sell_filled_quantity"] == "3" and row["filled_quantity"] is None


@pytest.mark.asyncio
async def test_buy_decision_row_has_none_of_the_new_optional_keys() -> None:
    response = await read_retro_decisions(
        linked_session(), from_="2026-01-01", to="2026-01-31"
    )
    row = response["data"][0]
    assert NEW_OPTIONAL_KEYS.isdisjoint(row)
    assert row["side"] == "buy" and row["filled_quantity"] == "3"
    assert row["fill_reason"] is None


def _declined_row(response):
    return response["data"][1]


@pytest.mark.asyncio
async def test_placeholder_declined_buy_is_reported_without_a_side() -> None:
    # The historical writer stored side=buy and a rung 0 with no prices.
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        side="buy",
        stop_price=None,
        stop_source=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    placeholder = decision_rung(
        DECISION_B,
        planned_quantity=None,
        planned_notional=None,
        limit_price=None,
    )
    response = await read_retro_decisions(
        linked_session(
            decisions=[decision(1), declined],
            **{"FROM review.decision_evidence_rungs": [decision_rung(), placeholder]},
        ),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = _declined_row(response)
    assert row["side"] is None and row["side_reason"] == "side_not_recorded"
    assert row["planned_risk_amount"] is None and row["risk_reason"] == "not_applicable"
    assert "sell_filled_quantity" not in row


@pytest.mark.asyncio
async def test_new_declined_without_side_or_rung_is_side_not_recorded() -> None:
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        side=None,
        stop_price=None,
        stop_source=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    response = await read_retro_decisions(
        linked_session(decisions=[decision(1), declined]),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = _declined_row(response)
    assert row["side"] is None and row["side_reason"] == "side_not_recorded"


@pytest.mark.asyncio
async def test_declined_with_would_be_entry_stays_a_buy() -> None:
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        side="buy",
        stop_price=None,
        stop_source=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    response = await read_retro_decisions(
        linked_session(
            decisions=[decision(1), declined],
            **{
                "FROM review.decision_evidence_rungs": [
                    decision_rung(),
                    decision_rung(DECISION_B, limit_price=Decimal("70000")),
                ]
            },
        ),
        from_="2026-01-01",
        to="2026-01-31",
    )
    row = _declined_row(response)
    assert row["side"] == "buy" and "side_reason" not in row


@pytest.mark.asyncio
async def test_declined_buy_is_not_called_a_placeholder_when_rungs_unreadable() -> None:
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        side="buy",
        stop_price=None,
        stop_source=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    response = await read_retro_decisions(
        linked_session(
            decisions=[decision(1), declined],
            **{
                "FROM review.decision_evidence_rungs": operational_error(),
            },
        ),
        from_="2026-01-01",
        to="2026-01-31",
    )
    assert _declined_row(response)["side"] == "buy"


@pytest.mark.asyncio
async def test_declined_sell_stays_a_sell_without_fill_keys_leaking_buy() -> None:
    declined = decision(
        9,
        DECISION_B,
        decision_kind="declined",
        side="sell",
        stop_price=None,
        stop_source=None,
        decided_at=DECIDED + timedelta(hours=1),
    )
    response = await read_retro_decisions(
        linked_session(decisions=[decision(1), declined]),
        from_="2026-01-01",
        to="2026-01-31",
    )
    validate(response, "RetroDecisionsResponse")
    row = _declined_row(response)
    assert row["side"] == "sell" and "side_reason" not in row
    assert row["filled_quantity"] is None and row["fill_reason"] == "sell_decision"
    # No order resolves to this decision: null with a reason, never a buy 0.
    assert row["sell_filled_quantity"] is None
    assert row["sell_fill_reason"] == "no_linked_order"


@pytest.mark.asyncio
async def test_latest_decision_reads_only_stored_summary() -> None:
    db = linked_session()
    response = await read_latest_decision(
        db, market="kr", symbol="005930", to="2026-01-31", **{"from": "2026-01-01"}
    )
    validate(response, "LatestDecisionResponse")
    assert response["total"] == 1
    assert response["data"][0]["reference_price"] == "70000"
    assert response["data"][0]["stop_price"] == "69000"
    selects = [s for s in db.statements if "FROM review." in s]
    assert len(selects) == 3
    assert "ORDER BY review.decision_evidence.decided_at DESC" in selects[0]
    assert {sql.split("FROM ")[1].split()[0] for sql in selects} == {
        "review.decision_evidence",
        "review.decision_evidence_rungs",
        "review.decision_reference_prices",
    }


@pytest.mark.asyncio
async def test_latest_decision_rejects_unrepresentable_window() -> None:
    db = session([])
    with pytest.raises(RetroReadError) as exc:
        await read_latest_decision(
            db, market="kr", symbol="005930", to="9999-12-31", **{"from": "9999-12-31"}
        )
    assert exc.value.code == "validation_error"
    assert not db.statements
