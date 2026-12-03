from datetime import time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.kr_session_replay.exec_compare import (
    Entry,
    arm_prices,
    outcome,
    replay,
)
from app.services.kr_session_replay.segments import at_kst
from scripts import exec_compare_kr_mock as cli
from scripts.exec_compare_kr_report import aggregate
from tests.services.kr_session_replay.test_book_tape import (
    DAY,
    SYMBOL,
    book_line,
    krx_line,
    resync_line,
    write_tape,
)

pytestmark = pytest.mark.unit
D = Decimal


def test_pair_prices_share_one_plan_and_respect_cap():
    start = at_kst(DAY, time(16))
    entry = Entry(1, SYMBOL, D(100), D(105), start, start + timedelta(minutes=1))
    assert arm_prices(entry, D(103)) == (D(100), D(103))
    assert arm_prices(entry, D(106)) == (D(100), D(105))


@pytest.mark.parametrize("gap", [False, True])
def test_nxt_tape_replays_arms_and_preserves_unknown(tmp_path, gap):
    start = at_kst(DAY, time(16))
    end = at_kst(DAY, time(16, 5))
    lines = [book_line(time(16), [(103, 1)], [(99, 1)])]
    if gap:
        lines.append(resync_line(time(16, 2)))
    lines.append(krx_line(time(16, 4, 30)))
    write_tape(tmp_path, lines)
    tape = read_book_tape(tmp_path, DAY, [SYMBOL])[SYMBOL]
    ask, ((p_price, p), (m_price, m)) = replay(
        Entry(1, SYMBOL, D(100), D(105), start, end),
        tape,
        opens_at=start,
        closes_at=end,
        observed_at=end,
    )
    assert (ask, p_price, m_price) == (D(103), D(100), D(103))
    assert m.status == "fillable"
    assert m.fill.at == start
    assert m.fill.price == D(103)
    assert p.status == ("undeterminable" if gap else "not_fillable")
    groups = aggregate([{"venue": "nxt_after", "arm": "passive", "status": p.status}])
    assert groups[0]["unfilled"] == int(not gap)
    assert groups[0]["fill_rate"] == (None if gap else 0)


def test_outcomes_use_venue_minutes_and_leave_unknown_cost_empty():
    close = at_kst(DAY, time(15, 30))
    fill = close - timedelta(minutes=7)
    bars = [
        SimpleNamespace(venue="KRX", start=fill + timedelta(minutes=5), close=D(104)),
        SimpleNamespace(venue="NTX", start=close, close=D(999)),
        SimpleNamespace(venue="KRX", start=close, close=D(107)),
    ]
    values = {
        "decision_price": D(100),
        "bars": bars,
        "venue": "KRX",
        "closes_at": close,
        "next_close": D(110),
    }
    filled = outcome(status="fillable", fill_at=fill, fill_price=D(102), **values)
    assert (filled["drift_5m"], filled["drift_30m"], filled["drift_close"]) == (
        2,
        None,
        5,
    )
    missed = outcome(status="not_fillable", fill_at=None, fill_price=None, **values)
    assert (missed["missed_close"], missed["missed_d1"]) == (7, 10)
    unknown = outcome(status="undeterminable", fill_at=None, fill_price=None, **values)
    assert all(value is None for value in unknown.values())


def test_refused_gate_and_preview_precede_network(monkeypatch):
    from app.services import kiwoom_mock_place

    monkeypatch.setattr(
        kiwoom_mock_place, "mock_config_error", lambda: {"success": False}
    )
    place = AsyncMock(side_effect=AssertionError("place reached"))
    quote = AsyncMock(side_effect=AssertionError("quote reached"))
    monkeypatch.setattr(kiwoom_mock_place, "place_kiwoom_mock_order", place)
    monkeypatch.setattr(cli, "fresh_ask", quote)
    assert cli.main(["--once", "--confirm"]) == 2
    assert cli.main(["--once", "--dry-run"]) == 0
    place.assert_not_called()
    quote.assert_not_called()


@pytest.mark.asyncio
async def test_claim_freezes_both_arms_on_restart(tmp_path, monkeypatch):
    from contextlib import closing

    start = at_kst(DAY, time(10))
    end = at_kst(DAY, time(15, 30))
    monkeypatch.setattr(cli, "now", lambda: start)
    plan = SimpleNamespace(
        id=1,
        symbol=SYMBOL,
        price_lower=D(100),
        price_upper=D(105),
        valid_until=end,
        plan_version=2,
    )
    place = AsyncMock(return_value={"success": True})
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(journal, plan, D(103), start, end, place)
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.send_pair(journal, plan, D(104), start, end, place)
    calls = [call.kwargs for call in place.await_args_list]
    assert [(call["price"], call["quantity"]) for call in calls] == [(100, 1), (103, 1)]
    assert [call["strategy"].split(".")[-1] for call in calls] == [
        "passive",
        "marketable",
    ]
    assert calls[0]["rung"] != calls[1]["rung"]


def test_replay_cli_cannot_confirm_and_tape_is_offline(tmp_path, capsys):
    start = at_kst(DAY, time(16))
    end = at_kst(DAY, time(16, 5))
    write_tape(
        tmp_path,
        [book_line(time(16), [(103, 1)], [(99, 1)]), krx_line(time(16, 4, 30))],
    )
    plan = tmp_path / "plan.json"
    import json

    plan.write_text(
        json.dumps(
            {
                "plan_id": 1,
                "symbol": SYMBOL,
                "price": "100",
                "upper": "105",
                "decided_at": start.isoformat(),
                "expires_at": end.isoformat(),
            }
        )
    )
    args = [
        "--replay",
        "--session",
        "nxt_after",
        "--plan",
        str(plan),
        "--tape-root",
        str(tmp_path),
    ]
    with pytest.raises(SystemExit, match="2"):
        cli.main([*args, "--confirm"])
    assert cli.main(args) == 0
    assert [
        json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()
    ] == [
        "not_fillable",
        "fillable",
    ]


@pytest.mark.asyncio
async def test_only_proven_pending_order_is_cancelled_once(tmp_path):
    from contextlib import closing

    order = SimpleNamespace(client_order_id="client-1", broker_order_id="1234567")
    row = {"correlation": "plan-1:P", "symbol": SYMBOL}
    cancel = AsyncMock(
        return_value={"success": True, "broker_response": {"ord_no": "1234568"}}
    )
    reconcile = AsyncMock()

    def result(verdict, broker_id=order.broker_order_id):
        return {
            "success": True,
            "reconciled": [
                {
                    "client_order_id": order.client_order_id,
                    "broker_order_id": broker_id,
                    "verdict": verdict,
                }
            ],
        }

    reconcile.side_effect = [
        result("pending", "different-order"),
        result("pending"),
        result("pending"),
        result("cancelled"),
    ]
    with closing(cli.journal_at(tmp_path / "journal")) as journal:
        await cli.finish_order(journal, row, order, cancel, reconcile)
        cancel.assert_not_called()
        await cli.finish_order(journal, row, order, cancel, reconcile)
        assert journal.execute("SELECT status FROM evidence").fetchall() == []
        await cli.finish_order(journal, row, order, cancel, reconcile)
        assert journal.execute("SELECT status FROM evidence").fetchall() == [
            ("not_fillable",)
        ]
    assert reconcile.await_args.kwargs["preview_cancel_ack"] == ("client-1", "1234567")
    cancel.assert_awaited_once_with(
        order_id=order.broker_order_id, symbol=SYMBOL, cancel_quantity=1
    )


@pytest.mark.asyncio
async def test_preview_cancel_receipt_cannot_authorize_a_ledger_write():
    from app.services.kiwoom_mock_reconcile import kiwoom_mock_reconcile_orders_impl

    with pytest.raises(ValueError, match="KR dry-run only"):
        await kiwoom_mock_reconcile_orders_impl(
            dry_run=False, preview_cancel_ack=("client-1", "1234567")
        )
