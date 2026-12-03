import ast
import gzip
import json
import stat
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from research.crypto_drop_case.case import (
    END,
    LOW,
    MINUTE,
    REDUCES,
    RETEST,
    RULE,
    START,
    build_case,
    write_case,
)


def bar(at, *, open_price=100, high=105, low=95, close=100):
    return {
        "market": "KRW-BTC",
        "time": at,
        "open": Decimal(open_price),
        "high": Decimal(high),
        "low": Decimal(low),
        "close": Decimal(close),
    }


def candles():
    return [
        bar(START),
        bar(REDUCES[0].replace(second=0) + MINUTE, open_price=77001000),
        bar(REDUCES[1].replace(second=0) + MINUTE),
        bar(LOW, low=90),
        bar(RETEST),
        bar(RETEST + MINUTE, close=105),
        bar(RETEST + 2 * MINUTE, close=106),
        bar(RETEST + 3 * MINUTE),
        bar(END - MINUTE, close=110),
    ]


def test_case_files_separate_facts_and_unverified_results(tmp_path):
    report = build_case(
        {
            "review.candidate_scoring_runs": [
                {
                    "id": 1,
                    "cutoff_at": START,
                    "stored_at": START + MINUTE,
                    "payload": {
                        "board_states": {"buy": {"state": "ranked"}},
                        "buy": [
                            {
                                "symbol": "KRW-BTC",
                                "rank": 2,
                                "buy_strength": "1/2",
                                "factors": {"test": {"usage": "used"}},
                            }
                        ],
                    },
                }
            ],
            "public.market_events": [
                {
                    "id": 2,
                    "first_received_at": START,
                    "provider_created_at": START - MINUTE,
                }
            ],
        },
        candles(),
        tmp_path,
    )
    write_case(report, tmp_path / "case")
    stored = json.loads((tmp_path / "case.json").read_text())
    notice, scored = stored["part_1"]["facts"]
    assert notice["stored"]["provider_created_at"] == (START - MINUTE).isoformat()
    assert scored["source"] == "review.candidate_scoring_runs"
    assert scored["stored"]["cutoff_at"] == START.isoformat()
    assert scored["stored"]["stored_at"] == (START + MINUTE).isoformat()
    assert scored["reason"] == "reason_not_recorded"
    assert scored["order"] == "no order"
    assert "HYPOTHETICAL" not in json.dumps(stored["part_1"])

    btc = stored["part_2"]["markets"]["KRW-BTC"]
    assert btc["confirmation_at"] == (RETEST + 3 * MINUTE).isoformat()
    assert [check["state"] for check in btc["btc_checks"]] == [
        "match",
        "mismatch",
        "mismatch",
        "mismatch",
    ]
    assert Decimal(btc["strategies"]["hold"]["pnl"]) == Decimal("0.1")
    for strategy in ("reduce_then_reenter", "retest_add"):
        result = btc["strategies"][strategy]
        assert all(
            trade["fill_state"] == "fill_unverified" for trade in result["trades"]
        )
        assert result["pnl"] is None
        assert result["unverified_bar_only_pnl"] is not None
    markdown = (tmp_path / "case.md").read_text()
    assert markdown.index("reason_not_recorded") < markdown.index("HYPOTHETICAL")
    assert RULE in markdown


def test_book_replay_at_decision_plus_one_with_five_second_bound(tmp_path):
    market = "KRW-BTC"
    decision = RETEST + 3 * MINUTE
    path = tmp_path / "upbit/2026-12-03/KRW-BTC.jsonl.gz"
    path.parent.mkdir(parents=True)
    with gzip.open(path, "wt") as handle:
        for delay in (0, 6, 7):
            handle.write(
                json.dumps(
                    {
                        "kind": "orderbook",
                        "market": market,
                        "received_at": (
                            decision + timedelta(seconds=delay)
                        ).isoformat(),
                        "raw": {
                            "type": "orderbook",
                            "code": market,
                            "timestamp": 1,
                            "orderbook_units": [
                                {
                                    "ask_price": 101,
                                    "ask_size": ".001",
                                    "bid_price": 99,
                                    "bid_size": ".001",
                                },
                                {
                                    "ask_price": 102,
                                    "ask_size": ".004",
                                    "bid_price": 98,
                                    "bid_size": ".004",
                                },
                            ],
                        },
                    }
                )
                + "\n"
            )
    report = build_case({}, candles(), tmp_path)
    add = report["part_2"]["markets"][market]["strategies"]["retest_add"]
    (trade,) = add["trades"]
    assert trade["fill_state"] == "fill_verified"
    assert Decimal(trade["book_vwap"]) == Decimal("101.8")
    assert Decimal(trade["fee"]) == Decimal("0.0002545")
    assert Decimal(add["pnl"]) == Decimal("0.1407455")
    assert add["unverified_bar_only_pnl"] is None

    with gzip.open(path, "rt") as handle:
        lines = handle.readlines()
    with gzip.open(path, "wt") as handle:
        handle.writelines([lines[0], lines[2]])
    report = build_case({}, candles(), tmp_path)
    add = report["part_2"]["markets"][market]["strategies"]["retest_add"]
    assert add["trades"][0]["fill_state"] == "fill_unverified"
    assert add["pnl"] is None


def test_cli_sql_and_import_boundary():
    root = Path(__file__).resolve().parents[3]
    cli = ast.parse((root / "scripts/crypto_drop_case.py").read_text())
    assignments = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in cli.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"QUERIES", "CANDLES"}
    }
    statements = [*assignments["QUERIES"].values(), assignments["CANDLES"]]
    assert len(statements) == 9
    for sql in statements:
        words = sql.upper().split()
        assert words[0] == "SELECT"
        assert not set(words) & {
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "CALL",
            "ALTER",
            "DROP",
        }
        assert ";" not in sql
    for tree in (
        cli,
        ast.parse((root / "research/crypto_drop_case/case.py").read_text()),
    ):
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(not alias.name.startswith("app.") for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert not node.module.startswith("app.")
    transactions = [
        node
        for node in ast.walk(cli)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "transaction"
    ]
    assert any(
        kw.arg == "readonly" and ast.literal_eval(kw.value) is True
        for transaction in transactions
        for kw in transaction.keywords
    )


def test_private_report_replaces_symlinks_without_touching_targets(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    target = tmp_path / "original"
    target.write_text("original")
    destination = directory / "case.md"
    destination.symlink_to(target)
    write_case(build_case({}, [], tmp_path), directory / "case")
    assert target.read_text() == "original"
    assert not destination.is_symlink()
    for path in (destination, directory / "case.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    directory.chmod(0o755)
    with pytest.raises(PermissionError):
        write_case(build_case({}, [], tmp_path), directory / "case")


@pytest.mark.parametrize(
    "evidence", ["board", "rationale", "rung", "pilot_uuid", "pilot_key", "legacy"]
)
def test_stored_decision_evidence(tmp_path, evidence):
    pilot = "public.upbit_execution_pilot_events"
    rows = {
        "review.candidate_scoring_runs": [
            {
                "id": 1,
                "cutoff_at": START,
                "stored_at": START,
                "payload": {
                    "board_states": {
                        "sell": {"state": "held", "reason": "unavailable"}
                    },
                    "sell": [],
                },
            }
        ],
        "public.level_plan_batches / public.level_plans": [
            {
                "id": 2,
                "observed_at": START,
                "state": "active",
                "reason_code": None,
                "rationale_codes": ["support"],
            }
        ],
        "review.live_order_ledger": [
            {
                "id": 3,
                "created_at": START,
                "correlation_id": "rung",
                "order_no": "order-3",
            }
        ],
        "review.order_proposals / review.order_proposal_rungs": [
            {
                "id": 4,
                "created_at": START,
                "correlation_id": "group",
                "rung_correlation_id": "rung",
                "rung_index": 0,
                "rung_state": "unverified",
                "rung_void_reason": "receipt_unknown",
                "lifecycle_state": "approved",
            }
        ],
        pilot: [
            {
                "id": 5,
                "occurred_at": START,
                "event": {"kind": "terminal", "uuid": "order-5"},
            },
            {
                "id": 6,
                "occurred_at": START,
                "event": {"kind": "uncertain", "key": "p1-6"},
            },
            {
                "id": 7,
                "occurred_at": START,
                "market_unattributed": True,
                "event": {"kind": "decision", "reason": "order_notional"},
            },
        ],
    }
    report = build_case(rows, [], tmp_path)
    facts = {fact["stored"]["id"]: fact for fact in report["part_1"]["facts"]}
    if evidence == "board":
        assert facts[1]["stored"]["scope"] == "board"
        assert facts[1]["reason"] == "unavailable"
    elif evidence == "rationale":
        assert facts[2]["reason"] == ["support"]
    elif evidence == "rung":
        assert facts[4]["judgement"] == "unverified"
        assert facts[4]["reason"] == "receipt_unknown"
        assert facts[4]["order"] == "order-3"
    elif evidence == "pilot_uuid":
        assert facts[5]["order"] == "order-5"
    elif evidence == "pilot_key":
        assert facts[6]["order"] == "client_key:p1-6"
    else:
        assert 7 not in facts
        assert {
            "input": pilot,
            "state": "stored",
            "blocked": ["legacy_decision_market_unattributed"],
            "decisions": [{"id": 7, "occurred_at": START, "reason": "order_notional"}],
        } in report["part_3"]


def test_confirmation_at_window_close_has_no_trade(tmp_path):
    rows = [bar(START), bar(LOW), bar(RETEST)]
    stamp = RETEST + MINUTE
    while stamp < END:
        rows.append(bar(stamp, close=106 if stamp == END - MINUTE else 105))
        stamp += MINUTE
    report = build_case({}, rows, tmp_path)
    btc = report["part_2"]["markets"]["KRW-BTC"]
    assert btc["confirmation_at"] == END
    assert btc["strategies"]["retest_add"]["trades"] == []
    assert btc["strategies"]["retest_add"]["pnl"] == btc["strategies"]["hold"]["pnl"]
    assert btc["confirmation_at_window_end"]
