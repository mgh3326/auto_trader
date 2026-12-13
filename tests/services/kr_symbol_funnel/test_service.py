"""``service.trace`` over canned stored rows: same rows for CLI and MCP (hk 8013)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.kr_symbol_funnel import reader, service
from app.services.kr_symbol_funnel.vocabulary import STAGES, VERDICT

pytestmark = pytest.mark.unit

DAY = date(2026, 12, 2)
DAY_START = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)  # 12-02 00:00 KST
OPEN_PRE = DAY_START + timedelta(hours=8)  # 08:00 KST
NOW = DAY_START + timedelta(hours=30)

A, B, C, D = "005930", "000660", "009150", "034020"


def _minute(symbol, receipt_lag_seconds=120):
    return {
        "symbol": symbol,
        "venue": "NTX",
        "segment": "NXT_PRE",
        "n": 40,
        "first_bar": OPEN_PRE,
        "first_receipt": OPEN_PRE + timedelta(seconds=60 + receipt_lag_seconds),
    }


def _run_row(symbol, **kw):
    import json as _json

    body = {
        "symbol": symbol,
        "rank": None,
        "data_readiness": 0.9,
        "pending_news": 0,
        "score_unavailable_reason": None,
        "exclusion_reason": None,
        "factors": {"momentum": {"usage": "used"}},
        **kw,
    }
    return {"run_id": "run-1", "symbol": symbol, "body": _json.dumps(body)}


def canned(name: str, **params: Any) -> list[dict[str, Any]]:
    run_time = DAY_START - timedelta(minutes=8)  # 07:52 KST
    data: dict[str, list[dict[str, Any]]] = {
        "universe": [
            {"symbol": A, "nxt_eligible": True},
            {"symbol": B, "nxt_eligible": True},
            {"symbol": C, "nxt_eligible": True},
            {"symbol": D, "nxt_eligible": None},
        ],
        "minutes": [_minute(A), _minute(C)],
        "collector": [{"venue": "NTX", "segment": "NXT_PRE", "symbols": 43}],
        "pick_log": [{"symbol": A}],
        "first_capture": [],
        "holdings": [],
        "runs": [
            {
                "run_id": "run-1",
                "cutoff_at": run_time,
                "stored_at": run_time,
                "policy": "v5",
            }
        ],
        "run_rows": [
            _run_row(A, rank=2),
            _run_row(
                C,
                score_unavailable_reason="below_minimum_readiness",
                data_readiness=0.4,
                pending_news=2,
            ),
        ],
        "plans": [
            {
                "id": 11,
                "symbol": A,
                "market": "kr_nxt",
                "state": "active",
                "reason_code": None,
                "buy_limit_price": "98000",
                "valid_until": DAY_START + timedelta(days=4),
                "cutoff_at": run_time,
                "observed_at": run_time + timedelta(minutes=2),
                "mock_only": True,
                "rank": 2,
            }
        ],
        "plan_batches": [
            {"market": "kr_nxt", "observed_at": run_time + timedelta(minutes=2)}
        ],
        "orders": [
            {
                "source": "kiwoom_mock_order_ledger",
                "ref": "9",
                "symbol": A,
                "side": "buy",
                "state": "filled",
                "filled_qty": 1,
                "quantity": 1,
                "at": OPEN_PRE + timedelta(minutes=12),
            },
            {
                "source": "kiwoom_mock_order_ledger",
                "ref": "10",
                "symbol": A,
                "side": "sell",
                "state": "filled",
                "filled_qty": 1,
                "quantity": 1,
                "at": OPEN_PRE + timedelta(minutes=20),
            },
        ],
    }
    return data[name]


@pytest.fixture
def stored(monkeypatch):
    calls: list[str] = []

    async def fake_run(db, name, **params):
        assert name in reader.QUERIES
        calls.append(name)
        return canned(name, **params)

    @asynccontextmanager
    async def fake_snapshot(db):
        yield

    async def fake_evaluate(db, market, plan_ids, now):
        assert market == "kr_nxt" and list(plan_ids) == [11]
        return (
            [
                SimpleNamespace(
                    plan_id=11,
                    outcome="stopped",
                    reason=None,
                    touched_at=OPEN_PRE + timedelta(minutes=10),
                )
            ],
            {1},
        )

    monkeypatch.setattr(reader, "run", fake_run)
    monkeypatch.setattr("app.services.retro_v1.envelope.read_snapshot", fake_snapshot)
    monkeypatch.setattr(
        "app.services.level_plans.outcomes.evaluate_plan_ids", fake_evaluate
    )
    return calls


async def _trace(**kw):
    return await service.trace(
        None, [A, B, C, D], DAY, sessions=["nxt_pre"], now=NOW, **kw
    )


def _by(rows, symbol, stage):
    return next(r for r in rows if r["symbol"] == symbol and r["stage"] == stage)


@pytest.mark.asyncio
async def test_rows_have_one_closed_shape_and_are_json_safe(stored) -> None:
    rows = await _trace()
    assert len(rows) == 4 * (len(STAGES) + 1)
    assert all(tuple(r) == service.ROW_KEYS for r in rows)
    json.dumps(rows)  # wire-safe
    assert {r["session"] for r in rows} == {"nxt_pre"}
    for r in rows:
        assert (r["reason"] is None) == (r["state"] in ("passed", "not_reached"))
        assert (r["missing_source"] is not None) == (r["state"] == "unknown")


@pytest.mark.asyncio
async def test_a_filled_symbol_passes_every_stage(stored) -> None:
    rows = await _trace()
    verdict = _by(rows, A, VERDICT)
    assert verdict["state"] == "passed"
    assert [_by(rows, A, s)["state"] for s in STAGES] == ["passed"] * len(STAGES)
    assert _by(rows, A, "trigger_order")["detail"]["orders"][0]["state"] == "filled"
    # a sell is not a buy: only the buy order is evidence
    assert len(_by(rows, A, "trigger_order")["detail"]["orders"]) == 1


@pytest.mark.asyncio
async def test_funnel_describes_the_existing_path_after_a_target_first(
    stored, monkeypatch
):
    baseline = await _trace()

    async def target_first(*args):
        return [
            SimpleNamespace(
                plan_id=11,
                outcome="target_before_touch",
                reason=None,
                touched_at=None,
                if_not_cancelled=SimpleNamespace(
                    outcome="stopped",
                    reason=None,
                    touched_at=OPEN_PRE + timedelta(minutes=10),
                ),
            )
        ], {1}

    monkeypatch.setattr(
        "app.services.level_plans.outcomes.evaluate_plan_ids", target_first
    )
    assert await _trace() == baseline


@pytest.mark.asyncio
async def test_not_targeted_at_collection_when_no_origin_lists_it(stored) -> None:
    rows = await _trace()
    verdict = _by(rows, B, VERDICT)
    assert (verdict["state"], verdict["reason"]) == ("blocked", "not_targeted")
    assert verdict["detail"]["blocking_stage"] == "collection_target"


@pytest.mark.asyncio
async def test_pending_news_is_delayed_at_candidate_scoring(stored) -> None:
    rows = await _trace()
    verdict = _by(rows, C, VERDICT)
    assert (verdict["reason"], verdict["detail"]["blocking_stage"]) == (
        "delayed",
        "candidate_scoring",
    )
    assert _by(rows, C, "level_plan")["reason"] == "not_targeted"
    assert _by(rows, C, "trigger_order")["state"] == "not_reached"


@pytest.mark.asyncio
async def test_unset_nxt_eligibility_is_unknown_with_its_source(stored) -> None:
    rows = await _trace()
    verdict = _by(rows, D, VERDICT)
    assert verdict["state"] == "unknown"
    assert "nxt_eligible" in verdict["missing_source"]


@pytest.mark.asyncio
async def test_fixed_list_counts_as_an_origin(stored) -> None:
    rows = await _trace(fixed_list=(B,))
    assert _by(rows, B, "collection_target")["state"] == "unknown"


@pytest.mark.asyncio
async def test_first_quotes_only_annotate_first_minute(stored) -> None:
    quote = OPEN_PRE + timedelta(seconds=20)
    rows = await _trace(first_quotes={(A, "nxt_pre"): (quote, "book_tape")})
    detail = _by(rows, A, "first_minute")["detail"]
    assert detail["first_quote_source"] == "book_tape"
    assert detail["first_quote_at"] == quote.isoformat()


@pytest.mark.asyncio
async def test_every_query_is_a_known_select(stored) -> None:
    await _trace()
    assert set(stored) <= set(reader.QUERIES)
    reader.assert_read_only(reader.QUERIES)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "at least one"),
        (["abc"], "not KR symbols"),
        ([f"00{i:04d}" for i in range(31)], "at most 30"),
    ],
)
def test_bad_symbols_are_refused(raw, message) -> None:
    with pytest.raises(service.FunnelInputError, match=message):
        service.normalize_symbols(raw)


def test_unknown_sessions_are_refused() -> None:
    with pytest.raises(service.FunnelInputError, match="unknown sessions"):
        service.select_sessions(["lunch"])


@pytest.mark.parametrize(
    ("source", "state", "filled", "quantity", "word"),
    [
        ("kis_mock_order_ledger", "planned", None, 1, None),
        ("kis_mock_order_ledger", "accepted", None, 1, "open"),
        ("kis_mock_order_ledger", "fill", None, 1, "filled"),
        ("kiwoom_mock_order_ledger", "accepted", 1, 3, "partial"),
        ("kiwoom_mock_order_ledger", "accepted", 3, 3, "filled"),
        ("toss_live_order_ledger", "rejected", None, 1, "rejected"),
        ("execution_intent_child", "refused", None, 1, "refused"),
        ("execution_intent_child", "not_sent", None, 1, "refused"),
        ("kiwoom_mock_order_ledger", "filled", 1, 1, "filled"),
        ("kis_live_order_ledger", "weird", None, 1, "unknown"),
    ],
)
def test_classify_order(source, state, filled, quantity, word) -> None:
    assert service.classify_order(source, state, filled, quantity) == word


def test_the_funnel_reads_buy_plans_only_never_a_held_positions_reduce_row() -> None:
    """hk 8024: a reduce row has no buy zone; it is not 'why was it not bought'."""
    sql = " ".join(reader.QUERIES["plans"].split())
    assert "p.side IS DISTINCT FROM 'reduce'" in sql
